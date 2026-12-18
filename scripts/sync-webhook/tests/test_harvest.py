#!/usr/bin/env python3
"""Tests for POST /harvest-category (bulk category harvester).

No network, no real store: DOM extraction JS runs against saved HTML
fixtures in headless Chrome; the HTTP handler runs locally with
harvest_category stubbed. If no Chrome/Chromium binary is found the
DOM tests are skipped (reported, not silently passed).

Run: python3 scripts/sync-webhook/tests/test_harvest.py
"""
import glob
import html as html_lib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER_PY = os.path.join(HERE, "..", "server.py")
FIXTURES = os.path.join(HERE, "fixtures")

os.environ.setdefault("SYNC_TOKEN", "test-token-not-a-secret")
spec = importlib.util.spec_from_file_location("sync_server", SERVER_PY)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

FAILURES = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label
          + ((" — " + str(detail)) if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


# ---------------------------------------------------------- allowlist
def test_allowlist():
    ok_cases = [
        ("https://www.jumia.com.eg/ar/smartphones/", "jumia"),
        ("https://www.jumia.com.eg/ar/air-conditioning/", "jumia"),
        ("https://www.jumia.com.eg/ar/kitchen-dinning-small-appliances/",
         "jumia"),
        ("https://www.noon.com/egypt-en/electronics-and-mobiles/"
         "mobiles-and-accessories/mobiles-20905/", "noon"),
        ("https://www.noon.com/egypt-en/home-and-kitchen/"
         "home-appliances-31235/large-appliances/"
         "heating-cooling-and-air-quality/air-conditioners/", "noon"),
    ]
    for url, store in ok_cases:
        got_store, got_url = server.validate_harvest_url(url)
        check("allow " + url, got_store == store and got_url == url)
    bad_cases = [
        "https://www.jumia.com.eg/ar/infinix-smart-20-134515918.html",
        "http://www.jumia.com.eg/ar/smartphones/",
        "https://www.jumia.com.eg/smartphones/",
        "https://www.jumia.com.eg/ar/smartphones/?page=2",
        "https://www.jumia.com.eg/ar/smartphones/#catalog-listing",
        "https://evil.example/ar/smartphones/",
        "https://www.noon.com/egypt-ar/mobiles/",
        "https://www.noon.com/egypt-en/galaxy-a36/N70158922V/p/",
        "https://user:pass@www.jumia.com.eg/ar/smartphones/",
        "https://www.jumia.com.eg:8443/ar/smartphones/",
        "",
        None,
    ]
    for url in bad_cases:
        try:
            server.validate_harvest_url(url)
            check("reject " + str(url), False, "was accepted")
        except ValueError:
            check("reject " + str(url), True)
    check("jumia page url",
          server._harvest_page_url(
              "https://www.jumia.com.eg/ar/smartphones/", "jumia", 3)
          == "https://www.jumia.com.eg/ar/smartphones/"
             "?page=3#catalog-listing")
    check("noon page url",
          server._harvest_page_url(
              "https://www.noon.com/egypt-en/mobiles-20905/", "noon", 2)
          == "https://www.noon.com/egypt-en/mobiles-20905/?page=2")


# ------------------------------------------------------- DOM extraction
def find_chrome():
    env = os.environ.get("CHROME_BIN")
    if env and os.path.isfile(env):
        return env
    for name in ("chromium", "chromium-browser", "google-chrome",
                 "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    pats = [
        os.path.expanduser(
            "~/.cache/ms-playwright/chromium_headless_shell-*/"
            "chrome-headless-shell-linux64/chrome-headless-shell"),
        os.path.expanduser(
            "~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome"),
    ]
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return None


def extract_fixture(chrome, fixture, store):
    with open(os.path.join(FIXTURES, fixture), encoding="utf-8") as f:
        page = f.read()
    script = ("<script>var __extract = " + server._HARVEST_JS + ";\n"
              "var __pre = document.createElement('pre');"
              "__pre.id = 'hv-result';"
              "__pre.textContent = JSON.stringify(__extract('"
              + store + "'));"
              "document.body.appendChild(__pre);</script>")
    page = page.replace("</body>", script + "</body>")
    with tempfile.NamedTemporaryFile(
            "w", suffix=".html", encoding="utf-8", delete=False) as tf:
        tf.write(page)
        tmp = tf.name
    try:
        r = subprocess.run(
            [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
             "--disable-dev-shm-usage", "--dump-dom", "file://" + tmp],
            capture_output=True, text=True, timeout=60)
        m = re.search(r'<pre id="hv-result">(.*?)</pre>', r.stdout, re.S)
        if not m:
            raise RuntimeError("no result in dump-dom: "
                               + (r.stderr or r.stdout)[-400:])
        return json.loads(html_lib.unescape(m.group(1)))
    finally:
        os.unlink(tmp)


def test_dom():
    chrome = find_chrome()
    if not chrome:
        print("SKIP DOM extraction tests — no Chrome/Chromium binary "
              "(set CHROME_BIN)")
        return
    print("using chrome: " + chrome)

    cards = extract_fixture(chrome, "jumia-category.html", "jumia")
    check("jumia card count (dedupe + promo ignored)",
          len(cards) == 3, cards)
    c = cards[0]
    check("jumia name full", "سمارت 20" in c["name"]
          and "128 جيجابايت" in c["name"], c)
    check("jumia price", c["price"] == 8350, c)
    check("jumia old_price", c["old_price"] == 12210, c)
    check("jumia url exact", c["url"] ==
          "https://www.jumia.com.eg/ar/infinix-smart-20-mobile-phone-"
          "with-charger-128gb4gb-shadow-black-134515918.html", c)
    check("jumia image srcset largest", "500x500" in c["image"], c)
    check("jumia rating from stars width", c["rating"] == 4.2, c)
    check("jumia rating_count", c["rating_count"] == 14, c)
    c = cards[1]
    check("jumia lazy data-src image",
          c["image"].endswith("/product/32/2189431/1.jpg"), c)
    check("jumia no old/rating -> null",
          c["old_price"] is None and c["rating"] is None
          and c["rating_count"] is None, c)
    c = cards[2]
    check("jumia arabic-indic price", c["price"] == 14920, c)
    check("jumia explicit rating", c["rating"] == 4.5
          and c["rating_count"] == 123, c)

    cards = extract_fixture(chrome, "noon-category.html", "noon")
    check("noon card count", len(cards) == 2, cards)
    c = cards[0]
    check("noon name", c["name"].startswith("Samsung Galaxy A36"), c)
    check("noon price/old", c["price"] == 20999
          and c["old_price"] == 27999, c)
    check("noon url query stripped", c["url"] ==
          "https://www.noon.com/egypt-en/galaxy-a36-5g-dual-sim-"
          "awesome-black-8gb-ram-256gb-middle-east-version/"
          "N70158922V/p/", c)
    check("noon rating", c["rating"] == 4.6
          and c["rating_count"] == 321, c)
    c = cards[1]
    check("noon data-src over data: placeholder",
          "N70221570V" in c["image"], c)
    check("noon no old price -> null", c["old_price"] is None, c)

    cards = extract_fixture(chrome, "noon-fallback.html", "noon")
    check("noon anchor fallback count", len(cards) == 1, cards)
    if cards:
        check("noon fallback fields",
              cards[0]["price"] == 19899
              and "Midea" in cards[0]["name"], cards[0])


# ------------------------------------------------------------ HTTP smoke
def test_http():
    import time
    calls = []

    def fake_harvest(base_url, store, page_from, page_to, progress=None):
        calls.append((base_url, store, page_from, page_to))
        pages = []
        for page in range(page_from, page_to + 1):
            pages.append({"page": page, "count": 1, "cards": [
                {"name": "x", "price": 100, "old_price": None,
                 "url": "https://www.jumia.com.eg/ar/x-1.html",
                 "image": "", "rating": None, "rating_count": None,
                 "page": page}]})
            if progress is not None:
                progress(len(pages))
        return {"ok": True, "url": base_url, "store": store,
                "pages": pages, "total_cards": len(pages)}

    real = server.harvest_category
    server.harvest_category = fake_harvest
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:" + str(port)

    def post(payload):
        req = urllib.request.Request(
            base + "/harvest-category",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def status(job_id, token="test-token-not-a-secret", header=True):
        req = urllib.request.Request(
            base + "/harvest-status?job_id=" + job_id,
            headers={"X-Sync-Token": token} if header else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def wait_done(job_id, timeout=10):
        deadline = time.time() + timeout
        body = {}
        while time.time() < deadline:
            code, body = status(job_id)
            if code == 200 and body.get("status") in ("done", "error"):
                return code, body
            time.sleep(0.05)
        return 0, body

    try:
        code, body = post({"url": "https://www.jumia.com.eg/ar/smartphones/",
                           "page_from": 1, "page_to": 2})
        check("http no token -> 401", code == 401, (code, body))
        code, body = post({"token": "wrong",
                           "url": "https://www.jumia.com.eg/ar/smartphones/"})
        check("http wrong token -> 401", code == 401, (code, body))
        code, body = post({"token": "test-token-not-a-secret",
                           "url": "https://evil.example/ar/smartphones/"})
        check("http bad url -> 400", code == 400, (code, body))
        code, body = post({"token": "test-token-not-a-secret",
                           "url": "https://www.jumia.com.eg/ar/smartphones/",
                           "page_from": 1, "page_to": 11})
        check("http >10 pages -> 400", code == 400, (code, body))
        code, body = post({"token": "test-token-not-a-secret",
                           "url": "https://www.jumia.com.eg/ar/smartphones/",
                           "page_from": 5, "page_to": 3})
        check("http reversed range -> 400", code == 400, (code, body))

        # Async lifecycle: POST returns a job immediately, polling
        # reaches done with the same result payload shape as before.
        code, body = post({"token": "test-token-not-a-secret",
                           "url": "https://www.jumia.com.eg/ar/smartphones/",
                           "page_from": 1, "page_to": 5})
        check("http start -> 200 job_id",
              code == 200 and bool(body.get("job_id"))
              and body.get("pages_total") == 5, (code, body))
        job_id = body.get("job_id", "")
        code, body = wait_done(job_id)
        check("http poll -> done",
              code == 200 and body.get("status") == "done", (code, body))
        check("http done progress full",
              body.get("progress") == {"pages_done": 5, "pages_total": 5},
              body.get("progress"))
        result = body.get("result") or {}
        check("http done result shape",
              result.get("ok") is True
              and result.get("total_cards") == 5
              and len(result.get("pages") or []) == 5
              and result["pages"][0]["cards"][0]["page"] == 1, result)
        check("http stub called with range",
              calls and calls[-1][2:] == (1, 5), calls)

        # Status auth + unknown job
        code, body = status(job_id, header=False)
        check("status no token -> 401", code == 401, (code, body))
        code, body = status(job_id, token="wrong")
        check("status wrong token -> 401", code == 401, (code, body))
        code, body = status("no-such-job")
        check("status unknown job -> 404", code == 404, (code, body))

        # JOB_LOCK held (sync running): job queues instead of
        # colliding, then runs to done once the lock frees.
        server.JOB_LOCK.acquire()
        try:
            code, body = post(
                {"token": "test-token-not-a-secret",
                 "url": "https://www.jumia.com.eg/ar/smartphones/",
                 "page_from": 1, "page_to": 1})
            check("http busy lock -> queued job",
                  code == 200 and bool(body.get("job_id")), (code, body))
            queued_id = body.get("job_id", "")
            time.sleep(0.3)
            code, body = status(queued_id)
            check("status while lock held -> queued",
                  code == 200 and body.get("status") == "queued"
                  and body["progress"]["pages_done"] == 0, (code, body))
        finally:
            server.JOB_LOCK.release()
        code, body = wait_done(queued_id)
        check("queued job completes after lock frees",
              code == 200 and body.get("status") == "done", (code, body))

        # Job error surfaces via status, not a hung poll.
        def boom(*a, **k):
            raise RuntimeError("browser exploded")
        server.harvest_category = boom
        code, body = post({"token": "test-token-not-a-secret",
                           "url": "https://www.jumia.com.eg/ar/smartphones/",
                           "page_from": 1, "page_to": 1})
        code, body = wait_done(body.get("job_id", ""))
        check("job error -> status error",
              code == 200 and body.get("status") == "error"
              and "browser exploded" in (body.get("error") or ""),
              (code, body))
    finally:
        httpd.shutdown()
        server.harvest_category = real


if __name__ == "__main__":
    test_allowlist()
    test_dom()
    test_http()
    print("FAILURES: " + str(len(FAILURES))
          + ((" — " + ", ".join(FAILURES)) if FAILURES else ""))
    sys.exit(1 if FAILURES else 0)
