#!/usr/bin/env python3
"""3rde.online sync webhook — turns the admin panel's "مزامنة الآن" button
into a real, immediate full update.

Flow:
  panel -> POST /sync {token, tabs}   (tabs = Apps Script export payload)
  -> writes data/raw/*.json in a repo clone
  -> runs scripts/sync.py repeatedly until no new images remain
  -> git commit + push (SSH deploy key)
  -> POSTs the Coolify deploy webhook of the main site
  -> panel polls GET /sync-status?job=<id> for progress

  panel -> POST /fetch-price {token, url}   (price refresh, one product page)
  -> real headless Chromium (Playwright) loads the store page and reads
     the current price / old price / stock from JSON-LD + page selectors
  -> panel writes the result back to the Sheet via Apps Script updatePrice
     (price + old price + discount + last-update date + price history)
  NOTE: direct HTTP fetching is blocked by Cloudflare (403) on Jumia, so
  only a real browser gets through — that's why this needs Playwright.

  panel -> POST /harvest-category {token, url, page_from, page_to}
  -> starts a BACKGROUND job and returns {ok, job_id} immediately;
     panel polls GET /harvest-status?job_id=... (X-Sync-Token header)
     for {status: queued|running|done|error, progress, result}.
     (Synchronous harvest exceeded the ~100s Cloudflare proxy timeout
     in front of sync.3rde.online for 10 pages — hit live 2026-12-18:
     panel "Failed to fetch" while the service stayed healthy.)
  -> same Chromium opens each category listing page (Jumia/Noon only,
     max 10 pages per call) and extracts every product card in ONE
     page.evaluate DOM pass: name, price, old_price, url, image,
     rating, rating_count — returned as JSON in ~/workspace/harvest/
     ingest.py raw format. The panel downloads it; Sheet insertion is a
     separate reviewed step (ingest pipeline), never done here.
     The job queues behind JOB_LOCK (sync/publish) instead of
     colliding with it; status stays "queued" until the lock frees.

Env vars (set in Coolify):
  SYNC_TOKEN              shared secret the admin panel sends
  REPO_URL                git URL of the site repo (SSH form for push)
  REPO_BRANCH             default: main
  DEPLOY_KEY              SSH private key (deploy key, write access)
  COOLIFY_DEPLOY_WEBHOOK  deploy-webhook URL of the main 3rode-online app
  COOLIFY_API_TOKEN       Coolify API token (Bearer auth for the webhook —
                          /api/v1/* returns 401 without it, even with API
                          access enabled; fix 2026-11-20)
  PORT                    default: 8000
  WORKDIR                 default: /data/repo
"""
import hashlib
import hmac
import json
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

# Stealth patches (webdriver flag, plugins, languages...) applied to every
# page so the store's bot detection sees a normal desktop browser instead
# of headless automation. Optional at runtime (the Dockerfile installs it
# and its smoke test verifies the import) — without it the fetch still
# runs, just easier to fingerprint.
try:
    from playwright_stealth import stealth_sync as _stealth_sync
except ImportError:  # pragma: no cover - missing package
    _stealth_sync = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import request as urlrequest
from urllib.error import URLError

PORT = int(os.environ.get("PORT", "8000"))
WORKDIR = os.environ.get("WORKDIR", "/data/repo")
REPO_URL = os.environ.get(
    "REPO_URL", "git@github.com:ahmedeldaby2033-hub/3rode-online.git")
REPO_BRANCH = os.environ.get("REPO_BRANCH", "main")
SYNC_TOKEN = os.environ.get("SYNC_TOKEN", "")
DEPLOY_KEY = os.environ.get("DEPLOY_KEY", "")
DEPLOY_KEY_FILE = os.environ.get("DEPLOY_KEY_FILE",
                                 "/run/secrets/deploy-key")
DEPLOY_WEBHOOK = os.environ.get("COOLIFY_DEPLOY_WEBHOOK", "")
COOLIFY_API_TOKEN = os.environ.get("COOLIFY_API_TOKEN", "")

TAB_FILES = {
    "الورقة1": "sheet1.json",
    "ملخص": "summary.json",
    "سجل الأسعار": "price_history.json",
    "المكرر فقط": "duplicates.json",
    "الكوبونات": "coupons.json",
    "الأدلة": "guides.json",
    "الأخبار": "news.json",
}
LAYOUTS = ("classic", "rows", "deals", "store", "compact", "luxury",
           "forest", "royal", "sunset", "minimal", "showcase",
           "fullrows", "quick")

JOBS = {}
# One repo-mutating job at a time: a manual «مزامنة الآن» and the
# 07:30 auto-publish must never build/push in the same clone together.
JOB_LOCK = threading.Lock()

# ------------------------------------------------------------------ price fetch
# One Chromium browser for the whole process, one fetch at a time, with a
# small gap between fetches so the store never sees a burst.
# Playwright's sync API is greenlet-based: every object it creates is bound
# to the thread that created it. ThreadingHTTPServer runs each request on a
# different thread, so a browser created on request #1's thread cannot be
# used from request #2's thread — greenlet raises "cannot switch to a
# different thread (which happens to have exited)". (Hit 2026-11-25 right
# after the Playwright image redeploy.)
# So ALL browser work runs on ONE dedicated worker thread via a
# single-worker executor: the browser is always created AND used there,
# no matter which request thread asked for the fetch.
_PW_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pw")
_PW_BROWSER = None
_PW_LAST_FETCH = 0.0
_PW_MIN_GAP = 1.5
FETCH_HOSTS = ("jumia.com.eg", "noon.com", "amazon.eg", "amazon.com")
FETCH_TIMEOUT_MS = 30000

