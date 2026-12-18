# Generic categories (ACs, appliances, TVs) — activation guide

Engine: `scripts/categories.py` is the ONE definition (slug, Arabic
name, Sheet tab, spec fields) shared by `scripts/build.py` and
`scripts/sync.py`. Phones keep their dedicated pipeline untouched.
A category with no data is inactive: no pages, no nav links, and
the build is unaffected — that is the state until the tabs below
exist and hold priced rows.

## URLs

| Category | Index | Brand pages | Product pages |
|---|---|---|---|
| تكييفات | `/air-conditioning/` | `/air-conditioning/brand/<brand>/` | `/air-conditioning/<brand-model-variant>/` |
| أجهزة منزلية كبيرة | `/large-appliances/` | `/large-appliances/brand/<brand>/` | `/large-appliances/<brand-model-variant>/` |
| تلفزيونات | `/televisions/` | `/televisions/brand/<brand>/` | `/televisions/<brand-model-variant>/` |
| أجهزة صغيرة | `/small-appliances/` | `/small-appliances/brand/<brand>/` | `/small-appliances/<brand-model-variant>/` |

Offers group into one product page by (الماركة + الموديل + المتغير).
«المتغير» distinguishes pages of the same model (e.g. «1.5 حصان بارد
فقط», «55 بوصة 4K», «14 قدم»); leave empty when the model alone is
the product. Buy buttons/badge rules are identical to phones
(badge «(أفضل سعر حالياً)» on the cheapest store, never on Noon,
no badge when Noon is cheapest, no price in the badge).

## Activation step 1 — create the Sheet tabs

Create one tab per category with EXACTLY this header row (paste as
row 1). «رابط الأفلييت» stays the LAST column, like column AU in
الورقة1: when sorting/adding rows always select ALL columns through
it. Store values: جوميا / أمازون / نون. Discount as negative int
(e.g. -17). Last update as DD-MM-YYYY. Rows without a price, brand
or model are skipped by the build.

### تبويب «تكييفات» (تكييفات) — 31 columns

```
اسم المنتج	الاسم باللغة العربية	الماركة	الموديل	المتغير	رابط المنتج	المتجر	البائع	السعر الحالي (بعد الخصم) - جنيه	السعر قبل الخصم - جنيه	نسبة الخصم %	التوفر	التقييم	عدد التقييمات	اللون	الضمان	الشحن / التوصيل	تاريخ آخر تحديث	ملاحظات	رابط صورة المنتج	سنة الإصدار	القدرة (حصان)	نوع التكييف	انفرتر	التغطية (متر مربع)	كفاءة الطاقة	المواصفات الكاملة	المميزات	العيوب	روابط صور إضافية	رابط الأفلييت
```

### تبويب «أجهزة كبيرة» (أجهزة منزلية كبيرة) — 29 columns

```
اسم المنتج	الاسم باللغة العربية	الماركة	الموديل	المتغير	رابط المنتج	المتجر	البائع	السعر الحالي (بعد الخصم) - جنيه	السعر قبل الخصم - جنيه	نسبة الخصم %	التوفر	التقييم	عدد التقييمات	اللون	الضمان	الشحن / التوصيل	تاريخ آخر تحديث	ملاحظات	رابط صورة المنتج	سنة الإصدار	النوع الفرعي	السعة	كفاءة الطاقة	المواصفات الكاملة	المميزات	العيوب	روابط صور إضافية	رابط الأفلييت
```

### تبويب «تلفزيونات» (تلفزيونات) — 30 columns

```
اسم المنتج	الاسم باللغة العربية	الماركة	الموديل	المتغير	رابط المنتج	المتجر	البائع	السعر الحالي (بعد الخصم) - جنيه	السعر قبل الخصم - جنيه	نسبة الخصم %	التوفر	التقييم	عدد التقييمات	اللون	الضمان	الشحن / التوصيل	تاريخ آخر تحديث	ملاحظات	رابط صورة المنتج	سنة الإصدار	حجم الشاشة (بوصة)	دقة الشاشة	نوع الشاشة	سمارت	المواصفات الكاملة	المميزات	العيوب	روابط صور إضافية	رابط الأفلييت
```

### تبويب «أجهزة صغيرة» (أجهزة صغيرة) — 29 columns

```
اسم المنتج	الاسم باللغة العربية	الماركة	الموديل	المتغير	رابط المنتج	المتجر	البائع	السعر الحالي (بعد الخصم) - جنيه	السعر قبل الخصم - جنيه	نسبة الخصم %	التوفر	التقييم	عدد التقييمات	اللون	الضمان	الشحن / التوصيل	تاريخ آخر تحديث	ملاحظات	رابط صورة المنتج	سنة الإصدار	النوع الفرعي	القدرة (واط)	السعة	المواصفات الكاملة	المميزات	العيوب	روابط صور إضافية	رابط الأفلييت
```

## Activation step 2 — Apps Script export (Code.gs, NOT yet applied)

The VPS sync path reads the Apps Script `?action=export` endpoint.
Its tab list in `admin/Code.gs` (doGet, action=export) must gain the
four category tabs, WITH a missing-tab guard — the current code
calls `getSheetByName(name).getDataRange()` unguarded, so listing a
tab that does not exist yet would break the whole export:

```js
['الورقة1', 'ملخص', 'سجل الأسعار', 'المكرر فقط', 'الكوبونات', 'الأدلة', 'الأخبار', 'إعادة التوجيه',
 'تكييفات', 'أجهزة كبيرة', 'تلفزيونات', 'أجهزة صغيرة'].forEach(function (name) {
  var sh = ss().getSheetByName(name);
  if (sh) tabs[name] = sh.getDataRange().getValues();
});
```

Then publish a new Code.gs version and paste the new /exec link
(same flow as the pending V9). The local CLI path in sync.py
already refreshes the category tabs and skips missing/empty ones
without overwriting a good export. Export files land as
`data/raw/<slug>.json` (CLI) or `data/raw/<tab name>` (Apps Script);
build.py reads either.

## Images

sync.py downloads + watermarks category images exactly like phones,
under a namespaced slug (`<category>--<slug>.jpg` in
`site/images/products/`, same key in `data/image-status.json`),
sharing the per-run download limit, phones first.

## الورقة2 (913 general products)

Not migrated automatically: its schema differs (no affiliate column,
mixed categories). Migration = classify its rows into the four
category tabs above (brand/model/variant parsed, AU affiliate links
generated with the JForce suffix) as a reviewed data step, then
retire الورقة2. Until then it stays Sheet-only, as today.

## Local test data

`data/sample-air-conditioning.json` + `data/sample-televisions.json`
(fake-but-realistic) render category pages in a test build ONLY:

```bash
python3 scripts/build.py --out /tmp/site-test --samples
python3 scripts/verify.py --site /tmp/site-test
```

Sample files are ignored without `--samples` and whenever a real
raw export exists, so they can never reach the live site.

## Known limits / decisions for the owner

- Price-history chart/drops and the deals/budget/compare/spec-search
  pages remain phones-only; category products join the main search
  (`/search/`, via `data/categories.json`) once a category is live.
- Noon affiliate: Noon offers link direct until a Noon affiliate
  pattern/link exists (same open item as phones).
- Category index pages render all products as cards (client-side
  filter/sort like /deals/); at thousands of products per category
  this page gets heavy — pagination or brand-first browsing is a
  follow-up decision before publishing very large batches.
