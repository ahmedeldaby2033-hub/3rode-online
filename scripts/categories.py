#!/usr/bin/env python3
"""Generic category definitions for 3rde.online (5000+ products program).

ONE place defining every non-phone category: URL slug, Arabic names,
Google Sheet tab name, raw export file, and category-specific spec
fields. Consumed by scripts/build.py (pages) and scripts/sync.py
(Sheet tab refresh + image download). Adding a category = adding one
dict here + creating its Sheet tab with the headers from
category_headers() — no other code changes.

Phones are NOT a category here: they keep their dedicated pipeline
(الورقة1 -> data/raw/sheet1.json -> /mobiles/) untouched.

Generic schema (shared by all category tabs, Arabic headers mirroring
الورقة1 conventions). Column order matters only for the Sheet itself:
keep «رابط الأفلييت» LAST, exactly like column AU in الورقة1, and when
sorting/adding rows in the Sheet always select ALL columns through it
(the AU misalignment lesson). build.py reads cells by header NAME, so
extra columns are harmless.

Grouping: offers group into one product page by (brand, model,
variant). «المتغير» is the variant text that distinguishes pages of
the same model (e.g. «1.5 حصان بارد فقط», «55 بوصة 4K», «14 قدم»).
Leave it empty when the model alone is the product.
"""

# Shared columns, in Sheet order. Category spec fields are inserted
# before «المواصفات الكاملة» (see category_headers).
BASE_HEADERS = [
    "اسم المنتج",
    "الاسم باللغة العربية",
    "الماركة",
    "الموديل",
    "المتغير",
    "رابط المنتج",
    "المتجر",
    "البائع",
    "السعر الحالي (بعد الخصم) - جنيه",
    "السعر قبل الخصم - جنيه",
    "نسبة الخصم %",
    "التوفر",
    "التقييم",
    "عدد التقييمات",
    "اللون",
    "الضمان",
    "الشحن / التوصيل",
    "تاريخ آخر تحديث",
    "ملاحظات",
    "رابط صورة المنتج",
    "سنة الإصدار",
    # <-- category spec fields go here
    "المواصفات الكاملة",
    "المميزات",
    "العيوب",
    "روابط صور إضافية",
    "رابط الأفلييت",
]

# Header names build.py looks up (kept as constants so a rename here
# renames everywhere).
H = {
    "name": "اسم المنتج",
    "name_ar": "الاسم باللغة العربية",
    "brand": "الماركة",
    "model": "الموديل",
    "variant": "المتغير",
    "url": "رابط المنتج",
    "store": "المتجر",
    "seller": "البائع",
    "price": "السعر الحالي (بعد الخصم) - جنيه",
    "old_price": "السعر قبل الخصم - جنيه",
    "discount": "نسبة الخصم %",
    "availability": "التوفر",
    "rating": "التقييم",
    "rating_count": "عدد التقييمات",
    "color": "اللون",
    "warranty": "الضمان",
    "shipping": "الشحن / التوصيل",
    "last_update": "تاريخ آخر تحديث",
    "notes": "ملاحظات",
    "image": "رابط صورة المنتج",
    "year": "سنة الإصدار",
    "full_specs": "المواصفات الكاملة",
    "pros": "المميزات",
    "cons": "العيوب",
    "extra_images": "روابط صور إضافية",
    "affiliate": "رابط الأفلييت",
}

CATEGORIES = [
    {
        "slug": "air-conditioning",
        "name_ar": "تكييفات",
        "singular_ar": "تكييف",
        "unit_ar": "تكييفاً",
        "tab": "تكييفات",
        "raw_file": "air-conditioning.json",
        "spec_fields": [
            ("القدرة (حصان)", "القدرة"),
            ("نوع التكييف", "نوع التكييف"),
            ("انفرتر", "انفرتر"),
            ("التغطية (متر مربع)", "التغطية"),
            ("كفاءة الطاقة", "كفاءة الطاقة"),
        ],
        "intro_ar": ("قارن أسعار التكييفات في مصر بين جوميا مصر وأمازون مصر "
                     "ونون مصر — سبليت وشباك ومحمول، بارد فقط وبارد وساخن، "
                     "وانفرتر موفر للكهرباء، بكل القدرات من 1 حصان حتى "
                     "5 حصان."),
    },
    {
        "slug": "large-appliances",
        "name_ar": "أجهزة منزلية كبيرة",
        "singular_ar": "جهاز",
        "unit_ar": "جهازاً",
        "tab": "أجهزة كبيرة",
        "raw_file": "large-appliances.json",
        "spec_fields": [
            ("النوع الفرعي", "النوع"),
            ("السعة", "السعة"),
            ("كفاءة الطاقة", "كفاءة الطاقة"),
        ],
        "intro_ar": ("قارن أسعار الأجهزة المنزلية الكبيرة في مصر بين جوميا "
                     "مصر وأمازون مصر ونون مصر — ثلاجات وديب فريزر وغسالات "
                     "وبوتاجازات وأفران بكل الأحجام والماركات."),
    },
    {
        "slug": "televisions",
        "name_ar": "تلفزيونات",
        "singular_ar": "تلفزيون",
        "unit_ar": "تلفزيوناً",
        "tab": "تلفزيونات",
        "raw_file": "televisions.json",
        "spec_fields": [
            ("حجم الشاشة (بوصة)", "حجم الشاشة"),
            ("دقة الشاشة", "دقة الشاشة"),
            ("نوع الشاشة", "نوع الشاشة"),
            ("سمارت", "سمارت"),
        ],
        "intro_ar": ("قارن أسعار التلفزيونات والشاشات في مصر بين جوميا مصر "
                     "وأمازون مصر ونون مصر — سمارت 4K وQLED وOLED بكل "
                     "الأحجام من 32 حتى 85 بوصة."),
    },
    {
        "slug": "small-appliances",
        "name_ar": "أجهزة صغيرة",
        "singular_ar": "جهاز صغير",
        "unit_ar": "جهازاً",
        "tab": "أجهزة صغيرة",
        "raw_file": "small-appliances.json",
        "spec_fields": [
            ("النوع الفرعي", "النوع"),
            ("القدرة (واط)", "القدرة"),
            ("السعة", "السعة"),
        ],
        "intro_ar": ("قارن أسعار الأجهزة الكهربائية الصغيرة في مصر بين "
                     "جوميا مصر وأمازون مصر ونون مصر — خلاطات وقلايات "
                     "هوائية ومكانس ومكاوي وغلايات وأجهزة مطبخ بكل "
                     "الماركات."),
    },
]

CATEGORY_BY_SLUG = {c["slug"]: c for c in CATEGORIES}


def category_headers(cat):
    """Exact header row for the category's Sheet tab (activation docs
    and sample data both use this — never hand-type the headers)."""
    spec = [h for h, _label in cat["spec_fields"]]
    i = BASE_HEADERS.index("المواصفات الكاملة")
    return BASE_HEADERS[:i] + spec + BASE_HEADERS[i:]