_EXTRACT_JS = r"""
() => {
  const num = (s) => {
    if (s === null || s === undefined) return null;
    const m = String(s).replace(/[\s\u00a0]/g, '').match(/[\d,]+(\.\d+)?/);
    if (!m) return null;
    const v = parseFloat(m[0].replace(/,/g, ''));
    return (v >= 100 && v <= 500000) ? v : null;
  };
  // 1) JSON-LD Product -> offers.price (most reliable, all three stores)
  let price = null, oldPrice = null, avail = null;
  const walk = (o) => {
    if (!o) return;
    if (Array.isArray(o)) { o.forEach(walk); return; }
    if (typeof o !== 'object') return;
    if (o['@type'] === 'Product' || (Array.isArray(o['@type']) && o['@type'].includes('Product'))) {
      const off = o.offers;
      const list = Array.isArray(off) ? off : (off ? [off] : []);
      list.forEach((f) => {
        if (price === null) price = num(f.price);
        if (avail === null && f.availability) avail = String(f.availability);
      });
      return;
    }
    Object.values(o).forEach(walk);
  };
  document.querySelectorAll('script[type="application/ld+json"]').forEach((s) => {
    try { walk(JSON.parse(s.textContent)); } catch (e) {}
  });
  // 2) visible price selectors (Jumia / Noon / Amazon)
  const pick = (sels) => {
    for (const s of sels) {
      const el = document.querySelector(s);
      if (el) { const v = num(el.textContent); if (v !== null) return v; }
    }
    return null;
  };
  if (price === null) price = pick([
    '[data-testid="pdp-price"]', '.pdp-price', '.-fs-20',
    '[data-qa="product-price"]', '#priceblock_ourprice',
    '.a-price .a-offscreen', '#corePriceDisplay_desktop_feature_div .a-offscreen'
  ]);
  if (oldPrice === null) oldPrice = pick([
    '[data-testid="pdp-old-price"]', '.pdp-old-price', '.-old-price',
    '.a-text-price .a-offscreen', '#corePriceDisplay_desktop_feature_div s'
  ]);
  // 3) last resort: "price":12345 inside embedded page JSON
  if (price === null) {
    const m = document.documentElement.innerHTML.match(/"price"\s*:\s*"?([\d,]+\.?\d*)"?/);
    if (m) price = num(m[1]);
  }
  // 4) rendered-text fallback (verified live 2026-11-25 on Jumia): under the
  //    product title the FIRST "X جنيه" is the current price, the second is
  //    the old price, followed by "-N%". JSON-LD could not be confirmed on
  //    the live page, so this order is the safety net.
  if (price === null || oldPrice === null) {
    const amounts = [];
    const re = /([\d,]+(?:\.\d+)?)\s*جنيه/g;
    let mm;
    while ((mm = re.exec(document.body.innerText)) !== null && amounts.length < 4) {
      const v = num(mm[1]);
      if (v !== null) amounts.push(v);
    }
    if (price === null && amounts.length) price = amounts[0];
    if (oldPrice === null && amounts.length > 1 && amounts[1] > price) oldPrice = amounts[1];
  }
  let inStock = null;
  if (avail) {
    if (/InStock/i.test(avail)) inStock = true;
    else if (/OutOfStock|SoldOut/i.test(avail)) inStock = false;
  }
  if (inStock === null) {
    const t = document.body.innerText.toLowerCase();
    if (t.includes('out of stock') || t.includes('غير متوفر') || t.includes('sold out')) inStock = false;
    else if (price !== null) inStock = true;
  }
  let stockText = '';
  const st = document.querySelector('[data-testid="pdp-stock"], .pdp-stock, .stock-info');
  if (st) stockText = st.textContent.trim().slice(0, 80);
  return { price, old_price: oldPrice, in_stock: inStock,
           stock_text: stockText, title: document.title.slice(0, 160) };
}
"""


def _pw_browser():
    global _PW_BROWSER
    if _PW_BROWSER is None:
        from playwright.sync_api import sync_playwright
        _pw = sync_playwright().start()
        _PW_BROWSER = _pw.chromium.launch(
            headless=True,
            args=["--no-sandbox",
                  "--disable-dev-shm-usage",  # /dev/shm is tiny in containers
                  "--disable-blink-features=AutomationControlled"])
        _PW_BROWSER._pw = _pw  # keep the driver alive with the browser
    return _PW_BROWSER


def _new_context(browser):
    """A context that looks like a normal desktop browser in Cairo."""
    return browser.new_context(
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36"),
        locale="ar-EG",
        timezone_id="Africa/Cairo",
        viewport={"width": 1366, "height": 768})


def fetch_price(url):
    """Load a store product page in real Chromium and read its price.
    Returns dict(price, old_price, in_stock, stock_text, title) or raises.

    Runs on the dedicated Playwright worker thread (see _PW_EXECUTOR):
    the caller only submits and waits for the result."""
    return _PW_EXECUTOR.submit(_fetch_price_once, url).result()


def _open_context():
    """New browser context, restarting the shared browser once if it died
    (Chromium crash / driver gone) instead of failing every remaining
    product/page of the run. Worker thread only."""
    global _PW_BROWSER
    try:
        browser = _pw_browser()
    except ImportError as e:
        raise RuntimeError(
            "Playwright is not installed in the sync app image — "
            "redeploy the sync app after this update") from e
    try:
        return _new_context(browser)
    except Exception:
        try:
            browser.close()
        except Exception:
            pass
        try:
            browser._pw.stop()
        except Exception:
            pass
        _PW_BROWSER = None
        return _new_context(_pw_browser())


def _fetch_price_once(url):
    """The actual fetch — always executes on the Playwright worker thread."""
    global _PW_LAST_FETCH
    gap = _PW_MIN_GAP - (time.time() - _PW_LAST_FETCH)
    if gap > 0:
        time.sleep(gap)
    ctx = _open_context()
    page = ctx.new_page()
    if _stealth_sync is not None:
        _stealth_sync(page)
    try:
        data = _load_and_extract(page, url)
        _PW_LAST_FETCH = time.time()
        if not data or not data.get("price"):
            raise RuntimeError("no price found on the page "
                               "(blocked, changed layout, or removed)")
        return data
    finally:
        page.close()
        ctx.close()


def _load_and_extract(page, url):
    """Load the page and extract the price, surviving a bot-check 403.

    The store's protection often answers the first load with HTTP 403 and
    a challenge page that resolves itself once its JS runs (cookie set +
    reload). Failing immediately on the first 403 (the old behaviour) made
    every product fail even when the challenge would have cleared. So on a
    403: wait for the challenge to resolve and try the extraction; if there
    is still no price, reload once and try again; only then give up — with
    the page title in the error so the next diagnosis knows what was served.
    """
    resp = page.goto(url, wait_until="domcontentloaded",
                     timeout=FETCH_TIMEOUT_MS)
    if resp is not None and resp.status >= 400:
        page.wait_for_timeout(8000)  # let a challenge page resolve itself
        data = page.evaluate(_EXTRACT_JS)
        if data and data.get("price"):
            return data
        resp = page.goto(url, wait_until="domcontentloaded",
                         timeout=FETCH_TIMEOUT_MS)
        if resp is not None and resp.status >= 400:
            title = ""
            try:
                title = (page.title() or "").strip()
            except Exception:
                pass
            raise RuntimeError(
                f"store page returned HTTP {resp.status}"
                + (f" ({title[:60]})" if title else ""))
    else:
        page.wait_for_timeout(3500)  # let the price render / challenges pass
    return page.evaluate(_EXTRACT_JS)


# ------------------------------------------------------- category harvest
# Bulk listing harvest for the 5000+ products program: one DOM pass per
# category page returns every card (name/price/old_price/url/image/
# rating/rating_count) in harvest/ingest.py raw format. Strict URL
# allowlist — Jumia Arabic category pages and Noon Egypt category pages
# only, never arbitrary URLs, max 10 pages per call so one request stays
# a couple of minutes and the store never sees a burst.
HARVEST_MAX_PAGES = 10
HARVEST_TIMEOUT_MS = 30000
_JUMIA_CATEGORY_RE = re.compile(r"^/ar/[a-z0-9][a-z0-9-]*/$")
_NOON_CATEGORY_RE = re.compile(r"^/egypt-en/(?:[a-z0-9][a-z0-9-]*/)+$")

# One evaluate() per listing page. Selectors are resilient chains:
# known Jumia markup first (article.prd > a.core, .name, .prc, .old,
# .rev with .stars width%), generic fallbacks after; Noon containers
# ([data-qa="productContainer"]/.productContainer, a[href*="/p/"]) with
# an anchor-only fallback if the container class changes again.
_HARVEST_JS = r"""
(store) => {
  const txt = (el) => el ? (el.textContent || '').replace(/\s+/g, ' ').trim() : '';
  const num = (s) => {
    if (s === null || s === undefined) return null;
    const t = String(s)
      .replace(/[٠-٩]/g, (d) => '٠١٢٣٤٥٦٧٨٩'.indexOf(d))
      .replace(/٬/g, ',').replace(/٫/g, '.')
      .replace(/[\s\u00a0]/g, '');
    const m = t.match(/[\d,]+(\.\d+)?/);
    if (!m) return null;
    const v = parseFloat(m[0].replace(/,/g, ''));
    if (!(v >= 1 && v <= 5000000)) return null;
    return Math.round(v * 100) / 100;
  };
  const pick = (root, sels) => {
    for (const s of sels) {
      try { const el = root.querySelector(s); if (el) return el; }
      catch (e) {}
    }
    return null;
  };
  const srcsetBest = (ss) => {
    if (!ss) return '';
    let best = '', bestW = -1;
    ss.split(',').forEach((part) => {
      const bits = part.trim().split(/\s+/);
      if (!bits[0]) return;
      let w = 0;
      if (bits[1]) {
        const mw = bits[1].match(/^(\d+)w$/);
        const mx = bits[1].match(/^([\d.]+)x$/);
        if (mw) w = parseInt(mw[1], 10);
        else if (mx) w = parseFloat(mx[1]) * 1000;
      }
      if (w >= bestW) { bestW = w; best = bits[0]; }
    });
    return best;
  };
  const imgUrl = (card) => {
    const img = card.querySelector('img');
    if (!img) return '';
    const cands = [
      srcsetBest(img.getAttribute('data-srcset')),
      srcsetBest(img.getAttribute('srcset')),
      img.getAttribute('data-src') || '',
      img.currentSrc || '',
      img.getAttribute('src') || ''
    ];
    for (const c of cands) {
      if (c && !c.startsWith('data:') &&
          !/placeholder|blank\.|spacer/i.test(c)) return c;
    }
    return '';
  };
  const ratingOf = (card) => {
    const rev = pick(card, ['.rev', '[data-qa*="rating"]',
      '[class*="rating"]', '[class*="stars"]']);
    if (!rev) return { rating: null, rating_count: null };
    const t = txt(rev);
    let count = null;
    const mc = t.match(/\(([\d,]+)\)/);
    if (mc) count = parseInt(mc[1].replace(/,/g, ''), 10);
    let rating = null;
    const mr = t.replace(/\([\d,]+\)/, '').match(/([0-5](?:\.\d)?)\b/);
    if (mr) rating = parseFloat(mr[1]);
    if (rating === null) {  // Jumia .stars inner bar width% -> /20
      const bar = rev.querySelector('[style*="width"]') ||
        ((rev.getAttribute('style') || '').includes('width') ? rev : null);
      const mw = bar ? (bar.getAttribute('style') || '').match(/width\s*:\s*([\d.]+)%/) : null;
      if (mw) rating = Math.round(parseFloat(mw[1]) / 20 * 10) / 10;
    }
    if (rating !== null && (rating < 0 || rating > 5)) rating = null;
    return { rating, rating_count: count };
  };

  let cards = [];
  if (store === 'jumia') {
    cards = Array.from(document.querySelectorAll(
      'article.prd, .c-prd, [data-testid="product-card"], .prd'));
  } else {
    cards = Array.from(document.querySelectorAll(
      '[data-qa="productContainer"], .productContainer, ' +
      'div[class*="productContainer"]'));
    if (!cards.length) {
      cards = Array.from(document.querySelectorAll('a[href*="/p/"]'))
        .map((a) => a.closest('div') || a);
    }
  }

  const out = [];
  const seen = new Set();
  for (const card of cards) {
    const a = card.tagName === 'A' ? card : pick(card, store === 'jumia'
      ? ['a.core', 'a[href$=".html"]', 'a[href]']
      : ['a[href*="/p/"]', 'a[href]']);
    if (!a || !a.href) continue;
    const url = a.href.split('#')[0].split('?')[0];
    if (store === 'jumia' && !/-\d+\.html$/.test(url)) continue;
    if (store === 'noon' && url.indexOf('/p/') === -1) continue;
    if (seen.has(url)) continue;
    seen.add(url);

    const nameEl = pick(card, ['.name', '[data-qa="product-name"]',
      'h3', 'h2', '[class*="name"]', '[class*="title"]']);
    let name = txt(nameEl);
    const nameTitle = nameEl ? (nameEl.getAttribute('title') || '').trim() : '';
    if (nameTitle.length > name.length) name = nameTitle;
    if (!name) name = (a.getAttribute('title') || '').trim();
    if (!name) {
      const img = card.querySelector('img');
      if (img) name = (img.getAttribute('alt') || '').trim();
    }
    if (!name) continue;

    const priceEl = pick(card, store === 'jumia'
      ? ['.prc', '[data-testid="price"]', '[class*="price"]:not([class*="old"])']
      : ['[data-qa="product-price"]', 'strong.amount', '.amount',
         '[class*="price"] strong', '[class*="price"]']);
    let price = priceEl ? num(txt(priceEl)) : null;
    const oldEl = pick(card, ['.old', '[class*="oldPrice"]',
      '[class*="old-price"]', 's', 'del']);
    let oldPrice = oldEl ? num(txt(oldEl)) : null;
    if (price === null) {  // last resort: "X جنيه" amounts in card text
      const amounts = [];
      const re = /([\d,]+(?:\.\d+)?)\s*(?:جنيه|EGP)/g;
      let mm;
      const body = txt(card);
      while ((mm = re.exec(body)) !== null && amounts.length < 3) {
        const v = num(mm[1]);
        if (v !== null) amounts.push(v);
      }
      if (amounts.length) price = amounts[0];
      if (oldPrice === null && amounts.length > 1) oldPrice = amounts[1];
    }
    if (oldPrice !== null && price !== null && oldPrice <= price) {
      oldPrice = null;
    }
    const r = ratingOf(card);
    out.push({
      name: name.slice(0, 300),
      price: price,
      old_price: oldPrice,
      url: url,
      image: imgUrl(card),
      rating: r.rating,
      rating_count: r.rating_count
    });
  }
  return out;
}
"""

_SCROLL_JS = r"""
async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  let last = 0;
  for (let i = 0; i < 8; i++) {
    window.scrollTo(0, document.body.scrollHeight);
    await sleep(450);
    const h = document.body.scrollHeight;
    if (h === last) break;
    last = h;
  }
  window.scrollTo(0, 0);
}
"""


def validate_harvest_url(url):
    """Return (store, normalized_url) or raise ValueError.

    Strict allowlist: https Jumia Arabic category pages
    (https://www.jumia.com.eg/ar/<category>/) and Noon Egypt category
    pages (https://www.noon.com/egypt-en/.../). No query string, no
    fragment, no credentials/port, no product pages."""
    from urllib.parse import urlparse
    u = urlparse(str(url or "").strip())
    if u.scheme != "https" or u.username or u.password or u.port:
        raise ValueError("unsupported category url")
    if u.query or u.fragment:
        raise ValueError("category url must not carry a query string")
    if u.netloc == "www.jumia.com.eg" and _JUMIA_CATEGORY_RE.match(u.path):
        return "jumia", "https://www.jumia.com.eg" + u.path
    if u.netloc == "www.noon.com" and _NOON_CATEGORY_RE.match(u.path):
        return "noon", "https://www.noon.com" + u.path
    raise ValueError("unsupported category url")


def _harvest_page_url(base_url, store, page):
    if store == "jumia":
        return base_url + "?page=" + str(page) + "#catalog-listing"
    return base_url + "?page=" + str(page)


def _normalize_cards(raw_cards, page):
    cards = []
    for c in raw_cards or []:
        if not isinstance(c, dict) or not c.get("name") or not c.get("url"):
            continue
        price = c.get("price")
        old_price = c.get("old_price")
        cards.append({
            "name": str(c["name"])[:300],
            "price": price if isinstance(price, (int, float)) else None,
            "old_price": (old_price
                          if isinstance(old_price, (int, float)) else None),
            "url": str(c["url"]),
            "image": str(c.get("image") or ""),
            "rating": (c.get("rating")
                       if isinstance(c.get("rating"), (int, float))
                       else None),
            "rating_count": (c.get("rating_count")
                             if isinstance(c.get("rating_count"), int)
                             else None),
            "page": page,
        })
        if len(cards) >= 200:  # a listing page never holds more
            break
    return cards


def _harvest_one_page(ctx, base_url, store, page):
    """Harvest one listing page; never raises — a blocked/failed page
    comes back as {page, count: 0, cards: [], error} so the rest of the
    batch still returns."""
    url = _harvest_page_url(base_url, store, page)
    pg = None
    try:
        pg = ctx.new_page()
        if _stealth_sync is not None:
            _stealth_sync(pg)
        resp = pg.goto(url, wait_until="domcontentloaded",
                       timeout=HARVEST_TIMEOUT_MS)
        status = resp.status if resp is not None else 0
        if status >= 400:
            # Same challenge dance as _load_and_extract: wait for the
            # bot-check to resolve, try extraction, reload once.
            pg.wait_for_timeout(8000)
            cards = _normalize_cards(pg.evaluate(_HARVEST_JS, store), page)
            if cards:
                return {"page": page, "count": len(cards), "cards": cards}
            resp = pg.goto(url, wait_until="domcontentloaded",
                           timeout=HARVEST_TIMEOUT_MS)
            status = resp.status if resp is not None else 0
            if status >= 400:
                title = ""
                try:
                    title = (pg.title() or "").strip()[:60]
                except Exception:
                    pass
                return {"page": page, "count": 0, "cards": [],
                        "error": "HTTP " + str(status)
                        + ((" (" + title + ")") if title else "")}
        pg.wait_for_timeout(2500)  # let cards render
        try:
            pg.evaluate(_SCROLL_JS)  # lazy-load images/cards below fold
        except Exception:
            pass
        pg.wait_for_timeout(800)
        cards = _normalize_cards(pg.evaluate(_HARVEST_JS, store), page)
        if not cards:
            title = ""
            try:
                title = (pg.title() or "").strip()[:60]
            except Exception:
                pass
            return {"page": page, "count": 0, "cards": [],
                    "error": "no product cards found (blocked or layout "
                    "changed)" + ((" (" + title + ")") if title else "")}
        return {"page": page, "count": len(cards), "cards": cards}
    except Exception as e:  # noqa: BLE001 - per-page error, batch survives
        return {"page": page, "count": 0, "cards": [],
                "error": str(e)[:300]}
    finally:
        if pg is not None:
            try:
                pg.close()
            except Exception:
                pass


def _harvest_category_once(base_url, store, page_from, page_to,
                           progress=None):
    """Worker-thread body: one context for the whole batch, small gap
    between pages so the store never sees a burst. progress(done) is
    called after each page so the panel can show «صفحة X من Y»."""
    global _PW_LAST_FETCH
    gap = _PW_MIN_GAP - (time.time() - _PW_LAST_FETCH)
    if gap > 0:
        time.sleep(gap)
    ctx = _open_context()
    pages = []
    try:
        for page in range(page_from, page_to + 1):
            if pages:
                time.sleep(_PW_MIN_GAP)
            pages.append(_harvest_one_page(ctx, base_url, store, page))
            _PW_LAST_FETCH = time.time()
            if progress is not None:
                try:
                    progress(len(pages))
                except Exception:
                    pass
    finally:
        try:
            ctx.close()
        except Exception:
            pass
    return {"ok": True, "url": base_url, "store": store,
            "pages": pages,
            "total_cards": sum(p["count"] for p in pages)}


def harvest_category(base_url, store, page_from, page_to, progress=None):
    """Submit to the dedicated Playwright thread and wait. Called from
    the harvest job thread (never from an HTTP request thread — a
    10-page harvest outlives the Cloudflare proxy timeout)."""
    return _PW_EXECUTOR.submit(
        _harvest_category_once, base_url, store,
        page_from, page_to, progress).result(timeout=900)


# ------------------------------------------------------- harvest jobs
# Async wrapper around harvest_category: POST starts a job, the panel
# polls GET /harvest-status. Jobs live in memory only (a redeploy
# loses them; the panel then gets 404 and the user re-runs). The job
# thread queues behind JOB_LOCK — the same lock /sync and
# /publish-prices hold — so a harvest never runs while a sync/publish
# is building/pushing, and vice versa. (Previously POST returned 409
# when busy; queueing replaces the manual retry, status "queued"
# tells the panel why nothing has started yet.)
HARVEST_JOBS = {}
_HARVEST_JOBS_LOCK = threading.Lock()
HARVEST_JOBS_KEEP = 10          # finished jobs retained for polling
HARVEST_JOB_TTL_S = 3600        # finished job expiry


def _prune_harvest_jobs():
    """Drop expired finished jobs; cap retained finished jobs.
    Queued/running jobs are never pruned. Caller holds the lock."""
    now = time.time()
    finished = []
    for job_id, job in list(HARVEST_JOBS.items()):
        if job["status"] in ("done", "error"):
            if now - job.get("finished_at", now) > HARVEST_JOB_TTL_S:
                del HARVEST_JOBS[job_id]
            else:
                finished.append((job.get("finished_at", 0), job_id))
    finished.sort()
    while len(finished) > HARVEST_JOBS_KEEP:
        del HARVEST_JOBS[finished.pop(0)[1]]


def _run_harvest_job(job, base_url, store, page_from, page_to):
    with JOB_LOCK:  # queue behind sync/publish (status stays queued)
        job["status"] = "running"
        job["started_at"] = time.time()
        try:
            job["result"] = harvest_category(
                base_url, store, page_from, page_to,
                progress=lambda done: job.__setitem__("pages_done", done))
            job["pages_done"] = job["pages_total"]
            job["status"] = "done"
        except Exception as e:  # noqa: BLE001 - reported via status poll
            job["status"] = "error"
            job["error"] = str(e)[:500]
        job["finished_at"] = time.time()
    with _HARVEST_JOBS_LOCK:
        _prune_harvest_jobs()


def start_harvest_job(base_url, store, page_from, page_to):
    job = {"id": uuid.uuid4().hex, "status": "queued",
           "pages_done": 0, "pages_total": page_to - page_from + 1,
           "result": None, "error": None, "created_at": time.time()}
    with _HARVEST_JOBS_LOCK:
        _prune_harvest_jobs()
        HARVEST_JOBS[job["id"]] = job
    threading.Thread(target=_run_harvest_job,
                     args=(job, base_url, store, page_from, page_to),
                     daemon=True).start()
    return job


def log(job, step):
    job["steps"].append(step)
    print(f"[job {job['id'][:8]}] {step}", flush=True)


def run(cmd, cwd=None, env=None, timeout=600):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=timeout)


def git_env():
    env = dict(os.environ)
    key_path = "/tmp/sync-deploy-key"
    # Prefer a key file mounted from the host (exact bytes, no copy/paste);
    # fall back to the DEPLOY_KEY env var.
    key_data = None
    if os.path.isfile(DEPLOY_KEY_FILE):
        with open(DEPLOY_KEY_FILE, encoding="utf-8") as f:
            key_data = f.read()
    elif DEPLOY_KEY:
        key_data = DEPLOY_KEY
    if key_data:
        with open(key_path, "w", encoding="utf-8") as f:
            f.write(key_data if key_data.endswith("\n") else key_data + "\n")
        os.chmod(key_path, 0o600)
        env["GIT_SSH_COMMAND"] = (
            f"ssh -i {key_path} -o StrictHostKeyChecking=accept-new "
            "-o IdentitiesOnly=yes")
    return env


def ensure_repo(job):
    """Clone the repo on first run, pull latest afterwards."""
    env = git_env()
    if not os.path.isdir(os.path.join(WORKDIR, ".git")):
        os.makedirs(WORKDIR, exist_ok=True)
        log(job, "استنساخ المستودع لأول مرة…")
        r = run(["git", "clone", "--branch", REPO_BRANCH, REPO_URL, WORKDIR],
                env=env, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("git clone failed: " + r.stderr[-500:])
    else:
        log(job, "سحب آخر نسخة من GitHub…")
        # settings.json is rewritten from the Sheet on every sync
        # (home_layout / stores / brand_order adoption) and is never
        # committed by push_changes, so a local copy always drifts.
        # Discard it before pulling — the Sheet is its source of truth
        # and the sync below re-adopts it. Without this, any repo-side
        # edit to settings.json makes every later pull fail with
        # "local changes would be overwritten" (hit 2026-11-25).
        run(["git", "checkout", "--", "settings.json"],
            cwd=WORKDIR, env=env)
        r = run(["git", "pull", "--ff-only", "origin", REPO_BRANCH],
                cwd=WORKDIR, env=env, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("git pull failed: " + r.stderr[-500:])
    run(["git", "config", "user.name", "3rde-sync"], cwd=WORKDIR)
    run(["git", "config", "user.email", "3rdeonline@gmail.com"], cwd=WORKDIR)
    # Pushes must go over SSH when a deploy key is configured.
    if DEPLOY_KEY:
        run(["git", "remote", "set-url", "origin", REPO_URL], cwd=WORKDIR)


def write_export(job, tabs, settings):
    raw_dir = os.path.join(WORKDIR, "data", "raw")
    os.makedirs(raw_dir, exist_ok=True)
    written = []
    for tab, fname in TAB_FILES.items():
        values = (tabs or {}).get(tab)
        if values is None:
            continue
        with open(os.path.join(raw_dir, fname), "w", encoding="utf-8") as f:
            json.dump({"values": values}, f, ensure_ascii=False)
        written.append(fname)
    if "الورقة1" not in (tabs or {}):
        raise RuntimeError("بيانات الشيت ناقصة: تبويب «الورقة1» غير موجود")
    # Adopt the homepage layout chosen in the admin panel.
    hl = str(((settings or {}).get("home_layout", "") or "").strip().lower())
    if hl in LAYOUTS:
        sp = os.path.join(WORKDIR, "settings.json")
        cur = json.load(open(sp, encoding="utf-8"))
        if cur.get("home_layout", "classic") != hl:
            cur["home_layout"] = hl
            json.dump(cur, open(sp, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=2)
            log(job, f"تخطيط الصفحة الرئيسية: {hl}")
    # Adopt the brand order chosen in the admin panel.
    _bo_raw = str(((settings or {}).get("brand_order_json", "") or "").strip())
    if _bo_raw:
        try:
            _bo = json.loads(_bo_raw)
            if isinstance(_bo, list) and all(isinstance(b, str) for b in _bo):
                sp = os.path.join(WORKDIR, "settings.json")
                cur = json.load(open(sp, encoding="utf-8"))
                if cur.get("brand_order") != _bo:
                    cur["brand_order"] = _bo
                    json.dump(cur, open(sp, "w", encoding="utf-8"),
                              ensure_ascii=False, indent=2)
                    log(job, f"ترتيب الماركات: {len(_bo)} ماركة")
        except Exception:
            pass
    log(job, f"كُتبت بيانات الشيت ({len(written)} تبويبات)")
    return written


def run_sync_loop(job):
    """Run sync.py until a run downloads no new images (max 8 runs)."""
    total_new = 0
    total_failed = 0
    models = offers = brands = 0
    for i in range(1, 9):
        log(job, f"تشغيل المزامنة ({i}/8)…")
        r = run(["python3", "scripts/sync.py"], cwd=WORKDIR, timeout=900)
        out = (r.stdout or "") + (r.stderr or "")
        m = re.search(r"\[download-images\] (\d+) new, (\d+) failed", out)
        new, failed = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        total_new += new
        total_failed = failed
        m2 = re.search(r"models: (\d+)\s+offers: (\d+)\s+brands: (\d+)", out)
        if m2:
            models, offers, brands = (int(m2.group(1)), int(m2.group(2)),
                                      int(m2.group(3)))
        log(job, f"المزامنة {i}: {new} صورة جديدة، {failed} فاشلة")
        if r.returncode != 0:
            raise RuntimeError("sync.py failed: " + out[-800:])
        if new == 0:
            break
    return {"models": models, "offers": offers, "brands": brands,
            "images_downloaded": total_new, "images_failed": total_failed}


def push_changes(job):
    env = git_env()
    # settings.json IS committed: sync.py / write_export adopt Sheet
    # settings into it, and leaving it uncommitted is what dirties
    # the clone and breaks the next pull (2026-11-25).
    run(["git", "add", "site", "data", "settings.json"], cwd=WORKDIR,
        env=env)
    # Logs change every run — never commit them.
    run(["git", "reset", "-q", "--", "data/sync-log.json",
         "data/sync-cron.log"], cwd=WORKDIR, env=env)
    if run(["git", "diff", "--cached", "--quiet"], cwd=WORKDIR).returncode == 0:
        log(job, "لا تغييرات جديدة — لا حاجة للنشر")
        return False
    msg = "sync: " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) \
        + " admin sync-now"
    r = run(["git", "commit", "-m", msg], cwd=WORKDIR, env=env)
    if r.returncode != 0:
        raise RuntimeError("git commit failed: " + r.stderr[-500:])
    log(job, "تم الحفظ محلياً — جارٍ الرفع إلى GitHub…")
    r = run(["git", "push", "origin", REPO_BRANCH], cwd=WORKDIR, env=env,
            timeout=300)
    if r.returncode != 0:
        raise RuntimeError("git push failed: " + r.stderr[-500:])
    log(job, "تم الرفع إلى GitHub")
    return True


def trigger_deploy(job):
    if not DEPLOY_WEBHOOK:
        log(job, "لا يوجد رابط نشر Coolify — تخطّي إعادة النشر")
        return False
    # Coolify /api/v1/* endpoints return 401 without auth even when API
    # access is enabled; a Bearer API token fixes it (2026-11-20).
    headers = {}
    if COOLIFY_API_TOKEN:
        headers["Authorization"] = "Bearer " + COOLIFY_API_TOKEN
    try:
        req = urlrequest.Request(DEPLOY_WEBHOOK, data=b"", method="POST",
                                 headers=headers)
        with urlrequest.urlopen(req, timeout=30) as resp:
            ok = 200 <= resp.status < 300
    except URLError as e:
        raise RuntimeError("deploy webhook failed: " + str(e))
    log(job, "تم طلب إعادة النشر من Coolify" if ok
        else "تعذر طلب إعادة النشر")
    return ok


def submit_indexnow(job):
    """Submit changed page URLs to IndexNow (Bing/Yandex) after a
    successful deploy. The legacy google.com/ping (404) and
    bing.com/ping (410) endpoints are dead — IndexNow is the working
    route (POST to api.indexnow.org returns 202, verified live
    2026-11-25). Best-effort: never fails the sync. The key file
    <key>.txt is written by build.py into site/ from settings.json
    indexnow_key; the first submission after the key is introduced may
    fail validation until the file is live on the site — harmless."""
    try:
        sp = os.path.join(WORKDIR, "settings.json")
        settings = json.load(open(sp, encoding="utf-8")) if os.path.exists(sp) else {}
        key = str(settings.get("indexnow_key") or "").strip()
        if not key or len(key) < 16:
            return {"submitted": 0, "note": "no indexnow_key in settings.json"}
        domain = str(settings.get("domain") or
                     settings.get("site_domain") or "3rde.online").strip()
        r = run(["git", "show", "--name-only", "--pretty=format:", "HEAD"],
                cwd=WORKDIR)
        urls = []
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if not line.startswith("site/") or not line.endswith(".html"):
                continue
            rel = line[5:]
            if rel == "index.html":
                urls.append("https://" + domain + "/")
            elif rel.endswith("/index.html"):
                urls.append("https://" + domain + "/" + rel[:-len("index.html")])
            else:
                urls.append("https://" + domain + "/" + rel)
        urls = sorted(set(urls))[:10000]
        if not urls:
            return {"submitted": 0, "note": "no changed html pages"}
        body = json.dumps({"host": domain, "key": key,
                           "keyLocation": "https://" + domain + "/" + key + ".txt",
                           "urlList": urls}, ensure_ascii=False).encode("utf-8")
        req = urlrequest.Request("https://api.indexnow.org/indexnow",
                                 data=body,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
        with urlrequest.urlopen(req, timeout=15) as resp:
            status = resp.status
        log(job, "IndexNow: أُرسلت " + str(len(urls)) + " صفحة (HTTP " + str(status) + ")")
        return {"submitted": len(urls), "http": status}
    except Exception as e:  # noqa: BLE001 - best-effort by design
        log(job, "IndexNow: تخطّي (" + str(e)[:200] + ")")
        return {"submitted": 0, "error": str(e)[:200]}


def do_sync(job, payload):
    try:
        ensure_repo(job)
        write_export(job, payload.get("tabs"), payload.get("settings"))
        result = run_sync_loop(job)
        result["pushed"] = push_changes(job)
        result["deployed"] = (trigger_deploy(job)
                              if result["pushed"] else False)
        # IndexNow (Bing/Yandex): the legacy google.com/ping (404) and
        # bing.com/ping (410) endpoints are dead — IndexNow is the working
        # route. Best-effort; never fails the sync.
        if result["deployed"]:
            result["indexnow"] = submit_indexnow(job)
        job["status"] = "done"
        job["result"] = result
        log(job, "اكتمل التحديث ✓")
    except Exception as e:  # noqa: BLE001 - report to the panel
        job["status"] = "error"
        job["error"] = str(e)
        log(job, "خطأ: " + str(e))


def _cairo_today():
    """Today's date in Cairo (UTC+2 year-round since 2023 DST rules
    aside, zoneinfo when available, fixed +2 fallback)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Africa/Cairo")).date().isoformat()
    except Exception:  # noqa: BLE001
        return datetime.now(timezone(timedelta(hours=2))).date().isoformat()


def prices_are_fresh(data):
    """True only when every topic in daily-prices.json is dated today
    (Cairo). A stale file must never be published under a fresh deploy:
    the daily fetcher already refuses to write a stale price with a new
    date, and this is the matching guard on the publish side."""
    today = _cairo_today()
    topics = (data or {}).get("topics") or {}
    if not topics:
        return False
    return all(str(t.get("date") or "") == today
               for t in topics.values() if isinstance(t, dict))


def do_publish_prices(job):
    """Rebuild + deploy only the daily gold/USD price pages.

    Called by the daily-prices GitHub workflow right after it commits
    fresh data/daily-prices.json. No Sheet payload: prices data is
    already in the repo. Idempotent — no diff, no deploy."""
    try:
        ensure_repo(job)
        dp = os.path.join(WORKDIR, "data", "daily-prices.json")
        data = json.load(open(dp, encoding="utf-8"))
        if not prices_are_fresh(data):
            dates = {k: v.get("date") for k, v in
                     (data.get("topics") or {}).items()
                     if isinstance(v, dict)}
            raise RuntimeError(
                "أسعار قديمة — لن تُنشر: " + json.dumps(dates)
                + " (اليوم " + _cairo_today() + " القاهرة)")
        log(job, "بناء صفحات الأسعار اليومية…")
        r = run(["python3", "scripts/build.py"], cwd=WORKDIR, timeout=900)
        if r.returncode != 0:
            raise RuntimeError("build.py failed: "
                               + ((r.stdout or "") + (r.stderr or ""))[-800:])
        # Stage ONLY price pages + sitemap. A full rebuild can touch
        # unrelated pages (timestamps); those changes are discarded so
        # the daily publish never carries anything but the prices.
        env = git_env()
        run(["git", "add", "site/prices", "site/sitemap.xml"],
            cwd=WORKDIR, env=env)
        if run(["git", "diff", "--cached", "--quiet"],
               cwd=WORKDIR).returncode == 0:
            run(["git", "checkout", "--", "."], cwd=WORKDIR, env=env)
            job["status"] = "done"
            job["result"] = {"pushed": False, "deployed": False,
                             "note": "prices already published"}
            log(job, "الأسعار منشورة بالفعل — لا تغييرات")
            return
        msg = "publish prices: " + _cairo_today()
        r = run(["git", "commit", "-m", msg], cwd=WORKDIR, env=env)
        if r.returncode != 0:
            raise RuntimeError("git commit failed: " + r.stderr[-500:])
        # Discard every other rebuild side-effect before pushing.
        run(["git", "checkout", "--", "."], cwd=WORKDIR, env=env)
        r = run(["git", "push", "origin", REPO_BRANCH], cwd=WORKDIR,
                env=env, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("git push failed: " + r.stderr[-500:])
        log(job, "تم رفع صفحات الأسعار إلى GitHub")
        result = {"pushed": True, "deployed": trigger_deploy(job)}
        if result["deployed"]:
            result["indexnow"] = submit_indexnow(job)
        job["status"] = "done"
        job["result"] = result
        log(job, "اكتمل نشر الأسعار اليومية ✓")
    except Exception as e:  # noqa: BLE001 - report to the caller
        job["status"] = "error"
        job["error"] = str(e)
        log(job, "خطأ: " + str(e))


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        # The admin panel runs on another origin (3rde.online/adamwnor),
        # so the webhook must allow cross-origin calls from it.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sync-Token")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sync-Token")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"ok": True})
        if self.path.startswith("/harvest-status"):
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            token = (self.headers.get("X-Sync-Token")
                     or (qs.get("token") or [""])[0])
            if not SYNC_TOKEN or not hmac.compare_digest(
                    str(token), SYNC_TOKEN):
                return self._json(401, {"ok": False,
                                        "error": "unauthorized"})
            job_id = (qs.get("job_id") or qs.get("job") or [""])[0]
            with _HARVEST_JOBS_LOCK:
                _prune_harvest_jobs()
                job = HARVEST_JOBS.get(job_id)
            if not job:
                return self._json(404, {"ok": False,
                                        "error": "harvest job not found"})
            return self._json(200, {
                "ok": True, "job_id": job["id"],
                "status": job["status"],
                "progress": {"pages_done": job["pages_done"],
                             "pages_total": job["pages_total"]},
                "result": job.get("result"),
                "error": job.get("error")})
        if self.path.startswith("/sync-status"):
            job_id = self.path.split("job=", 1)[-1].split("&")[0]
            job = JOBS.get(job_id)
            if not job:
                return self._json(404, {"ok": False, "error": "job not found"})
            return self._json(200, {"ok": True, "status": job["status"],
                                    "steps": job["steps"],
                                    "result": job.get("result"),
                                    "error": job.get("error")})
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.path == "/fetch-price":
            payload = self._read_json()
            token = payload.get("token", "")
            if not SYNC_TOKEN or not hmac.compare_digest(
                    token, SYNC_TOKEN):
                return self._json(401, {"ok": False, "error": "unauthorized"})
            url = str(payload.get("url") or "").strip()
            try:
                host = url.split("://", 1)[-1].split("/", 1)[0].lower()
                host = host[4:] if host.startswith("www.") else host
            except Exception:  # noqa: BLE001
                host = ""
            if not url.startswith("http") or host not in FETCH_HOSTS:
                return self._json(400, {"ok": False,
                                        "error": "unsupported store url"})
            try:
                data = fetch_price(url)
            except Exception as e:  # noqa: BLE001 - report to the panel
                return self._json(200, {"ok": False, "error": str(e)})
            return self._json(200, {"ok": True, **data})
        if self.path == "/harvest-category":
            payload = self._read_json()
            token = str(payload.get("token") or "")
            if not SYNC_TOKEN or not hmac.compare_digest(
                    token, SYNC_TOKEN):
                return self._json(401, {"ok": False, "error": "unauthorized"})
            try:
                store, base_url = validate_harvest_url(payload.get("url"))
                page_from = int(payload.get("page_from") or 1)
                page_to = int(payload.get("page_to") or page_from)
            except (ValueError, TypeError) as e:
                return self._json(400, {"ok": False, "error": str(e)})
            if page_from < 1 or page_to < page_from:
                return self._json(400, {"ok": False,
                                        "error": "invalid page range"})
            if page_to - page_from + 1 > HARVEST_MAX_PAGES:
                return self._json(400, {
                    "ok": False,
                    "error": "max " + str(HARVEST_MAX_PAGES)
                    + " pages per harvest call"})
            # Async: a 10-page harvest takes minutes, past the ~100s
            # Cloudflare proxy timeout — start a background job and
            # let the panel poll /harvest-status. The job queues
            # behind JOB_LOCK (sync/publish) inside its own thread.
            job = start_harvest_job(base_url, store, page_from, page_to)
            return self._json(200, {"ok": True, "job_id": job["id"],
                                    "job": job["id"],
                                    "status": job["status"],
                                    "pages_total": job["pages_total"]})
        if self.path == "/publish-prices":
            payload = self._read_json()
            token = str(payload.get("token") or "")
            if not SYNC_TOKEN or not hmac.compare_digest(
                    token, SYNC_TOKEN):
                return self._json(401, {"ok": False, "error": "unauthorized"})
            job = {"id": uuid.uuid4().hex, "status": "running",
                   "steps": [], "result": None, "error": None}
            JOBS[job["id"]] = job

            def _run_publish():
                with JOB_LOCK:
                    do_publish_prices(job)
            threading.Thread(target=_run_publish, daemon=True).start()
            return self._json(200, {"ok": True, "job": job["id"]})
        if self.path != "/sync":
            return self._json(404, {"ok": False, "error": "not found"})
        payload = self._read_json()
        token = str(payload.get("token") or "")
        if not SYNC_TOKEN or not hmac.compare_digest(
                token, SYNC_TOKEN):
            return self._json(401, {"ok": False, "error": "unauthorized"})
        if not isinstance(payload.get("tabs"), dict):
            return self._json(400, {"ok": False,
                                    "error": "missing tabs payload"})
        job = {"id": uuid.uuid4().hex, "status": "running", "steps": [],
               "result": None, "error": None}
        JOBS[job["id"]] = job
        def _run_sync():
            with JOB_LOCK:
                do_sync(job, payload)
        threading.Thread(target=_run_sync, daemon=True).start()
        return self._json(200, {"ok": True, "job": job["id"]})

    def log_message(self, *args):  # keep stdout for job logs only
        pass


if __name__ == "__main__":
    if not SYNC_TOKEN:
        print("WARNING: SYNC_TOKEN is not set — /sync will reject everything")
    print(f"sync webhook listening on :{PORT} (repo {REPO_URL})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
