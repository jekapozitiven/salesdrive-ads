#!/usr/bin/env python3
"""
BBB CLUB — сборщик рекламной статистики по кампаниям (SalesDrive → MyDrop → Firebase).

ЭТАП 1 (этот файл сейчас): подключиться к SalesDrive и показать РЕАЛЬНЫЕ поля заказа —
как называется внешний номер, артикул товара, статус. Запусти с SD_PROBE=1.
По результату докрутим ЭТАП 2 (артикул→категория, джойн с MyDrop за дроп/продажной
ценой и статусом апрув, агрегаты по кампаниям в Firebase).

Секреты/переменные (GitHub → Settings → Secrets and variables → Actions):
  SALESDRIVE_URL      (Variable) — домен, напр. blackstreet.salesdrive.me
  SALESDRIVE_API_KEY  (Secret)   — ключ SalesDrive с правом ЧТЕНИЯ заявок
  MYDROP_API_KEY      (Secret)   — тот же ключ MyDrop, что в stats.py (нужен на этапе 2)
  FIREBASE_DB_URL     (Variable) — как в stats.py (нужен на этапе 2)

Лимиты SalesDrive: 10 запросов/мин, 100/час, 1000/сутки — поэтому пауза между страницами.
"""
import os, sys, json, time, re, datetime as dt
from collections import Counter
from urllib.parse import quote, unquote_plus
import requests

SD_URL    = os.environ.get("SALESDRIVE_URL", "").strip().rstrip("/")

# mask-key-1206 (ревью Влада PR #4): значение ключа зеркала (/sd-mirror/<ключ>) нигде не печатается — ни в print,
# ни в трассировке ошибок, ни в файлах. Подмена на «<ключ>» на уровне stdout/stderr — ловит и то, что напечатают requests/urllib3.
_MIRROR_KEY = (re.search(r"/sd-mirror/([^/?#\s]+)", SD_URL) or [None, None])[1]


class _MaskOut:
    def __init__(self, out):
        self._o = out

    def write(self, t):
        return self._o.write(t.replace(_MIRROR_KEY, "<ключ>") if (_MIRROR_KEY and isinstance(t, str)) else t)

    def flush(self):
        return self._o.flush()

    def __getattr__(self, name):
        return getattr(self._o, name)


if _MIRROR_KEY and len(_MIRROR_KEY) >= 8 and not isinstance(sys.stdout, _MaskOut):
    sys.stdout, sys.stderr = _MaskOut(sys.stdout), _MaskOut(sys.stderr)
SD_KEY    = os.environ.get("SALESDRIVE_API_KEY", "").strip()
# Несколько ключей SalesDrive: основной + до двух дополнительных. Запросы раскидываем
# по кругу (round-robin) — каждый ключ получает ~1/3 нагрузки, а суточная квота = 3×1000.
# Если ключ упёрся в суточный лимит — автоматически переключаемся на следующий живой.
SD_KEYS   = [k for k in (
    SD_KEY,
    os.environ.get("SALESDRIVE_API_KEY2", "").strip(),
    os.environ.get("SALESDRIVE_API_KEY3", "").strip(),
) if k]
if not SD_KEYS:
    SD_KEYS = [SD_KEY]
_sd_key_i = 0          # указатель round-robin
_sd_dead  = set()      # индексы ключей, упёршихся в суточный лимит
DAYS      = int(os.environ.get("SD_DAYS", "14"))
LIMIT     = int(os.environ.get("SD_LIMIT", "100"))
MAX_PAGES = int(os.environ.get("SD_MAX_PAGES", "50"))
SLEEP     = float(os.environ.get("SD_SLEEP", "7"))   # держим < 10 запросов/мин
TIMEOUT   = int(os.environ.get("SD_TIMEOUT", "40"))
PROBE     = os.environ.get("SD_PROBE", "").strip() in ("1", "true", "yes")


# домен сайта -> магазин. Blink подтверждён из примера; остальные добавим по выводу.
SHOP_DOMAINS = {
    "blink.in.ua": "Blink",
    "black-street.com.ua": "Black-street",
    "bonna-shop.com.ua": "Bonna-shop",
}


# ID сайта в поле sajt -> магазин (надёжнее домена: есть даже без ссылки).
SAJT_TO_SHOP = {"22": "Black-street", "21": "Bonna-shop", "19": "Blink"}

# Категорию по артикулу берём из уже готового индекса приложения «Товары»
# (Cloudflare Worker + KV). Он сам ходит в Prom/Horoshop, нормализует артикулы
# и связывает магазины по алиасам. Токены магазинов сборщику НЕ нужны.
WORKER_URL = os.environ.get(
    "TOVARY_WORKER_URL", "https://cold-sea-36e7tovary.bonnashops.workers.dev").rstrip("/")

_cat_cache = {}

# магазин заказа -> ключ магазина в воркере «Товары» (чтобы категория тянулась
# СТРОГО из каталога этого магазина, а не из склеенной межмагазинной карточки).
SHOP_TO_STORE = {"Black-street": "blackstreet", "Bonna-shop": "bonna", "Blink": "blink"}


def product_of(sku, store=None):
    """Артикул -> карточка товара из «Товары» (/lookup). Кэш по (магазин, артикул).
    Возвращает {category, name, img} (или None-поля, если не найдено)."""
    key = (sku or "").strip()
    if not key:
        return {"category": None, "name": "", "img": ""}
    ck = f"{store or ''}|{key}"
    if ck in _cat_cache:
        return _cat_cache[ck]
    out = {"category": None, "name": "", "img": ""}
    try:
        body = {"article": key}
        if store:
            body["store"] = store
        r = requests.post(WORKER_URL + "/lookup", json=body, timeout=20)
        if r.status_code == 200:
            j = r.json()
            if j.get("found"):
                p = j.get("product") or {}
                imgs = p.get("images") or []
                img = ""
                if imgs:
                    first = imgs[0]
                    img = first.get("url") if isinstance(first, dict) else str(first)
                out = {"category": p.get("category") or None,
                       "name": p.get("name") or "", "img": img or ""}
    except Exception as e:
        print(f"  lookup error {key!r}: {e}")
    _cat_cache[ck] = out
    return out


def category_of(sku, store=None):
    """Артикул -> категория (обёртка над product_of)."""
    return product_of(sku, store)["category"]


# --- название товара -> кампания Google Ads (из ads-google-skucamp, пишет Google-скрипт) ---
# SKUCAMP[source] = { ключ_названия: "Название кампании" }.
# item_id в Google — числовой id фида, которого нет в наших заказах; общее поле — НАЗВАНИЕ товара
# (и у нас, и в Merchant — из одного фида Prom). Разные бренды -> разные названия -> нужная кампания.
SKUCAMP = {}
_SIZES = {"xs", "s", "m", "l", "xl", "xxl", "xxxl", "xxxxl"}


def _title_key(s):
    """Нормализация названия -> стабильный ключ (совпадает с normTitle в Google-скрипте):
    нижний регистр, только буквы/цифры (пробел-разделитель), убрать хвостовой размер, первые 90 симв."""
    s = re.sub(r"[\W_]+", " ", (s or "").lower(), flags=re.UNICODE).strip()
    s = re.sub(r"\s+", " ", s)
    parts = s.split(" ") if s else []
    n = 0
    while len(parts) > 1 and n < 3:
        last = parts[-1]
        if last in _SIZES or re.match(r"^\d{2,3}$", last):
            parts.pop(); n += 1
        else:
            break
    return " ".join(parts)[:90]


def load_skucamp():
    """Тянет ads-google-skucamp (по всем магазинам) и строит SKUCAMP: источник -> {ключ_названия: кампания}."""
    global SKUCAMP
    SKUCAMP = {}
    if not FIREBASE_DB_URL:
        return
    try:
        r = requests.get(f"{FIREBASE_DB_URL}/shop-reports/ads-google-skucamp.json", timeout=40)
        data = r.json() if r.status_code == 200 else None
    except Exception as e:
        print(f"skucamp: не загрузил ({e})")
        return
    if not isinstance(data, dict):
        return
    for shop, pairs in data.items():
        src = fbkey(shop)
        idx = SKUCAMP.setdefault(src, {})
        for pair in (pairs or []):
            if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                continue
            key, camp = pair[0], pair[1]
            if not key or not camp:
                continue
            idx.setdefault(str(key), camp)   # ключ уже нормализован Google-скриптом
    summ = ", ".join(f"{k.split('-')[-1]}={len(v)}" for k, v in SKUCAMP.items())
    print("skucamp: " + (summ or "пусто"))


def camp_of(source, names):
    """Кампания заказа по названию товара (первое название, совпавшее с картой skucamp)."""
    idx = SKUCAMP.get(fbkey(source)) or {}
    if not idx:
        return ""
    for nm in (names or []):
        k = _title_key(nm)
        if k and k in idx:
            return idx[k]
    return ""


def _dom(h):
    m = re.search(r"https?://([^/]+)", h or "")
    return m.group(1).lower().replace("www.", "") if m else ""


def shop_of(order):
    s = str(order.get("sajt"))
    if s in SAJT_TO_SHOP:
        return SAJT_TO_SHOP[s]
    for p in order.get("products") or []:      # запасной вариант — по домену ссылки
        d = _dom(p.get("href"))
        if d in SHOP_DOMAINS:
            return SHOP_DOMAINS[d]
    return "?"


def norm_sku(s):
    """База артикула без вариаций. База — заглавными, вариации — строчными/в скобках."""
    s = (s or "").strip()
    s = re.sub(r"\s*\(.*$", "", s)     # обрезать от первой "(" — (B), (коп1)L …
    s = s.split("/")[0].strip()        # компаунд "Rap-RD266/RD015" -> "Rap-RD266"
    s = re.sub(r"[a-z]\d*$", "", s)     # хвост-вариация строчными: q2, q, l (базы — ЗАГЛАВНЫМИ)
    return re.sub(r"\s+", "", s).lower()


# Источник в MyDrop по логике: сайт (домен) + Витрати (expensesAmount).
# Витрати пусто -> "Сайт-<магазин>" (Google-трафик, НУЖЕН);
# Витрати есть  -> "Prom-<магазин>" (Пром, НЕ нужен);
# Blink -> всегда "Хор-Blink".
WANTED_SOURCES = {"Сайт-Black-street", "Сайт-Bonna-shop", "Хор-Blink", "Хор-Blink-FB", "Сайт-Black-street-FB"}

# поля SalesDrive, где может лежать «джерело»; значение-маркер Facebook
_FB_SOURCE_FIELDS = ("utmSource", "utm_source", "trafficSource", "source", "джерело", "dzherelo")
_FB_MARKERS = ("fb", "facebook", "фейс", "фб")

def _is_fb(o):
    """Заказ пришёл с Facebook: в поле «джерело» (utmSource/trafficSource/…) есть fb/facebook."""
    for k in _FB_SOURCE_FIELDS:
        v = str(o.get(k) or "").lower()
        if any(mk in v for mk in _FB_MARKERS):
            return True
    return False


def _dec_camp(v):
    """utm_campaign из SalesDrive -> как в Facebook: '+' и %xx раскодируем в пробелы/символы."""
    s = str(v or "").strip()
    if not s:
        return ""
    try:
        return unquote_plus(s).strip()
    except Exception:
        return s


def _fb_field_probe(orders):
    """ДИАГНОСТИКА: ищет среди заказов Blink, в каком поле лежит значение 'fb'/'facebook'
    (поле «Джерело» в API может называться иначе) -> Firebase shop-reports/fb-field-probe."""
    if not FIREBASE_DB_URL:
        return
    from collections import Counter
    fields = Counter()
    samples = {}
    blink_n = 0
    for o in orders:
        if not isinstance(o, dict) or shop_of(o) != "Blink":
            continue
        blink_n += 1
        for k, v in o.items():
            if isinstance(v, str):
                vl = v.strip().lower()
                if vl and len(vl) < 40 and (vl == "fb" or "facebook" in vl or vl.startswith("fb")):
                    fields[str(k)] += 1
                    samples.setdefault(str(k), v[:40])
    try:
        requests.put(f"{FIREBASE_DB_URL}/shop-reports/fb-field-probe.json",
                     data=json.dumps({"at": dt.datetime.utcnow().isoformat(),
                                      "blinkOrders": blink_n, "fields": dict(fields), "samples": samples},
                                     ensure_ascii=False).encode("utf-8"),
                     headers={"Content-Type": "application/json"}, timeout=40)
        print(f"fb-probe: Blink {blink_n}, поля с fb: {dict(fields)}")
    except Exception as e:
        print(f"fb-probe: {e}")


def site_source(o):
    shop = shop_of(o)                      # Black-street / Bonna-shop / Blink / "?..."
    vyt = o.get("expensesAmount") or 0
    if shop == "Blink":
        return "Хор-Blink-FB" if _is_fb(o) else "Хор-Blink"   # Facebook-трафик Blink — отдельный источник
    if shop in ("Black-street", "Bonna-shop"):
        if shop == "Black-street" and _is_fb(o) and not vyt:
            return "Сайт-Black-street-FB"   # Facebook-трафик Black-street (сайт) — отдельный источник
        return ("Prom-" if vyt else "Сайт-") + shop
    return None                            # неизвестный сайт


def extract(o):
    prods = o.get("products") or []
    main = [p for p in prods if not p.get("upsell")]
    ups = [p for p in prods if p.get("upsell")]
    amt = lambda p: (p.get("price") or 0) * (p.get("amount") or 1)
    _ph = (o.get("primaryContact") or {}).get("phone") or ""
    if not _ph:
        for _c in (o.get("contacts") or []):
            if _c.get("phone"):
                _ph = _c.get("phone"); break
    return {
        "id": o.get("id"),
        "externalId": o.get("externalId"),
        "phone": re.sub(r"\D", "", str(_ph))[-9:],
        "date": (o.get("orderTime") or "")[:10],
        "statusId": o.get("statusId"),
        "shop": shop_of(o),
        "sajt": o.get("sajt"),
        "expenses": o.get("expensesAmount"),
        "payed": _num(o.get("payedAmount")),        # SalesDrive «Оплачено» (полная или задаток — см. _pay_by_sd)
        "amount": _num(o.get("paymentAmount")),     # SalesDrive «Сума» заказа
        "comment": str(o.get("comment") or ""),
        "source": site_source(o),
        "utmCampaign": _dec_camp(o.get("utmCampaign") or o.get("utm_campaign") or ""),
        "skus": [p.get("sku") for p in main],
        "mainItems": [{"sku": p.get("sku"), "price": amt(p),
                       "href": p.get("href") or "", "name": p.get("text") or p.get("name") or ""}
                      for p in main],
        "mainSum": sum(amt(p) for p in main),
        "upsells": [{"name": p.get("text"), "price": p.get("price")} for p in ups],
        "upsellSum": sum(amt(p) for p in ups),
    }


def _base():
    u = SD_URL
    if not u.startswith("http"):
        u = "https://" + u
    return u


# --- sd-limit-1206: общий учёт лимита SalesDrive (10/мин, 100/ч, 1000/сутки на /api/order/list/ — на АККАУНТ, вместе с frosty).
# Файл того же формата, что scripts/cfrun/sd-usage.mjs на сервере; сервер складывает (/api/cfrun?op=sd_limit, «Здоровье»).
# На сервере задача «Реклама» работает в папке data/ads → data/ads/sd-usage.json. Учёт не должен ронять прогон.
SD_USAGE_FILE = os.environ.get("SD_USAGE_FILE", "sd-usage.json")
SD_EXIT_LIMIT = 3   # код выхода «SalesDrive отказал по лимиту — данных нет»: «Здоровье» видит упавший прогон, а не зелёный
SD_EXIT_DOWN = 4    # код выхода «SalesDrive недоступний» (5xx) — не путать с лимитом
SD_5XX_TRIES = int(os.environ.get("SD_5XX_TRIES", "3"))


def _sd_is_limit(status, text):
    """лимит: 429, или 400 с ЯВНЫМ «API limit reached» (400 про параметр limit — не лимит; ревью Влада)"""
    return status == 429 or (status == 400 and "api limit reached" in str(text or "").lower())


def _sd_usage(path, limited, now=None):
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        hk, dk, iso = now.strftime("%Y-%m-%dT%H"), now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        try:
            u = json.load(open(SD_USAGE_FILE, encoding="utf-8"))
            if not (isinstance(u, dict) and u.get("v") == 1 and isinstance(u.get("hours"), dict)):
                raise ValueError
        except Exception:
            u = {"v": 1, "who": "collector", "hours": {}, "days": {}, "last_limit_at": None, "last_limit_path": None, "updated_at": None}
        is_list = 1 if re.match(r"^/api/order/list/?$", path) else 0
        h = u["hours"].setdefault(hk, {"n": 0, "list": 0, "limited": 0})
        h["n"] += 1; h["list"] += is_list; h["limited"] += 1 if limited else 0
        d = u.setdefault("days", {}).setdefault(dk, {"n": 0, "list": 0})
        d["n"] += 1; d["list"] += is_list
        if limited:
            u["last_limit_at"], u["last_limit_path"] = iso, path[:80]
        u["updated_at"] = iso
        for k in sorted(u["hours"])[:-48]:
            del u["hours"][k]
        for k in sorted(u["days"])[:-3]:
            del u["days"][k]
        tmp = SD_USAGE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(u, f)
        os.replace(tmp, SD_USAGE_FILE)
    except Exception as e:
        print(f"sd-usage: {e}")


def _sd_get(path, **kw):
    """GET к SalesDrive API с учётом в sd-usage.json (сколько запросов и был ли отказ по лимиту)."""
    r = requests.get(_base() + path, **kw)
    limited = False
    if r.status_code in (429, 400):
        try:
            limited = _sd_is_limit(r.status_code, r.text)
        except Exception:
            limited = r.status_code == 429
    # sd-mirror-count (№47): «Реклама» читает через зеркало CF frosty-base (/sd-mirror/<токен>) — это НЕ запрос к SalesDrive
    # (зеркало отдаёт из своей памяти), в лимит SalesDrive не идёт и в учёт не пишется; его чтения SalesDrive считает CF (/health).
    if "/sd-mirror/" not in _base():
        _sd_usage(path, limited)
    return r


def _next_key():
    """Следующий живой ключ по кругу (round-robin). None — если все упёрлись в лимит."""
    global _sd_key_i
    n = len(SD_KEYS)
    for _ in range(n):
        i = _sd_key_i % n
        _sd_key_i += 1
        if i not in _sd_dead:
            return i, SD_KEYS[i]
    return None, None


def fetch_page(page, date_from):
    """Страница заказов SalesDrive. sd-limit-1206 b (ревью Влада): 429 — сразу код 3 без повторов (каждый повтор
    тоже съедает лимит аккаунта); 400 «API limit reached» — ключ мёртв, следующий ключ; все ключи мёртвы — код 3;
    5xx — не больше SD_5XX_TRIES попыток, затем код 4 «SalesDrive недоступний» (это не лимит)."""
    params = {
        "page": page,
        "limit": LIMIT,
        "filter[orderTime][from]": date_from,
        "filter[statusId]": "__ALL__",
    }
    tries_5xx = 0
    while True:
        ki, key = _next_key()
        if key is None:
            print("SalesDrive: все ключи упёрлись в суточный лимит — прогон БЕЗ данных, код 3 "
                  "(следующий по расписанию доберёт после сброса квоты).")
            sys.exit(SD_EXIT_LIMIT)
        r = _sd_get("/api/order/list/", params=params,
                    headers={"Form-Api-Key": key}, timeout=TIMEOUT)
        if r.status_code == 200:
            try:
                return r.json()
            except Exception:
                raise SystemExit(f"SalesDrive вернул не-JSON: {r.text[:400]}")
        if r.status_code == 429:
            print(f"SalesDrive 429 (ключ #{ki + 1}) — лимит запросов: прогон БЕЗ данных, код 3, без повторов.")
            sys.exit(SD_EXIT_LIMIT)
        if _sd_is_limit(r.status_code, r.text):
            print(f"SalesDrive: ключ #{ki + 1} упёрся в суточный лимит — переключаюсь на следующий.")
            _sd_dead.add(ki)
            continue
        if 500 <= r.status_code <= 599:
            tries_5xx += 1
            if tries_5xx >= SD_5XX_TRIES:
                print(f"SalesDrive недоступний: HTTP {r.status_code} {tries_5xx} раз подряд — прогон БЕЗ данных, код 4.")
                sys.exit(SD_EXIT_DOWN)
            print(f"SalesDrive {r.status_code} (ключ #{ki + 1}) — жду 10s, попытка {tries_5xx}/{SD_5XX_TRIES}")
            time.sleep(10)
            continue
        raise SystemExit(f"SalesDrive HTTP {r.status_code}: {r.text[:400]}")


def orders_from(resp):
    if isinstance(resp, dict):
        for k in ("data", "orders", "result", "items"):
            if isinstance(resp.get(k), list):
                return resp[k]
    if isinstance(resp, list):
        return resp
    return []


SD_META_FIELDS = {}   # meta.fields из ответа /api/order/list/ (ключ поля -> {label,type,...}) — для поиска «Сами оформили»


def fetch_all(date_from):
    global SD_META_FIELDS
    out, page = [], 1
    while page <= MAX_PAGES:
        resp = fetch_page(page, date_from)
        if isinstance(resp, dict) and not SD_META_FIELDS:
            _mf = (resp.get("meta") or {}).get("fields")
            if isinstance(_mf, dict):
                SD_META_FIELDS = _mf
        batch = orders_from(resp)
        out += batch
        meta = resp if isinstance(resp, dict) else {}
        tp = (meta.get("totals", {}) or {}).get("pages") \
            or (meta.get("pagination", {}) or {}).get("totalPages") \
            or (meta.get("meta", {}) or {}).get("totalPage")
        if tp:
            if page >= int(tp):
                break
        elif len(batch) < LIMIT:
            break
        page += 1
        time.sleep(SLEEP)
    return out


# --- mirror-compare-1206 (№47, перенос зеркала заявок с Cloudflare на сервер): пока «Реклама» читает зеркало CF,
# каждый прогон тем же запросом читает зеркало сервера (тот же ключ /sd-mirror/<ключ>) и пишет расхождения одной строкой
# в лог и в mirror-compare.jsonl (в папке задачи). В Firebase ничего не пишет; к SalesDrive не ходит (оба — зеркала).
# Выключить: SD_COMPARE_BASE="off". Переключение salesdrive_url — только после суток без расхождений.
SD_COMPARE_BASE = os.environ.get("SD_COMPARE_BASE", "https://5-222-43-145.sslip.io/api/cf/frosty").strip().rstrip("/")
MIRROR_COMPARE_FILE = os.environ.get("MIRROR_COMPARE_FILE", "mirror-compare.jsonl")


def _compare_url():
    m = re.search(r"/sd-mirror/([^/]+)", SD_URL)
    if not m or SD_COMPARE_BASE.lower() in ("", "off"):
        return None
    return f"{SD_COMPARE_BASE}/sd-mirror/{m.group(1)}"


def _mask_mirror_key(text):
    """ключ зеркала (/sd-mirror/<ключ>) не попадает ни в лог, ни в файл — ревью Влада PR #4"""
    t = re.sub(r"(/sd-mirror/)[^/\s'\"?]+", r"\1<ключ>", str(text or ""))
    return t.replace(_MIRROR_KEY, "<ключ>") if _MIRROR_KEY else t


MIRROR_FRESH_MIN = int(os.environ.get("MIRROR_FRESH_MIN", "10") or 10)   # PR #6: моложе — «свежие» (CF опрашивает раз в ~5 мин, сервер — вебхук сразу)
MIRROR_EX_MAX = 2000   # потолок номеров в одной строке (защита размера лога)


def _kyiv_utc(s):
    """updateAt SalesDrive «YYYY-MM-DD HH:MM:SS» (время Киева) → aware UTC datetime; не разобрали — None"""
    try:
        from zoneinfo import ZoneInfo
        t = dt.datetime.strptime(str(s or "").strip()[:19], "%Y-%m-%d %H:%M:%S")
        return t.replace(tzinfo=ZoneInfo("Europe/Kyiv")).astimezone(dt.timezone.utc)
    except Exception:
        return None


def _id_key(i):
    return (0, int(i)) if str(i).isdigit() else (1, str(i))


def mirror_diff(a_orders, b_orders, now=None, fresh_min=None):
    """Чистая функция: сравнение двух списков заявок по id, статусу и сумме.
    PR #6 (№47): заявка, изменённая (updateAt в любом из зеркал) меньше чем за fresh_min минут до сравнения, — «свежая»:
    это отставание опроса CF, а не ошибка. ok:false — только по расхождениям старше. Номера — все (ex — старые, fresh — свежие)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    fresh_min = MIRROR_FRESH_MIN if fresh_min is None else fresh_min
    A = {str(o.get("id")): o for o in a_orders if isinstance(o, dict)}
    B = {str(o.get("id")): o for o in b_orders if isinstance(o, dict)}
    both = set(A) & set(B)
    st = [i for i in both if str(A[i].get("statusId")) != str(B[i].get("statusId"))]
    sm = [i for i in both if _num(A[i].get("paymentAmount")) != _num(B[i].get("paymentAmount"))]
    diff = set(A) ^ set(B) | set(st) | set(sm)
    edge = now - dt.timedelta(minutes=fresh_min)

    def is_fresh(i):
        ts = [t for t in (_kyiv_utc((A.get(i) or {}).get("updateAt")), _kyiv_utc((B.get(i) or {}).get("updateAt"))) if t]
        return bool(ts) and max(ts) >= edge   # время неизвестно — считаем старой (строже)
    fresh = sorted((i for i in diff if is_fresh(i)), key=_id_key)
    old = sorted((i for i in diff if i not in set(fresh)), key=_id_key)
    return {"a": len(A), "b": len(B), "only_a": len(set(A) - set(B)), "only_b": len(set(B) - set(A)),
            "status": len(st), "sum": len(sm), "old": len(old), "fresh_n": len(fresh), "fresh_min": fresh_min,
            "ex": old[:MIRROR_EX_MAX], "fresh": fresh[:MIRROR_EX_MAX]}


def mirror_compare(orders, date_from):
    url = _compare_url()
    if not url:
        return None
    other, page = [], 1
    try:
        while page <= MAX_PAGES:
            r = requests.get(url + "/api/order/list/", params={"page": page, "limit": LIMIT, "filter[orderTime][from]": date_from,
                             "filter[statusId]": "__ALL__"}, timeout=TIMEOUT)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            resp = r.json()
            batch = orders_from(resp)
            other += batch
            tp = (resp.get("totals", {}) or {}).get("pages") if isinstance(resp, dict) else None
            if (tp and page >= int(tp)) or (not tp and len(batch) < LIMIT):
                break
            page += 1
        d = mirror_diff(orders, other)
        d["ok"] = d["old"] == 0   # PR #6: свежие (моложе MIRROR_FRESH_MIN мин) — отставание опроса CF, не ошибка
    except Exception as e:
        d = {"ok": False, "error": _mask_mirror_key(str(e))[:200]}
    d["at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("СРАВНЕНИЕ ЗЕРКАЛ (CF / сервер): " + json.dumps(d, ensure_ascii=False))
    try:
        with open(MIRROR_COMPARE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"mirror-compare: {e}")
    return d


def probe(resp):
    print("Верхний уровень ответа, ключи:",
          list(resp.keys()) if isinstance(resp, dict) else type(resp).__name__)
    orders = orders_from(resp)
    print(f"Заказов на странице: {len(orders)}")
    if not orders:
        print("Пусто. Проверь: домен SALESDRIVE_URL, ключ, что за период есть заказы.")
        # покажем весь ответ, чтобы понять структуру
        print(json.dumps(resp, ensure_ascii=False, indent=2)[:2000])
        return
    o = orders[0]
    print("\n=== ПРИМЕР ЗАКАЗА — ключи верхнего уровня ===")
    print(", ".join(sorted(o.keys())))
    print("\n=== ПРИМЕР ЗАКАЗА — полный JSON (обрезан) ===")
    print(json.dumps(o, ensure_ascii=False, indent=2)[:4500])

    # кандидаты: внешний номер
    ext = [k for k in o if "extern" in k.lower()
           or k.lower() in ("externalid", "orderid", "ttn", "sajt", "number")]
    print("\nВозможные поля ВНЕШНЕГО НОМЕРА:", ext or "— не нашёл, гляну по JSON выше")

    # кандидаты: список товаров + артикул
    prod_key = None
    for k, v in o.items():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            kk = [str(x).lower() for x in v[0].keys()]
            if any(("sku" in x or "articul" in x or "артик" in x or "vendor" in x) for x in kk):
                prod_key = k
                break
    if prod_key:
        print(f"Товары в поле '{prod_key}'. Ключи позиции:",
              ", ".join(sorted(o[prod_key][0].keys())))
    else:
        print("Список товаров с артикулом авто не нашёл — определим по JSON выше.")

    # кандидаты: статус
    st = [k for k in o if "status" in k.lower()]
    print("Возможные поля СТАТУСА:", st)

    # частота полей по всем заказам
    c = Counter()
    for x in orders:
        if isinstance(x, dict):
            c.update(x.keys())
    print("\n=== ЧАСТОТА ПОЛЕЙ (топ-40) ===")
    for k, n in c.most_common(40):
        print(f"  {k}: {n}")

    # --- значения ключевых полей по первым заказам (для выбора схемы привязки) ---
    def dom(h):
        m = re.search(r"https?://([^/]+)", h or "")
        return m.group(1) if m else ""
    print("\n=== КЛЮЧЕВЫЕ ПОЛЯ (первые 10 заказов, без апселов) ===")
    for x in orders[:10]:
        prods = [p for p in (x.get("products") or []) if not p.get("upsell")]
        skus = [p.get("sku", "") for p in prods]
        doms = sorted({dom(p.get("href")) for p in prods if p.get("href")})
        print(f"id={x.get('id')} externalId={x.get('externalId')!r} sajt={x.get('sajt')!r} "
              f"formId={x.get('formId')} statusId={x.get('statusId')} "
              f"utmSource={x.get('utmSource')!r} utmMedium={x.get('utmMedium')!r} "
              f"utmCampaign={x.get('utmCampaign')!r} campaignId={x.get('campaignId')!r} "
              f"shops={doms} sku={skus}")
    n_ext = sum(1 for x in orders if x.get("externalId"))
    print(f"\nИз {len(orders)} заказов: с externalId={n_ext} (ключ для джойна с MyDrop)")

    # --- разбор: сайт + Витрати -> источник, основное + допродажа ---
    print("\n=== РАЗБОР ЗАКАЗА (первые 15) ===")
    for x in orders[:15]:
        e = extract(x)
        print(f"ext={e['externalId']!r} sajt={e['sajt']!r} Витрати={e['expenses']!r} -> ИСТОЧНИК={e['source']} "
              f"| магазин={e['shop']} sku={e['skus']} осн={e['mainSum']} доп={e['upsellSum']}")

    # сколько заказов в каждый источник (нам нужны только 3 сайтовых)
    sc = Counter(extract(x)["source"] for x in orders)
    print("\n=== ИСТОЧНИКИ (по логике сайт+Витрати) ===")
    for s, n in sc.most_common():
        mark = "  <- НУЖЕН" if s in WANTED_SOURCES else ""
        print(f"  {s}: {n}{mark}")

    # какие значения принимает поле sajt
    sj = Counter(str(x.get("sajt")) for x in orders)
    print("\n=== ЗНАЧЕНИЯ ПОЛЯ 'sajt' ===")
    for s, n in sj.most_common(10):
        print(f"  {s!r}: {n}")

    # распределение statusId + справочник статусов из meta (id -> назва)
    print("\n=== statusId В ЗАКАЗАХ ===")
    for sid, n in Counter(x.get("statusId") for x in orders).most_common():
        print(f"  {sid}: {n}")
    print("\n=== СПРАВОЧНИК СТАТУСОВ (id -> назва) ===")
    fields = (resp.get("meta") or {}).get("fields") or {}
    stf = None
    for fk, fv in fields.items():
        lab = str((fv or {}).get("label", "")).lower()
        if fk.lower() in ("statusid", "status") or "статус" in lab or "status" in lab:
            stf = (fk, fv)
            break
    if stf:
        fk, fv = stf
        print(f"поле: {fk} ({fv.get('label')})")
        for opt in (fv.get("options") or []):
            print(f"  id={opt.get('value')} -> {opt.get('text')}")
    else:
        print("поле статуса не нашёл. Ключи meta.fields:", list(fields.keys()))

    # === КАТЕГОРИЯ ПО АРТИКУЛУ через воркер «Товары» (/lookup) ===
    # Воркер сам нормализует артикул и связывает магазины по алиасам.
    print(f"\n=== КАТЕГОРИЯ ПО АРТИКУЛУ (через {WORKER_URL}/lookup) ===")
    total = matched = shown = 0
    per_t = Counter()
    per_m = Counter()
    ex_nf = []
    for x in orders:
        e = extract(x)
        if e["source"] not in ("Сайт-Black-street", "Сайт-Bonna-shop", "Хор-Blink"):
            continue
        for sku in e["skus"]:
            if not sku:
                continue
            total += 1
            per_t[e["shop"]] += 1
            cat = category_of(sku)
            if cat:
                matched += 1
                per_m[e["shop"]] += 1
                tag = cat
            else:
                tag = "(нет категории)"
                if len(ex_nf) < 15:
                    ex_nf.append(f"{e['shop']}:{sku!r}")
            if shown < 18:
                print(f"  {e['shop']}: {sku!r} -> {tag}")
                shown += 1
    print(f"\nВсего артикулов: {total} | с категорией: {matched} | без: {total - matched}")
    for shop in per_t:
        print(f"  {shop}: {per_m[shop]}/{per_t[shop]}")
    if ex_nf:
        print("Без категории (примеры):", ", ".join(ex_nf))


FIREBASE_DB_URL = os.environ.get("FIREBASE_DB_URL", "").strip().rstrip("/")
# возвраты — опубликованная CSV Google-таблицы (вкладка «Возвраты 2026»).
RETURNS_CSV_URL = os.environ.get("RETURNS_CSV_URL",
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vTgZgQQ39On4qJGlcUQleaKEoEPDmtJeG2ZavlkQwKZFA1bs74T4Fl9XqzkFVs4CmGSxjjv4dzlohHs/pub?gid=1149123774&single=true&output=csv")
RETURNS_YEAR = int(os.environ.get("RETURNS_YEAR", "2026"))
# статусы SalesDrive, которые считаем «апрув» (через запятую в секрете APRUV_STATUS).
APRUV_STATUS = {s.strip() for s in os.environ.get("APRUV_STATUS", "").split(",") if s.strip()}
MIXED_KEY = "__потребує_розподілу__"


def fbkey(s):
    """Ключ Firebase без запрещённых символов . $ # / [ ]."""
    return re.sub(r"[.$#/\[\]]", "_", str(s)).strip() or "_"


def _num(v):
    try:
        return float(v)
    except Exception:
        return 0.0


def order_categories(e):
    """Список уникальных категорий по артикулам основного товара заказа.
    Категория берётся из каталога ИМЕННО магазина заказа (store)."""
    store = SHOP_TO_STORE.get(e["shop"])
    cats = []
    for sku in e["skus"]:
        c = category_of(sku, store)
        if c and c not in cats:
            cats.append(c)
    return cats


def aggregate(orders, margin_by_ext=None):
    """Агрегаты по источник -> день -> категория(кампания). Смешанные -> отдельная корзина.
    margin_by_ext: {внешний_номер: маржа} из MyDrop (по externalId заказа).
    Возвращает (agg, articles), где articles: источник -> катКлюч -> {артикул: кол-во}
    (для раскрытия категории до списка артикулов во вкладке «Реклама»)."""
    mbe = margin_by_ext or {}
    agg = {}
    articles = {}
    for x in orders:
        e = extract(x)
        if e["source"] not in WANTED_SOURCES:
            continue
        day = e["date"]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day or ""):
            continue
        if e["source"].endswith("-FB"):
            # FB-заказы Blink группируем по рекламной кампании (utmCampaign из SalesDrive), а не по категории товара
            _camp = e.get("utmCampaign") or "(без кампанії)"
            catkey, catname = fbkey(_camp), _camp
        else:
            cats = order_categories(e)
            if len(cats) > 1:
                catkey, catname = MIXED_KEY, "Потребує розподілу (кілька категорій)"
            elif cats:
                catkey, catname = fbkey(cats[0]), cats[0]
            else:
                catkey, catname = "_no_cat", "(без категорії)"
        srckey = fbkey(e["source"])
        cell = agg.setdefault(srckey, {}).setdefault(day, {}).setdefault(catkey, {
            "cat": catname, "leads": 0, "approved": 0, "sum": 0.0,
            "upsCount": 0, "upsSum": 0.0, "margin": 0.0, "extIds": [],
        })
        cell["leads"] += 1
        cell["sum"] += e["mainSum"]
        if str(x.get("statusId")) in APRUV_STATUS:
            cell["approved"] += 1
        if e["upsells"]:
            cell["upsCount"] += 1
            cell["upsSum"] += e["upsellSum"]
        _m = mbe.get(str(e["externalId"]))
        cell["margin"] += (_m.get("gross", 0.0) if isinstance(_m, dict) else (_m or 0.0))
        if e["externalId"] and len(cell["extIds"]) < 500:
            cell["extIds"].append(str(e["externalId"]))
        # артикулы этой категории (по магазину) — для раскрытия в приложении
        abucket = articles.setdefault(srckey, {}).setdefault(catkey, {})
        for sku in e["skus"]:
            s = (sku or "").strip()
            if not s:
                continue
            if s in abucket or len(abucket) < 800:
                abucket[s] = abucket.get(s, 0) + 1
    return agg, articles


def push_ads_firebase(agg):
    """PUT агрегатов ПО ДНЯМ в shop-reports/ads/<src>/<day> — история накапливается (старое не стираем)."""
    if not FIREBASE_DB_URL:
        print("FIREBASE_DB_URL пуст — агрегаты не записаны (только показ).")
        return
    n = 0
    for src, days in agg.items():
        for day, cells in days.items():
            url = f"{FIREBASE_DB_URL}/shop-reports/ads/{quote(src, safe='')}/{day}.json"
            requests.put(url, data=json.dumps(cells, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json"}, timeout=60)
            n += 1
    print(f"Firebase ads: записано дней {n} по {len(agg)} источникам")


# ─── тип оплаты заказа (для статистики в «Звіти по магазинах») ──────────────
# ПРАВИЛА ТИПА ОПЛАТЫ (01.11.2026):
#  задаток — ТОЛЬКО если в примечании есть слово «задаток/завдаток» И СРАЗУ ЗА НИМ СУММА («завдаток 200»).
#            Слово без суммы — НЕ задаток.
#  2026-11-28.1 (владелец 28.11): задаток теперь пишут в SalesDrive «Оплачено» (payedAmount):
#    полная оплата — «Оплачено» ≥ «Сума» (paymentAmount) − 1 грн, обе > 0;
#    задаток      — 0 < «Оплачено» < «Сума» − 1 (depAmt = «Оплачено»), по сути наложенный платёж;
#  иначе — накладений платіж.
# Примечание «завдаток 200» проверяется первым (оно главнее «Оплачено»).
# Если «Сума» неизвестна (0) — «Оплачено» > 0 считаем полной оплатой, как раньше.
_DEPOSIT_RX = re.compile(r"(?:за[вй]?д[ао]т[оа]?к|zav?datok)[a-zа-яіїє]*[\s:\-–—=]*(\d{2,5})", re.I)
_DEPOSIT_AMT_RX = _DEPOSIT_RX
_DEPOSIT_WORD_RX = re.compile(r"за[вй]?д[ао]т[оа]?к|zav?datok", re.I)   # просто упоминание задатка (без суммы)

def _deposit_mentioned(*texts):
    """1, если в любом из текстов есть слово «задаток/завдаток» (с суммой или без)."""
    return 1 if any(_DEPOSIT_WORD_RX.search(str(t or "")) for t in texts) else 0

def _pay_by_sd(payed, amount):
    """Тип оплаты по SalesDrive «Оплачено»/«Сума» → (pay, depAmt).
      «Оплачено» ≥ «Сума» − 1 (обе > 0)  → ("full", 0)
      0 < «Оплачено» < «Сума» − 1         → ("deposit", «Оплачено»)
      «Оплачено» > 0, «Сума» неизвестна   → ("full", 0)  (как до 2026-11-28.1)
      иначе                               → ("cod", 0)"""
    p, a = _num(payed), _num(amount)
    if p <= 0:
        return "cod", 0
    if a <= 0 or p >= a - 1:
        return "full", 0
    return "deposit", round(p, 2)


def _paytype(desc, status_title=None, sd_payed=0, sd_amount=0):
    """'deposit' | 'full' | 'cod': примечание (задаток+сумма) → SalesDrive «Оплачено»/«Сума» → накладений."""
    if _DEPOSIT_RX.search(desc or ""):
        return "deposit"
    return _pay_by_sd(sd_payed, sd_amount)[0]

def _deposit_amount(desc):
    m = _DEPOSIT_AMT_RX.search(desc or "")
    return int(m.group(1)) if m else 0


# цвета строки MyDrop, которыми отмечают ПОЛНУЮ ОПЛАТУ (жёлтый=warning, красный=danger)
_FULL_ROW_COLORS = {"warning", "danger", "success", "info"}

def _find_deposit_note(obj, depth=0):
    """Рекурсивно ищет «задаток/завдаток» в любом строковом поле (до глубины 4). Возвращает текст или None."""
    if depth > 4:
        return None
    if isinstance(obj, str):
        return obj if _DEPOSIT_WORD_RX.search(obj) else None
    if isinstance(obj, dict):
        for v in obj.values():
            r = _find_deposit_note(v, depth + 1)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_deposit_note(v, depth + 1)
            if r:
                return r
    return None


def _pay_from_detail(d, list_order=None, sd_payed=0, sd_amount=0):
    """Тип оплаты по карточке MyDrop (+ SalesDrive «Оплачено»/«Сума»). Возвращает (pay, depAmt).
      1) ЗАДАТОК — примечание со словом «задаток/завдаток» И суммой сразу за ним (любое строковое поле карточки);
      2) SalesDrive: «Оплачено» ≥ «Сума» − 1 → полная; 0 < «Оплачено» < «Сума» − 1 → задаток = «Оплачено»
         (цвет строки/предоплата MyDrop НЕ смотрим);
      3) иначе — накладений платіж."""
    d = d or {}
    dep_hit = _find_deposit_note(d)
    if not dep_hit and isinstance(list_order, dict):
        dep_hit = _find_deposit_note(list_order)
    if dep_hit:
        amt = _deposit_amount(dep_hit)
        if amt > 0:
            return "deposit", amt
    return _pay_by_sd(sd_payed, sd_amount)


# --- комментарий менеджера SalesDrive для отказов (sd-note-1201) ---
# ads-ord/<src>/<день>/<id>.note — только Відмова(6) / Повернення(7) / Нелід(16): чтобы аналитика видела причину.
# Персональные данные вырезаются: телефоны/ТТН/карты (7+ цифр через пробелы, скобки, точки, дефисы, слэши) → [номер],
# e-mail → [почта], ФИО клиента/получателя из контактов заказа, отчества и частые имена → [ім'я], адреса → [адреса].
# Фамилии менеджеров КЦ (NOTE_MANAGERS + env NOTE_MANAGERS) не трогаются. Длина ≤ NOTE_MAX.
SD_NOTE_STATUS = {"6", "7", "16"}
NOTE_MAX = 300
NOTE_MANAGERS = ["Котляр", "Головко", "Артеменко", "Войтюк", "Гудан", "Українець", "Кошіль", "Колодій", "Карпенко",
                 "Зигалов", "Токаренко", "Петринець"] + [x.strip() for x in os.environ.get("NOTE_MANAGERS", "").split(",") if x.strip()]
_L = "A-Za-zА-Яа-яЁёІіЇїЄєҐґ'’ʼ"
_W = f"[{_L}]"
_NB = f"(?<![{_L}0-9\\[])"       # начало слова (без \b: апостроф и кириллица; не внутри [номер]/[ім'я])
_NE = f"(?![{_L}0-9])"           # конец слова
_NOTE_MAIL_RE = re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+")
_NOTE_DATE_RE = re.compile(r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])[./](?:0?[1-9]|1[0-2])(?:[./](?:\d{4}|\d{2}))?(?![\d./])")
_NOTE_NUM_RE = re.compile(r"\(?\+?\(?\d(?:[\s().\-/]*\d){6,}\)?")
_NOTE_PATR_RE = re.compile(f"{_NB}[А-ЯІЇЄҐ][а-яіїєґ'’ʼ]{{2,}}(?:ович|евич|йович|івна|ївна|овна|евна|івн|ївн|овн|евн)(?:а|у|ем|ом|і|и|ою|ей|ой)?{_NE}")
_NOTE_ADDR_RES = [
    re.compile(f"(?i){_NB}(?:відділення|відділ\\.|від\\.|відд\\.|отделение|отд\\.|поштомат|почтомат|пункт|точка видачі)\\s*(?:нп|нової пошти|новой почты|укрпошти|meest)?\\s*(?:№|N|#)?\\s*\\d+"),
    re.compile(f"(?i){_NB}(?:вул|ул|просп|пров|бульв|пл|пр)\\.\\s*{_W}[{_L}\\-]*(?:\\s+{_W}[{_L}\\-]*)?(?:,?\\s*(?:буд\\.?|д\\.?)?\\s*\\d+[{_L}]?(?:/\\d+)?)?(?:,?\\s*(?:кв\\.?)\\s*\\d+)?"),
    re.compile(f"(?i){_NB}(?:вулиця|улица|проспект|провулок|переулок|бульвар|площа|площадь)\\s+{_W}[{_L}\\-]*(?:\\s+{_W}[{_L}\\-]*)?(?:,?\\s*\\d+[{_L}]?(?:/\\d+)?)?"),
    re.compile(f"{_NB}(?:м|с|смт|г|сел|пгт)\\.\\s*[А-ЯІЇЄҐ][{_L}\\-]*"),
    re.compile(f"{_NB}[А-ЯІЇЄҐ][{_L}\\-]*\\s+(?:обл\\.?|область|р-н|район){_NE}\\.?"),
    re.compile(f"(?i){_NB}(?:кв|буд)\\.\\s*\\d+[{_L}]?"),
]
# частые имена (с заглавной буквы, любое окончание); «Віра», «Надія», «Люба», «Роман» — тоже: с заглавной в середине фразы это имя
_NOTE_NAMES = ("Олександр Олександра Олексій Олег Ольга Олена Оксана Андрій Андрей Анна Ганна Антон Анастасія Анастасия "
               "Артем Артём Богдан Богдана Вадим Валентин Валентина Валерій Валерий Василь Василий Вікторія Виктория Віктор Виктор "
               "Віталій Виталий Владислав Володимир Владимир Галина Денис Дмитро Дмитрий Дарина Дарья Діана Диана Євген Евгений "
               "Євгенія Евгения Іван Иван Ігор Игорь Ірина Ирина Катерина Екатерина Кирило Кирилл Костянтин Константин Людмила "
               "Максим Марина Марія Мария Микола Николай Михайло Михаил Назар Наталія Наталья Наталя Никита Микита Павло Павел "
               "Петро Петр Роман Руслан Сергій Сергей Світлана Светлана Софія София Станіслав Станислав Тарас Тетяна Татьяна "
               "Юлія Юлия Юрій Юрий Ярослав Ярослава Яна Віра Вера Надія Надежда Любов Любовь Лілія Лилия Алла Алина Аліна "
               "Вікт Влад Саша Сашко Женя Діма Дима Таня Оля Ліза Лиза Єлизавета Елизавета Христина Кристина Вероніка Вероника "
               "Каріна Карина Ілля Илья Данило Даниил Матвій Тимур Тимофій Захар Степан Федір Федор Григорій Григорий").split()


def _note_stem(tok):
    """основа слова: без 1–2 последних букв (окончание), не короче 3 букв; '' — слишком короткое."""
    t = tok.strip("'’ʼ-").lower()
    if len(t) < 3:
        return ""
    cut = 2 if len(t) >= 6 else (1 if len(t) >= 4 else 0)
    return t[:max(3, len(t) - cut)]


_NOTE_MGR_STEMS = {st for st in (_note_stem(m) for m in NOTE_MANAGERS) if st}
_NOTE_NAMES_RE = re.compile(f"{_NB}(?:" + "|".join(sorted({re.escape(_note_stem(n)[0].upper() + _note_stem(n)[1:]) for n in _NOTE_NAMES}, key=len, reverse=True)) + f")[{_L}]*{_NE}")


def _note_contact_stems(o):
    """основы ФИО клиента и получателя из primaryContact и contacts[] (fName/lName/mName/name/surname…).
    Фамилии менеджеров КЦ исключаются только у contacts[] (там бывают менеджеры, ревью Богдана);
    у primaryContact (сам клиент) — маскируем всегда, даже если совпало с менеджером (no-pii-debug-1206, ревью Влада)."""
    stems = set()
    if not isinstance(o, dict):
        return stems
    cs = [(o.get("primaryContact"), True)] + [(c, False) for c in (o.get("contacts") or [])]
    for c, primary in cs:
        if not isinstance(c, dict):
            continue
        for k in ("fName", "lName", "mName", "name", "surname", "lastName", "firstName", "middleName"):
            for tok in re.split(r"[\s,.;\-]+", str(c.get(k) or "")):
                st = _note_stem(tok)
                if st and not st.isdigit() and (primary or st not in _NOTE_MGR_STEMS):
                    stems.add(st)
    return stems


def _clean_note(text, stems=()):
    """Комментарий → короткая строка без ПДн. stems — основы ФИО из контактов заказа (см. _note_contact_stems)."""
    t = str(text or "")
    t = _NOTE_MAIL_RE.sub("[почта]", t)
    dates = []
    t = _NOTE_DATE_RE.sub(lambda m: (dates.append(m.group(0)), f"\x00{len(dates) - 1}\x00")[1], t)
    t = _NOTE_NUM_RE.sub("[номер]", t)
    t = re.sub(r"\x00(\d+)\x00", lambda m: dates[int(m.group(1))], t)
    for rx in _NOTE_ADDR_RES:
        t = rx.sub("[адреса]", t)
    for st in sorted(stems, key=len, reverse=True):
        t = re.sub(f"(?i){_NB}{re.escape(st)}[{_L}]*{_NE}", "[ім'я]", t)
    t = _NOTE_PATR_RE.sub("[ім'я]", t)
    def _name(m):
        return m.group(0) if _note_stem(m.group(0)) in _NOTE_MGR_STEMS else "[ім'я]"
    t = _NOTE_NAMES_RE.sub(_name, t)
    t = re.sub(r"(\[(?:ім'я|адреса|номер)\])(?:[\s,]*\1)+", r"\1", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > NOTE_MAX:
        t = t[:NOTE_MAX - 1].rstrip() + "…"
    return t


def _note_signs(text):
    """no-pii-debug-1206 (решение Шефа, ревью Влада): в отладочные узлы Firebase текст примітки НЕ пишем —
    только признаки: длина, есть завдаток (сумма), есть «сайт», есть телефон (да/нет)."""
    t = str(text or "")
    dep = _DEPOSIT_RX.search(t)
    return {"len": len(t), "deposit": int(dep.group(1)) if dep else 0,
            "hasSait": bool(re.search(r"сайт|site", t, re.I)), "hasPhone": bool(_NOTE_NUM_RE.search(t))}


def _sd_note(o):
    """note для ads-ord: очищенный comment SalesDrive, только для статусов SD_NOTE_STATUS; иначе ''."""
    if not isinstance(o, dict) or str(o.get("statusId")) not in SD_NOTE_STATUS:
        return ""
    return _clean_note(o.get("comment"), _note_contact_stems(o))

def build_ord(orders, mbe=None, mbe_ph=None, pay_idx=None):
    """Пер-заказная детализация (навсегда): srckey -> day -> oid -> запись с товарами.
    Запись: {catKey,catName,approved,sum,upsSum,upsCount,margin,drop,items,ext,pay,depAmt}.
    items: [{sku,name,img,href,price}]. drop = продажна − маржа (по факту MyDrop).
    pay: 'deposit'/'full'/'cod' — тип оплаты. pay_idx {ext:(pay,depAmt)} из детали приоритетнее."""
    mbe = mbe or {}
    mbe_ph = mbe_ph or {}
    pay_idx = pay_idx or {}
    out = {}
    for x in orders:
        e = extract(x)
        if e["source"] not in WANTED_SOURCES:
            continue
        # FB-метка из КАРТОЧКИ MyDrop (utmSource/«Источник заказа»): SalesDrive знает только UTM, поэтому
        # заказ, который MyDrop считает Facebook, переносим в «…-FB», а из базового источника удаляем (None).
        _moved_from = None
        _pd0 = pay_idx.get(str(e["externalId"] or ""))
        if _pd0 and len(_pd0) > 2 and _pd0[2] and e["source"] in ("Сайт-Black-street", "Хор-Blink"):
            _moved_from = e["source"]
            e["source"] = e["source"] + "-FB"
        day = e["date"]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day or ""):
            continue
        oid = str(x.get("id") or "")
        if not oid:
            continue
        store = SHOP_TO_STORE.get(e["shop"])
        cats, items = [], []
        for it in e["mainItems"]:
            p = product_of(it["sku"], store)
            if p["category"] and p["category"] not in cats:
                cats.append(p["category"])
            items.append({"sku": it["sku"] or "", "name": it["name"] or p["name"] or it["sku"] or "",
                          "img": p["img"] or "", "href": it["href"] or "", "price": it["price"]})
        if e["source"].endswith("-FB"):
            # FB: кампания из utmCampaign (SalesDrive), а не категория товара
            _camp = e.get("utmCampaign") or "(без кампанії)"
            catkey, catname = fbkey(_camp), _camp
        elif len(cats) > 1:
            catkey, catname = MIXED_KEY, "Потребує розподілу (кілька категорій)"
        elif cats:
            catkey, catname = fbkey(cats[0]), cats[0]
        else:
            catkey, catname = "_no_cat", "(без категорії)"
        # ВСЕ деньги (продажна, дроп, маржа) берём из MyDrop. Матч: сначала по внешнему номеру,
        # затем запасной — по телефону + полной сумме (для свежих заказов, у которых номер в MyDrop ещё не проставлен).
        m = mbe.get(str(e["externalId"]))
        if not isinstance(m, dict):
            ph = e.get("phone"); full = round(e["mainSum"] + e["upsellSum"])
            cands = mbe_ph.get(ph) if ph else None
            if cands:
                hit = [info for (tt, info) in cands if abs(tt - full) <= 2]
                if not hit and len(cands) == 1:
                    hit = [cands[0][1]]
                if hit:
                    m = hit[0]
        ups = e["upsellSum"]
        if isinstance(m, dict):
            # заказ в скрытом статусе (Недозвон/Новый/Отмена и т.п.) — не показываем: удаляем из базы
            if m.get("hidden"):
                out.setdefault(fbkey(e["source"]), {}).setdefault(day, {})[oid] = None
                continue
            # маржа = realMargin («Прибыль» MyDrop). ОНА УЖЕ ВКЛЮЧАЕТ допродажу —
            # поэтому ups отдельно НЕ прибавляем (иначе двойной счёт, трекер завышал маржу).
            margin = round(m.get("gross", 0.0), 2); drop = m.get("drop", 0.0)
            approved = m.get("approved", 0); sold = m.get("sold", 0); refused = m.get("refused", 0)
            # продажна з MyDrop (total). Допрод лишаємо окремо: продажна(осн.) = total − допрод
            sale = round(max(_num(m.get("total")) - ups, 0.0), 2) or e["mainSum"]
            pay = m.get("pay", "cod"); depAmt = m.get("depAmt", 0)   # задаток по списку MyDrop (слово+сумма)
        else:
            # Заказа НЕТ в MyDrop (не передан / удалён / дубль). MyDrop — источник правды для «заявок»,
            # поэтому заказ старше 1 дня без пары в MyDrop из трекера убираем (None = удалить), чтобы
            # трекер сходился со «Звіти» и с CRM. Свежие (сегодня/вчера) оставляем — MyDrop ещё не успел.
            try:
                _dday = dt.date.fromisoformat(day)
            except Exception:
                _dday = dt.date.today()
            if (dt.date.today() - _dday).days >= 2:
                out.setdefault(fbkey(e["source"]), {}).setdefault(day, {})[oid] = None
                continue
            margin = ups; drop = 0.0; sold = 0; refused = 0   # без MyDrop: хотя бы допрод-маржа
            approved = 1 if str(x.get("statusId")) in APRUV_STATUS else 0
            sale = e["mainSum"]
            pay = "cod"; depAmt = 0
        # ТИП ОПЛАТЫ: 1) задаток (слово+сумма в примечании MyDrop — деталь/список — или в комментарии SalesDrive)
        #             2) SalesDrive «Оплачено»/«Сума»: ≥ Сума−1 → полная; меньше → задаток = «Оплачено»
        #             3) иначе накладений
        pd = pay_idx.get(str(e["externalId"] or ""))
        dsd = 0   # 1 = задаток взят из «Оплачено» SalesDrive (не из примечания)
        if pd and pd[0] == "deposit" and _num(pd[1]) > 0:
            pay, depAmt = "deposit", pd[1]
        elif pay == "deposit" and _num(depAmt) > 0:
            pass
        elif _deposit_amount(e.get("comment")) > 0:
            pay, depAmt = "deposit", _deposit_amount(e.get("comment"))
        else:
            pay, depAmt = _pay_by_sd(e.get("payed"), e.get("amount"))
            dsd = 1 if pay == "deposit" else 0
        # ЗАДАТОК: заказ в MyDrop оформлен на сумму минус задаток → возвращаем его в продажну и маржу
        # апрувнутого заказа (по отказам тоже — задаток остаётся у нас, перекрывает доставку).
        if pay == "deposit" and approved and _num(depAmt) > 0:
            sale = round(sale + _num(depAmt), 2); margin = round(margin + _num(depAmt), 2)
        camp = (e.get("utmCampaign") or "") if e["source"].endswith("-FB") else camp_of(e["source"], [it.get("name") for it in items])
        out.setdefault(fbkey(e["source"]), {}).setdefault(day, {})[oid] = {
            "catKey": catkey, "catName": catname, "camp": camp,
            "approved": approved, "sold": sold, "refused": refused,
            "sum": sale, "upsSum": ups, "upsCount": 1 if e["upsells"] else 0,
            "margin": margin, "drop": drop, "pay": pay, "depAmt": depAmt, "dsd": dsd,
            "depNote": 1 if (pay == "deposit" or (_pd0 and len(_pd0) > 3 and _pd0[3]) or (isinstance(m, dict) and m.get("depNote")) or _deposit_mentioned(e.get("comment"))) else 0,
            "notCounted": 1 if (isinstance(m, dict) and m.get("notCounted")) else 0,
            "items": items, "ext": str(e["externalId"] or ""),
        }
        if SD_SELF_KEY:   # «Сами оформили» (SalesDrive): 1 = оформили мы, 0 = КЦ
            out[fbkey(e["source"])][day][oid]["self"] = _sd_self_val(x.get(SD_SELF_KEY))
        _note = _sd_note(x)   # комментарий менеджера — только Відмова/Повернення/Нелід
        if _note:
            out[fbkey(e["source"])][day][oid]["note"] = _note
        if _moved_from:
            out.setdefault(fbkey(_moved_from), {}).setdefault(day, {}).setdefault(oid, None)
    return out


# --- телефонные заказы с сайта: из MyDrop по примечанию оператора ---
MD_SHOP_FROM_NOTE = [
    (re.compile(r"блек|блэк|black", re.I), "Сайт-Black-street", "blackstreet"),
    (re.compile(r"бонна|bonna", re.I),     "Сайт-Bonna-shop",   "bonna"),
    (re.compile(r"блін?к|блин?к|blink", re.I), "Хор-Blink",     "blink"),
]
ARTICLE_RE = re.compile(r"[A-Za-zА-Яа-яЇїІіЄєҐґ][A-Za-zА-Яа-яЇїІіЄєҐґ0-9.]*-[A-Za-z0-9./]+")
MD_APPROVE_WORDS = ("підтвер", "подтвер", "продаж", "прода", "відправл", "отправл",
                    "виконан", "выполн", "доставл", "видан", "выдан", "оплач")


def _md_approved(m):
    t = str((m.get("orderStatus") or {}).get("title") or "").lower()
    return 1 if any(w in t for w in MD_APPROVE_WORDS) else 0


def phone_debug(md_orders):
    """Диагностика телефонных заказов: выписывает в Firebase все заказы MyDrop, у которых
    в примечании (description) есть слово «сайт»/«site» — с телефоном, датой, текстом и тем,
    распознались ли фраза и магазин. Чтобы видеть, доходит ли заказ до коллектора и почему пропущен."""
    if not FIREBASE_DB_URL:
        return
    # no-pii-debug-1206: только по явному PHONE_DEBUG=1 (ручная диагностика) и без номеров телефонов —
    # раньше писалось каждым полным прогоном, с телефоном клиента, в базу, которую читают без входа.
    if os.environ.get("PHONE_DEBUG", "").strip() not in ("1", "true", "yes"):
        return
    target = re.sub(r"\D", "", os.environ.get("MD_DEBUG_PHONE", ""))[-9:]
    cands = []
    n_site = 0
    target_order = None
    for m in md_orders:
        ph = re.sub(r"\D", "", str(m.get("phone") or ""))[-9:]
        if target and ph == target and target_order is None:
            target_order = m   # полный заказ по искомому телефону — чтобы увидеть, где лежит заметка
        note = str(m.get("description") or "")
        low = note.lower()
        if "сайт" not in low and "site" not in low:
            continue
        n_site += 1
        shop = None
        for rx, src, store in MD_SHOP_FROM_NOTE:
            if rx.search(note):
                shop = src
                break
        cands.append({
            "id": m.get("id"),
            "hasPhone": bool(re.sub(r"\D", "", str(m.get("phone") or ""))),
            "dateTime": m.get("dateTime"),
            "noteSigns": _note_signs(note),
            "matchedNote": bool(re.search(r"с\s*сайт", note, re.I)),
            "shop": shop,
            "createdWith": m.get("createdWith"),
        })
    # деталь заказа (в списке примечания нет — вдруг оно приходит в detail-эндпоинте)
    target_detail = None
    if target_order and target_order.get("id") and MYDROP_KEY:
        try:
            target_detail = mydrop_detail(target_order["id"],
                                          {"X-API-KEY": MYDROP_KEY, "Accept": "application/json"})
        except Exception as e:
            target_detail = {"_err": str(e)}
    dbg = {"at": dt.datetime.now().isoformat(), "mdTotal": len(md_orders),
           "withSait": n_site, "candidates": cands[:60],
           "targetFound": target_order is not None,
           "targetOrderId": (target_order or {}).get("id"),
           "targetDetailKeys": sorted(target_detail.keys()) if isinstance(target_detail, dict) else None}
    try:
        requests.put(f"{FIREBASE_DB_URL}/shop-reports/phone-debug.json",
                     data=json.dumps(dbg, ensure_ascii=False, default=str).encode("utf-8"),
                     headers={"Content-Type": "application/json"}, timeout=60)
        print(f"phone-debug: MyDrop заказов {len(md_orders)}, с 'сайт' в примечании {n_site} -> shop-reports/phone-debug")
    except Exception as e:
        print(f"phone-debug: {e}")


# у ВРУЧНУЮ созданных заказов (createdWith=web/manual) примечание НЕ приходит в списке —
# оно есть только в детали заказа (отдельный запрос). У обычных заказов с сайта примечание в списке.
MD_WEB_MARKERS = {"web", "manual", "hand"}
MD_WEB_DETAIL_CAP = int(os.environ.get("MD_WEB_DETAIL_CAP", "400"))


def _note_of(m, headers, counter):
    """Примечание заказа: из списка (description); для ручных заказов дотягиваем деталь."""
    note = str(m.get("description") or "")
    if note.strip():
        return note
    cw = str(m.get("createdWith") or "").lower()
    if headers and m.get("id") and cw in MD_WEB_MARKERS and counter[0] < MD_WEB_DETAIL_CAP:
        counter[0] += 1
        det = mydrop_detail(m.get("id"), headers) or {}
        d = det.get("data") if isinstance(det.get("data"), dict) else det
        if isinstance(d, dict):
            for k in ("description", "comment", "note", "managerComment", "comments"):
                v = d.get(k)
                if isinstance(v, str) and v.strip():
                    return v
            for v in d.values():   # запасной: любое строковое поле с «сайт»
                if isinstance(v, str) and "сайт" in v.lower():
                    return v
    return note


def build_phone_ord(md_orders):
    """Телефонные заказы с сайта: MyDrop-заказы, где в примечании есть «с сайта <магазин>».
    Примечание берём из списка, а для ручных (web) заказов — из детали заказа.
    Магазин из примечания, категория из артикула/товара, дроп/маржа/сумма из заказа MyDrop.
    Ключ oid = md<id> (не двоит)."""
    out = {}
    headers = {"X-API-KEY": MYDROP_KEY, "Accept": "application/json"} if MYDROP_KEY else None
    detail_counter = [0]
    for m in md_orders:
        note = _note_of(m, headers, detail_counter)
        if not re.search(r"с\s*сайт", note, re.I):
            continue
        shop = None
        for rx, src, store in MD_SHOP_FROM_NOTE:
            if rx.search(note):
                shop = (src, store); break
        if not shop:
            continue
        src, store = shop
        day = str(m.get("dateTime") or m.get("date") or "")[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            continue
        oid = "md" + str(m.get("id") or "")
        if oid == "md":
            continue
        total = _num(m.get("total"))
        prods = m.get("products") or []
        arts = ARTICLE_RE.findall(note)
        if not arts:
            arts = [((p.get("product") or {}).get("sku") or p.get("sku") or "") for p in prods]
        cat, item = None, None
        for a in arts:
            a = (a or "").strip()
            if not a:
                continue
            p = product_of(a, store)
            nm = p["name"] or (prods and (prods[0].get("product") or {}).get("title")) or a
            if not item:
                item = {"sku": a, "name": nm, "img": p["img"] or "", "href": "", "price": total}
            if p["category"]:
                cat = p["category"]
                item = {"sku": a, "name": nm, "img": p["img"] or "", "href": "", "price": total}
                break
        appr, sold, refused = _md_flags(m)
        drop = _num(m.get("dropPrice"))
        gross = round(total - drop, 2) if appr else 0.0   # валова (продажна − дроп) на апрувнутих
        camp = camp_of(src, [item["name"]] if item else [])
        out.setdefault(fbkey(src), {}).setdefault(day, {})[oid] = {
            "catKey": fbkey(cat) if cat else "_no_cat", "catName": cat or "(без категорії)", "camp": camp,
            "approved": appr, "sold": sold, "refused": refused, "sum": total, "upsSum": 0.0, "upsCount": 0,
            "margin": gross, "drop": drop,
            "items": [item] if item else [], "ext": str(m.get("id") or ""), "phone": 1,
        }
    return out


# все ВРУЧНУЮ созданные заказы MyDrop (createdWith=web/manual) считаем «заказами по телефону».
# Магазин/кампанию НЕ угадываем — пользователь назначит вручную во вкладке «Реклама».
PHONE_SRC = "Телефон"
MD_WEB_MARKERS_BUCKET = {"web", "manual", "hand"}


# определение магазина по полю «Источник заказа» в MyDrop (значения Сайт-Блек/Бонна/Блінк).
# Строгий поиск «Сайт-<магазин>» по всем строковым полям — чтобы не спутать с названием товара.
_PHONE_SHOP_STRICT = [
    (re.compile(r"сайт[\s\-_]*(блек|блэк|black)", re.I), "Сайт-Black-street"),
    (re.compile(r"сайт[\s\-_]*(бонна|bonna)", re.I),      "Сайт-Bonna-shop"),
    (re.compile(r"сайт[\s\-_]*(блін|блин|blink)", re.I),  "Хор-Blink"),
]
_PHONE_SHOP_BARE = [
    (re.compile(r"блек|блэк|black", re.I), "Сайт-Black-street"),
    (re.compile(r"бонна|bonna", re.I),     "Сайт-Bonna-shop"),
    (re.compile(r"блін|блин|blink", re.I), "Хор-Blink"),
]


def _shop_from_source_title(title):
    """«Источник заказа» (orderSource.title) MyDrop -> канонический магазин.
    Значения: 'Сайт-Блек'->Black-street, 'Сайт-Bonna-shop'->Bonna-shop, 'Хор-Blink'->Blink."""
    t = str(title or "")
    if re.search(r"блек|блэк|black", t, re.I):
        return "Black-street"
    if re.search(r"бонна|bonna", t, re.I):
        return "Bonna-shop"
    if re.search(r"блін|блин|blink", t, re.I):
        return "Blink"
    return ""


def _md_is_fb(d):
    """FB-метка по КАРТОЧКЕ MyDrop (как в stats.py): utmSource/utm_source ИЛИ «Источник заказа» (orderSource)
    содержит facebook/fb. SalesDrive знает только UTM, поэтому часть FB-заказов видна лишь здесь."""
    if not isinstance(d, dict):
        return False
    parts = []
    for k in ("utmSource", "utm_source"):
        v = d.get(k)
        if v not in (None, ""):
            parts.append(str(v.get("title") if isinstance(v, dict) else v))
    for k in ("orderSource", "trafficSource", "traffic_source"):
        v = d.get(k)
        if v not in (None, ""):
            parts.append(str(v.get("title") if isinstance(v, dict) else v))
    return bool(re.search(r"facebook|\bfb\b", " ".join(parts), re.I))


def _src_from_mydrop_ordersource(title):
    """orderSource.title MyDrop -> КЛЮЧ-источник в ads-ord (Сайт-Black-street / Сайт-Bonna-shop / Хор-Blink / Хор-Blink-FB)."""
    shop = _shop_from_source_title(title)
    if not shop:
        return None
    t = str(title or "").lower()
    is_fb = ("facebook" in t or re.search(r"\bfb\b", t))
    if shop == "Blink":
        return "Хор-Blink-FB" if is_fb else "Хор-Blink"
    if shop == "Black-street" and is_fb:
        return "Сайт-Black-street-FB"
    return "Сайт-" + shop


def _phone_shop(m, detail=None):
    """Магазин телефонного заказа по «Источник заказа».
    Поле orderSource есть ТОЛЬКО в карточке заказа (detail), в списке его нет — поэтому detail обязателен."""
    src = ""
    if isinstance(detail, dict):
        d = detail.get("data") if isinstance(detail.get("data"), dict) else detail
        os_ = d.get("orderSource")
        if isinstance(os_, dict):
            src = os_.get("title") or ""
        elif isinstance(os_, str):
            src = os_
    return _shop_from_source_title(src)


def build_phone_bucket(md_orders):
    """Ручные (web) заказы MyDrop -> ads-ord/Телефон/<день>/md<id>. camp пустой (назначается вручную).
    Магазин определяется по полю «Источник заказа» (Сайт-Блек/Бонна/Блінк), товар/категория — по артикулу."""
    out = {}
    headers = {"X-API-KEY": MYDROP_KEY, "Accept": "application/json"} if MYDROP_KEY else {}
    for m in md_orders:
        cw = str(m.get("createdWith") or "").lower()
        if cw not in MD_WEB_MARKERS_BUCKET:
            continue
        day = str(m.get("dateTime") or m.get("date") or "")[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            continue
        oid = "md" + str(m.get("id") or "")
        if oid == "md":
            continue
        # не апрув / отмена / дубль — не храним. Проверяем ДО загрузки карточки (экономим запросы).
        if _md_hidden(m):
            out.setdefault(PHONE_SRC, {}).setdefault(day, {})[oid] = None   # удалить, если был
            continue
        # карточка заказа: orderSource (магазин), phone, index, фото товаров — всё это ТОЛЬКО в detail
        detail = mydrop_detail(m.get("id"), headers) if headers else {}
        dd = detail.get("data") if isinstance(detail.get("data"), dict) else (detail or {})
        shop = _phone_shop(m, detail)
        time.sleep(0.15)
        # берём только заказы с заполненным «Источник заказа». Нет источника — не добавляем
        # (и чистим, если раньше был добавлен без источника).
        if not shop:
            out.setdefault(PHONE_SRC, {}).setdefault(day, {})[oid] = None
            continue
        total = _num(m.get("total"))
        drop = _num(m.get("dropPrice"))
        appr, sold, refused = _md_flags(m)
        gross = round(total - drop, 2) if appr else 0.0
        _pay_ph = _pay_from_detail(dd, m)
        if _pay_ph[0] == "deposit" and appr and _num(_pay_ph[1]) > 0:   # задаток → в продажну/маржу
            total = round(total + _num(_pay_ph[1]), 2); gross = round(gross + _num(_pay_ph[1]), 2)
        # номер как в CRM (index) и телефон клиента — из карточки, с фолбэком на список
        ext = str(dd.get("index") or m.get("index") or m.get("id") or "")
        phone_num = str(dd.get("phone") or m.get("phone") or "").strip()
        # товары берём из карточки (там есть promPictureUrl/фото); если нет — из списка
        prods = dd.get("products") or m.get("products") or []
        cat, items = None, []
        for p in prods:
            pr = p.get("product") or {}
            sku = str(pr.get("sku") or p.get("sku") or "").strip()
            title = pr.get("title") or ""
            info = product_of(sku) if sku else {"category": None, "name": "", "img": ""}
            if info.get("category") and not cat:
                cat = info["category"]
            # фото: полный URL из MyDrop (promPictureUrl) -> из Prom-фида (product_of) -> пусто
            pic = pr.get("promPictureUrl") or ""
            if not (isinstance(pic, str) and pic.startswith("http")):
                pic = info.get("img") or ""
            items.append({"sku": sku, "name": title or info.get("name") or sku,
                          "img": pic, "href": "", "price": _num(p.get("price"))})
        out.setdefault(PHONE_SRC, {}).setdefault(day, {})[oid] = {
            "catKey": fbkey(cat) if cat else "_no_cat", "catName": cat or "(без категорії)",
            "camp": "", "shop": shop, "approved": appr, "sold": sold, "refused": refused,
            "sum": total, "upsSum": 0.0, "upsCount": 0, "margin": gross, "drop": drop,
            "pay": _pay_from_detail(dd, m)[0], "depAmt": _pay_from_detail(dd, m)[1],
            "depNote": 1 if (_find_deposit_note(dd) or _find_deposit_note(m)) else 0,
            "notCounted": 1 if "не учит" in str((m.get("orderStatus") or {}).get("title") or "").lower() else 0,
            "items": items, "ext": ext, "phoneNum": phone_num, "phone": 1,
        }
    return out


def sync_pay_to_cache(ordtree):
    """Итоговый тип оплаты (с учётом SalesDrive «Оплачено» → full) и флаг упоминания задатка пишем
    обратно в ads-pay-cache2/<MyDrop id> — его читает портал «Звіти» (блок «Оплата, викуп» по магазинах)."""
    if not FIREBASE_DB_URL:
        return
    cache = requests.get(f"{FIREBASE_DB_URL}/shop-reports/ads-pay-cache2.json", timeout=60).json() or {}
    by_ext = {}
    for mid, c in cache.items():
        if isinstance(c, dict) and c.get("ext"):
            by_ext[str(c["ext"])] = (mid, c)
    upd = {}
    for src, days in ordtree.items():
        for day, ords in days.items():
            for oid, o in ords.items():
                if not isinstance(o, dict) or not o.get("ext"):
                    continue
                hit = by_ext.get(str(o["ext"]))
                if not hit:
                    continue
                mid, c = hit
                pay, dep, dn = o.get("pay", "cod"), o.get("depAmt", 0), 1 if o.get("depNote") else 0
                dsd = 1 if (pay == "deposit" and o.get("dsd")) else 0   # задаток из «Оплачено» SalesDrive
                if (c.get("pay") != pay or c.get("dep") != dep or (c.get("dn") or 0) != dn
                        or (c.get("dsd") or 0) != dsd):
                    upd[mid] = {"pay": pay, "dep": dep, "dn": dn, "dsd": dsd}
    if upd:
        payload = {f"{mid}/{k}": v for mid, d in upd.items() for k, v in d.items()}
        requests.patch(f"{FIREBASE_DB_URL}/shop-reports/ads-pay-cache2.json",
                       data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       headers={"Content-Type": "application/json"}, timeout=60)
    print(f"pay-cache sync: обновлено {len(upd)} записей")


# ─── «Сами оформили» (SalesDrive, галочка): есть = заказ оформили МЫ, пусто = колл-центр ───
# Ключ поля: env SD_SELF_FIELD, иначе по подписи в meta.fields («…оформил…»), иначе по имени ключа (samiOformili…).
# Пишем: ads-ord/<src>/<day>/<oid>.self и ads-pay-cache2/<MyDrop id>.self (0/1) — портал «Звіти» считает «ми / КЦ» от апрува.
# Диагностика: shop-reports/sd-self-probe (какое поле нашлось, какие значения).
SD_SELF_KEY = None
_SELF_RE = re.compile(r"^sam[iy]?_?oform", re.I)


def _sd_self_val(v):
    if v is None or v is False:
        return 0
    if isinstance(v, (list, dict)):
        return 1 if v else 0
    s = str(v).strip().lower()
    return 0 if s in ("", "0", "false", "null", "none", "ні", "нет", "no") else 1


def detect_self_key(orders):
    """Находит ключ поля «Сами оформили» в заказах SalesDrive. Возвращает (key, label, type, how)."""
    env = os.environ.get("SD_SELF_FIELD", "").strip()
    if env:
        f = SD_META_FIELDS.get(env) or {}
        return env, f.get("label"), f.get("type"), "env"
    for k, f in (SD_META_FIELDS or {}).items():
        lab = str((f or {}).get("label") or "").lower()
        if "оформил" in lab and ("сам" in lab):
            return k, f.get("label"), f.get("type"), "meta-label"
    keys = set()
    for o in orders[:3000]:
        if isinstance(o, dict):
            keys.update(o.keys())
    for k in sorted(keys):
        if _SELF_RE.match(str(k)):
            f = SD_META_FIELDS.get(k) or {}
            return k, f.get("label"), f.get("type"), "key-name"
    return None, None, None, "not-found"


def sync_self_to_cache(orders, key, info):
    """Признак «Сами оформили» -> ads-pay-cache2/<MyDrop id>.self (матч по externalId, как тип оплаты)
    + диагностика в shop-reports/sd-self-probe."""
    if not FIREBASE_DB_URL:
        return
    hist = Counter()
    self_by_ext = {}
    for o in orders:
        if not isinstance(o, dict):
            continue
        raw = o.get(key) if key else None
        hist[json.dumps(raw, ensure_ascii=False)[:40]] += 1
        ext = str(o.get("externalId") or "").strip()
        if key and ext and ext != "-":
            self_by_ext[ext] = _sd_self_val(raw)
    upd = {}
    if key:
        cache = requests.get(f"{FIREBASE_DB_URL}/shop-reports/ads-pay-cache2.json", timeout=60).json() or {}
        for mid, c in cache.items():
            if not isinstance(c, dict):
                continue
            ext = str(c.get("ext") or "")
            if ext in self_by_ext and c.get("self") != self_by_ext[ext]:
                upd[f"{mid}/self"] = self_by_ext[ext]
        if upd:
            requests.patch(f"{FIREBASE_DB_URL}/shop-reports/ads-pay-cache2.json",
                           data=json.dumps(upd, ensure_ascii=False).encode("utf-8"),
                           headers={"Content-Type": "application/json"}, timeout=60)
    probe_doc = {"at": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z", "ver": COLLECTOR_VERSION,
                 "key": key, "label": info[0], "type": info[1], "how": info[2],
                 "orders": len(orders), "self1": sum(1 for v in self_by_ext.values() if v),
                 "withExt": len(self_by_ext), "cacheUpdated": len(upd),
                 "values": dict(hist.most_common(12))}
    if not key:   # поле не нашли — выпишем подписи всех полей meta, чтобы найти глазами
        probe_doc["metaLabels"] = {k: str((f or {}).get("label") or "") for k, f in (SD_META_FIELDS or {}).items()}
    probe_doc = {re.sub(r"[.#$\[\]/]", "_", k) if isinstance(k, str) else k: v for k, v in probe_doc.items()}
    probe_doc["values"] = {re.sub(r"[.#$\[\]/]", "_", k): v for k, v in probe_doc["values"].items()}
    requests.put(f"{FIREBASE_DB_URL}/shop-reports/sd-self-probe.json",
                 data=json.dumps(probe_doc, ensure_ascii=False).encode("utf-8"),
                 headers={"Content-Type": "application/json"}, timeout=40)
    print(f"self-flag: поле {key!r} ({info[2]}), заказов SD {len(orders)}, с номером {len(self_by_ext)}, "
          f"«сами» {probe_doc['self1']}, ads-pay-cache2 обновлено {len(upd)}")


def push_ord_firebase(ordtree):
    """PATCH пер-заказной детализации ПО ДНЯМ в ads-ord/<src>/<day> — мерж (не стираем свежие из вебхука),
    история навсегда (старые дни не трогаем)."""
    if not FIREBASE_DB_URL:
        return
    n = 0
    for src, days in ordtree.items():
        for day, ords in days.items():
            url = f"{FIREBASE_DB_URL}/shop-reports/ads-ord/{quote(src, safe='')}/{day}.json"
            requests.patch(url, data=json.dumps(ords, ensure_ascii=False).encode("utf-8"),
                           headers={"Content-Type": "application/json"}, timeout=60)
            n += len(ords)
    print(f"Firebase ads-ord: заказов записано {n}")


def reaggregate_ads_from_ord(ordtree):
    """Пересобрать ads/<src>/<day> ИЗ ads-ord (там и SalesDrive, и телефонные из MyDrop) —
    единый источник правды, чтобы телефонные заказы не затирались."""
    if not FIREBASE_DB_URL:
        return
    n = 0
    for src, days in ordtree.items():
        for day in days:
            try:
                ords = requests.get(
                    f"{FIREBASE_DB_URL}/shop-reports/ads-ord/{quote(src, safe='')}/{day}.json",
                    timeout=40).json() or {}
            except Exception:
                ords = {}
            cells = {}
            for oid, c in ords.items():
                if not c:
                    continue
                ck = c.get("catKey", "_no_cat")
                cell = cells.setdefault(ck, {"cat": c.get("catName") or ck, "leads": 0,
                                             "approved": 0, "sold": 0, "refused": 0, "sum": 0.0,
                                             "upsCount": 0, "upsSum": 0.0, "margin": 0.0, "camps": {}})
                cell["leads"] += 1
                cell["approved"] += c.get("approved", 0) or 0
                cell["sold"] += c.get("sold", 0) or 0
                cell["refused"] += c.get("refused", 0) or 0
                cell["sum"] += c.get("sum", 0) or 0
                cell["upsCount"] += c.get("upsCount", 0) or 0
                cell["upsSum"] += c.get("upsSum", 0) or 0
                cell["margin"] += c.get("margin", 0) or 0
                # разбивка по кампании (по артикулу заказа) — чтобы одна категория в 2 кампаниях = 2 строки
                camp = c.get("camp") or ""
                mk = fbkey(camp) if camp else "_nocamp"
                sub = cell["camps"].setdefault(mk, {"camp": camp, "leads": 0, "approved": 0,
                                                    "sold": 0, "refused": 0, "sum": 0.0,
                                                    "upsCount": 0, "upsSum": 0.0, "margin": 0.0})
                sub["leads"] += 1
                sub["approved"] += c.get("approved", 0) or 0
                sub["sold"] += c.get("sold", 0) or 0
                sub["refused"] += c.get("refused", 0) or 0
                sub["sum"] += c.get("sum", 0) or 0
                sub["upsCount"] += c.get("upsCount", 0) or 0
                sub["upsSum"] += c.get("upsSum", 0) or 0
                sub["margin"] += c.get("margin", 0) or 0
            requests.put(f"{FIREBASE_DB_URL}/shop-reports/ads/{quote(src, safe='')}/{day}.json",
                         data=json.dumps(cells, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json"}, timeout=60)
            n += 1
    print(f"Firebase ads: пересобрано дней {n} из ads-ord")


def push_articles_firebase(articles):
    """PUT списка артикулов по категориям в shop-reports/ads-articles (для раскрытия категории).
    ВАЖНО: артикулы содержат / . ( ) — их НЕЛЬЗЯ использовать как ключи Firebase.
    Поэтому пишем СПИСКОМ пар [артикул, кол-во] (по убыванию кол-ва)."""
    if not FIREBASE_DB_URL:
        return
    out = {}
    for src, cats in (articles or {}).items():
        o = {}
        for ck, d in cats.items():
            o[ck] = [[sku, n] for sku, n in sorted(d.items(), key=lambda kv: -kv[1])]
        out[src] = o
    url = f"{FIREBASE_DB_URL}/shop-reports/ads-articles.json"
    r = requests.put(url, data=json.dumps(out, ensure_ascii=False).encode("utf-8"),
                     headers={"Content-Type": "application/json"}, timeout=60)
    print(f"Firebase ads-articles: HTTP {r.status_code}, источников={len(out)}")


MYDROP_KEY = os.environ.get("MYDROP_API_KEY", "").strip()
MYDROP_URL = os.environ.get("MYDROP_BASE_URL",
                            "https://backend.mydrop.com.ua/dropshipper/api/orders").strip()
MARGIN_KEYS = ("realMargin", "margin", "real_margin")
# потолок страниц MyDrop (20 заказов/стр). Было 80 -> обрыв на 1600 заказов, из-за чего
# терялись и телефонные заказы, и часть маржи. Поднято и вынесено в env (MD_MAX_PAGES).
MD_MAX_PAGES = int(os.environ.get("MD_MAX_PAGES", "500"))


# ──────────────── РЕЖИМ ПРОГОНА: частый (7 дн.) / ночной полный (35 дн.) ────────────────
# Решение владельца 19.11: частые прогоны по расписанию смотрят максимум 7 последних дней;
# раз в сутки ночью (Киев, MD_FULL_HOURS, по умолчанию 1–3 ч) — один полный прогон за 35 дней.
# Старые дни в Firebase не трогаются частым прогоном — «Звіти»/трекер берут их из уже записанных данных.
# Отметка «полный сегодня был» — файл в рабочей папке задачи (data/ads, data/phone — том docker),
# ставится только после успешного полного прогона (оборванный — повторится в ту же ночь).
# Принудительно: MD_FULL=1 (полный) / MD_FULL=0 (частый).
FAST_DAYS = int(os.environ.get("MD_FAST_DAYS", "7"))
FULL_DAYS = int(os.environ.get("MD_FULL_DAYS", "35"))


def _kyiv_now():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("Europe/Kyiv"))
    except Exception:
        return dt.datetime.utcnow() + dt.timedelta(hours=2)


def _full_marker(job):
    return os.path.join(os.getcwd(), f".full-run-{job}.json")


def run_mode(job):
    """'full' или 'fast' для задачи job ('ads'/'phone')."""
    f = os.environ.get("MD_FULL", "").strip().lower()
    if f in ("1", "true", "yes"):
        return "full"
    if f in ("0", "false", "no"):
        return "fast"
    now = _kyiv_now()
    try:
        h1, h2 = [int(x) for x in os.environ.get("MD_FULL_HOURS", "1-3").split("-")]
    except Exception:
        h1, h2 = 1, 3
    if not (h1 <= now.hour < h2):
        return "fast"
    try:
        with open(_full_marker(job), encoding="utf-8") as fh:
            last = (json.load(fh) or {}).get("day")
    except Exception:
        last = None
    return "fast" if last == now.date().isoformat() else "full"


def mark_full_done(job):
    try:
        with open(_full_marker(job), "w", encoding="utf-8") as fh:
            json.dump({"day": _kyiv_now().date().isoformat(), "at": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
                       "ver": COLLECTOR_VERSION}, fh)
    except Exception as e:
        print(f"run-mode: отметка полного прогона не записана: {e}")


def _md_day(m):
    """Дата заказа MyDrop YYYY-MM-DD из списка ('' если нет)."""
    d = str((m.get("dateTime") or m.get("date") or "") if isinstance(m, dict) else "")[:10]
    return d if re.match(r"^\d{4}-\d{2}-\d{2}$", d) else ""


def mydrop_fetch(days, max_pages=None, date_start=None, date_end=None):
    """Заказы MyDrop за период. По умолчанию — последние `days` дней; можно задать явный date_start/date_end.

    ВАЖНО (проверено 19.11.2026 на живом API): /dropshipper/api/orders ИГНОРИРУЕТ date_type/date_start/
    date_end — totalCount одинаковый (118 636) с фильтром и без, стр.1 одна и та же. Список идёт от новых
    к старым (стр.1 = сегодня, стр.40 = 6 дней назад, стр.500 = ~80 дней назад). Раньше из-за этого каждый
    вызов листал до потолка MD_MAX_PAGES (500 стр. ≈ 10 000 заказов ≈ 80 дней), а pay-detail делал это
    ещё 3 раза — ~2000 запросов и ~45 мин на прогон «Реклама», ~1540 запросов и ~35 мин на «Телефон».
    Теперь: фильтр по дате делаем сами и прекращаем листать, как только вся страница старше date_from.
    Параметры даты в запрос по-прежнему передаём (если MyDrop когда-нибудь начнёт их понимать — не помешают)."""
    if max_pages is None:
        max_pages = MD_MAX_PAGES
    if not MYDROP_KEY:
        print("Нет MYDROP_API_KEY — MyDrop пропускаю.")
        return []
    headers = {"X-API-KEY": MYDROP_KEY, "Accept": "application/json"}
    date_from = date_start or (dt.date.today() - dt.timedelta(days=days)).isoformat()
    date_to = date_end or dt.date.today().isoformat()
    out, page, skipped_new = [], 1, 0
    stop_reason = "потолок страниц"
    while page <= max_pages:
        params = {"date_type": "period", "date_start": date_from,
                  "date_end": date_to, "page": page}
        r = None
        for attempt in range(1, 6):
            wait = min(2 ** attempt, 30)
            try:
                r = requests.get(MYDROP_URL, headers=headers, params=params, timeout=40)
            except requests.exceptions.RequestException as e:
                print(f"MyDrop сеть (стр.{page}, попытка {attempt}/5): {e} — жду {wait}с")
                r = None
                time.sleep(wait)
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 5:
                # раньше 502 Cloudflare сразу обрывал список (18.11 22:27: «Телефон» взял 160 заказов из ~800)
                print(f"MyDrop HTTP {r.status_code} (стр.{page}, попытка {attempt}/5) — жду {wait}с")
                time.sleep(wait)
                continue
            break
        if r is None:
            print(f"MyDrop: страница {page} не получена после 5 попыток — стоп (список неполный).")
            stop_reason = "сбой сети"
            break
        if r.status_code != 200:
            print(f"MyDrop HTTP {r.status_code}: {r.text[:200]} — стоп (список неполный).")
            stop_reason = f"HTTP {r.status_code}"
            break
        j = r.json()
        if isinstance(j, list):
            batch, meta = j, {}
        else:
            batch = j.get("results") or j.get("data") or j.get("orders") or []
            meta = j.get("meta") or {}
        days_on_page = [_md_day(m) for m in batch]
        for m, d in zip(batch, days_on_page):
            if d and d < date_from:
                continue
            if date_end and d and d > date_to:   # верхнюю границу режем только если её задали явно
                skipped_new += 1                   # (сервер в UTC, MyDrop — киевское время: не терять заказы после 00:00 Киев)
                continue
            out.append(m)
        tp = int(meta.get("totalPages") or meta.get("total_pages") or 0) or None
        if not batch:
            stop_reason = "пустая страница"
            break
        if tp and page >= tp:
            stop_reason = "последняя страница"
            break
        if not tp and len(batch) < 20:
            stop_reason = "последняя страница"
            break
        known = [d for d in days_on_page if d]
        if known and max(known) < date_from:
            stop_reason = f"дошли до {max(known)} < {date_from}"
            break
        page += 1
        time.sleep(0.2)
    print(f"MyDrop список {date_from}..{date_to}: страниц {page}, заказов {len(out)} ({stop_reason})")
    return out


def _extnum(detail):
    """Внешний номер заказа из карточки MyDrop (первое непустое из четырёх полей)."""
    d = detail.get("data") if isinstance(detail.get("data"), dict) else detail
    for k in ("externalOrderId", "promOrderId", "horoshopOrderId", "externalId"):
        v = d.get(k)
        if v not in (None, "", 0, "0"):
            return str(v)
    return ""


def mydrop_detail(oid, headers):
    url = f"{MYDROP_URL.rstrip('/')}/{oid}"
    try:
        r = requests.get(url, headers=headers, timeout=30)
        if r.status_code == 200:
            return r.json() or {}
    except Exception:
        pass
    return {}


# Статусы MyDrop, которых НЕ должно быть в приложении вообще:
# «до обработки» (ещё не лид) + отменённые/удалённые. Отказ (refused) оставляем — он нужен для выкупа.
MD_HIDDEN_STATUS = ("новый", "новые", "новий", "недозвон", "недзвон", "вайбер", "viber",
                    "дубл", "отмена", "отмен", "відміна", "скасов", "удален", "удалён",
                    "видален", "видалено", "删")


def _md_hidden(m):
    """True, если заказ в статусе, который не должен попадать в приложение (необработанный/отменённый)."""
    title = str((m.get("orderStatus") or {}).get("title") or "").strip().lower()
    return any(w in title for w in MD_HIDDEN_STATUS)


def _md_margin_info(m):
    """Маржа/дроп одного MyDrop-заказа: приоритет realMargin, иначе продажна−дроп."""
    total = _num(m.get("total"))
    appr, sold, refused = _md_flags(m)
    rm = None
    for k in MARGIN_KEYS:
        v = m.get(k)
        if v not in (None, ""):
            rm = _num(v); break
    if appr:
        if rm is not None and rm != 0:
            gross = round(rm, 2); drop = round(total - rm, 2) if total else _num(m.get("dropPrice"))
        else:
            drop = _num(m.get("dropPrice")); gross = round(total - drop, 2)
    else:
        gross = 0.0; drop = _num(m.get("dropPrice"))
    st_title = str((m.get("orderStatus") or {}).get("title") or "")
    desc = str(m.get("description") or "")
    prepay = _num(m.get("prepayAmount")) + _num(m.get("fullPrepayAmount"))
    # тип оплаты (из СПИСКА): задаток — ТОЛЬКО слово «задаток/завдаток» + сумма в примечании.
    # Полную оплату здесь НЕ определяем (она из SalesDrive «Оплачено» в build_ord). Предоплату/статус не смотрим.
    dep_amt = _deposit_amount(desc)
    dep_note = _deposit_mentioned(desc, m.get("privateDescription"))
    if dep_amt > 0:
        pay, depAmt = "deposit", dep_amt
    else:
        pay, depAmt = "cod", 0
    return {"total": total, "drop": drop, "gross": gross,
            "approved": appr, "sold": sold, "refused": refused, "hidden": _md_hidden(m),
            "pay": pay, "depAmt": depAmt, "depNote": dep_note,
            "notCounted": 1 if "не учит" in st_title.strip().lower() else 0,   # статус «Не учитываем»
            "prepay": prepay, "delivPay": _num(m.get("deliveryPayment"))}


def build_margin_phone_index(md_orders):
    """Запасной индекс маржи по ТЕЛЕФОНУ (+сумме) — для заказов, у которых внешний номер
    в MyDrop ещё не проставлен (свежие). Поля phone/total есть в списке сразу, карточка не нужна."""
    idx = {}
    for m in md_orders:
        ph = re.sub(r"\D", "", str(m.get("phone") or ""))[-9:]
        if not ph:
            continue
        idx.setdefault(ph, []).append((round(_num(m.get("total"))), _md_margin_info(m)))
    return idx


def build_margin_index(md_orders, with_pay=False):
    """Строит {внешний_номер: инфо-маржи+тип оплаты}. Кэш id->внешний_номер в Firebase.
    Тип оплаты считается из СПИСКА (поле «Предоплата» prepayAmount + примечание/статус) в _md_margin_info —
    быстро, не тянем детали на каждый заказ. with_pay оставлен для совместимости."""
    from concurrent.futures import ThreadPoolExecutor
    headers = {"X-API-KEY": MYDROP_KEY, "Accept": "application/json"}
    cache = {}
    if FIREBASE_DB_URL:
        try:
            r = requests.get(f"{FIREBASE_DB_URL}/shop-reports/ads-md-index.json", timeout=40)
            if r.status_code == 200:
                cache = r.json() or {}
        except Exception:
            pass
    ids = [str(m.get("id")) for m in md_orders if m.get("id")]
    # дата заказа — чтобы НЕ перечитывать каждый прогон карточки старых заказов без номера
    # (телефонные/Prom без externalId): старше NOEXT_FRESH_DAYS помечаем в кэше "-" = номера нет.
    noext_fresh = int(os.environ.get("NOEXT_FRESH_DAYS", "3"))
    cutoff = (dt.date.today() - dt.timedelta(days=noext_fresh)).isoformat()
    day_of = {str(m.get("id")): str(m.get("dateTime") or m.get("date") or "")[:10] for m in md_orders if m.get("id")}
    missing = [i for i in ids if i not in cache]
    cap = int(os.environ.get("MD_DETAIL_CAP", "700"))
    missing = missing[:cap]
    print(f"MyDrop-индекс: заказов {len(ids)}, в кэше {len(ids) - len(missing)}, дотягиваю карточек {len(missing)}")
    if missing:
        def work(i):
            return i, _extnum(mydrop_detail(i, headers))
        new = {}; neg = 0
        with ThreadPoolExecutor(max_workers=16) as ex:
            for i, ext in ex.map(work, missing):
                if ext:
                    cache[i] = ext; new[i] = ext
                elif day_of.get(i) and day_of[i] < cutoff:
                    cache[i] = "-"; new[i] = "-"; neg += 1     # старый заказ без номера — больше не запрашиваем
        print(f"  новых номеров закэшировано: {len(new) - neg}, старых без номера помечено: {neg}")
        if FIREBASE_DB_URL and new:
            try:
                requests.patch(f"{FIREBASE_DB_URL}/shop-reports/ads-md-index.json",
                               data=json.dumps(new, ensure_ascii=False).encode("utf-8"),
                               headers={"Content-Type": "application/json"}, timeout=60)
            except Exception as e:
                print(f"кэш индекса не сохранён: {e}")
    mbe = {}
    for m in md_orders:
        ext = cache.get(str(m.get("id")))
        if ext and ext != "-":
            mbe[ext] = _md_margin_info(m)   # внутри уже есть pay/depAmt из списка
    return mbe


# --- статусы MyDrop для трекера рекламы ---
# «Апрув» = заказ прошёл колл-центр и ушёл в исполнение (всё, кроме Новый/Недозвон/Вайбер/Дубль/…).
MD_NOT_APPROVED = ("новый", "новые", "новий", "недозвон", "вайбер", "дубл",
                   "не апрув", "не учит", "обмен", "обмін", "хорошоп")


def _md_flags(m):
    """(approved, sold, refused) по статусу MyDrop.
    sold = финальный успешный (выкуплен); refused = финальный неуспешный (возврат/отказ)."""
    st = m.get("orderStatus") or {}
    title = str(st.get("title") or "").strip().lower()
    final = st.get("final") is True
    typ = str(st.get("type") or "").strip().lower()
    approved = 0 if any(w in title for w in MD_NOT_APPROVED) else 1
    sold = 1 if (final and typ == "success") else 0
    refused = 1 if (final and typ in ("failed", "danger", "fail")) else 0
    return approved, sold, refused


def _flat_str_values(o, prefix="", depth=0, acc=None):
    """Плоский разбор: путь-к-полю -> множество строковых значений (до глубины 2)."""
    if acc is None:
        acc = {}
    if depth > 2 or not isinstance(o, dict):
        return acc
    for k, v in o.items():
        p = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, (str, int)):
            acc.setdefault(p, set()).add(str(v))
        elif isinstance(v, dict):
            _flat_str_values(v, p, depth + 1, acc)
    return acc


def mydrop_probe(days):
    # externalId сайтовых заказов SalesDrive
    sd = fetch_all((dt.date.today() - dt.timedelta(days=days)).isoformat())
    site_ext = {str(extract(x)["externalId"]) for x in sd
                if extract(x)["source"] in WANTED_SOURCES and extract(x)["externalId"]}
    print(f"SalesDrive: сайтовых заказов с externalId = {len(site_ext)}")

    md = mydrop_fetch(days)
    print(f"MyDrop: заказов = {len(md)}")
    if not md:
        return
    o = md[0]
    print("\n=== ПРИМЕР MyDrop-ЗАКАЗА (ключи) ===")
    print(", ".join(sorted(str(k) for k in o.keys())))
    print("\n=== JSON (обрезан) ===")
    print(json.dumps(o, ensure_ascii=False)[:2500])

    # авто-детект поля связи: какое поле MyDrop пересекается с externalId SalesDrive
    field_vals = {}
    for m in md:
        for p, vals in _flat_str_values(m).items():
            field_vals.setdefault(p, set()).update(vals)
    hits = [(len(v & site_ext), p) for p, v in field_vals.items() if (v & site_ext)]
    hits.sort(reverse=True)
    print("\n=== ПОЛЯ MyDrop, СОВПАДАЮЩИЕ с externalId SalesDrive ===")
    if hits:
        for ov, p in hits[:8]:
            print(f"  {p}: совпадений {ov}/{len(site_ext)}")
    else:
        print("  совпадений не найдено — externalId в MyDrop, видимо, лежит иначе (см. JSON выше)")

    for mk in MARGIN_KEYS:
        if mk in o:
            print(f"\nМаржа: поле '{mk}' = {o.get(mk)}")
            break

    # --- проверка джойна по телефону и телефон+артикул ---
    def norm_phone(p):
        d = re.sub(r"\D", "", str(p or ""))
        return d[-9:] if len(d) >= 9 else d

    def sd_phone(x):
        srcs = [(x.get("primaryContact") or {}).get("phone")]
        srcs += [c.get("phone") for c in (x.get("contacts") or [])]
        for s in srcs:
            v = s[0] if isinstance(s, list) and s else s
            n = norm_phone(v)
            if n:
                return n
        return ""

    def md_skus(m):
        out = set()
        for p in (m.get("products") or []):
            sku = (p.get("product") or {}).get("sku") or p.get("sku") or ""
            n = norm_sku(sku)
            if n:
                out.add(n)
        return out

    md_by_phone = {}
    for m in md:
        ph = norm_phone(m.get("phone"))
        if ph:
            md_by_phone.setdefault(ph, []).append(m)

    tot = m_ph = m_phsku = 0
    for x in sd:
        e = extract(x)
        if e["source"] not in WANTED_SOURCES:
            continue
        tot += 1
        cands = md_by_phone.get(sd_phone(x), [])
        if cands:
            m_ph += 1
            sdsk = {norm_sku(s) for s in e["skus"] if s}
            if any(sdsk & md_skus(m) for m in cands):
                m_phsku += 1
    print(f"\nДЖОЙН: телефон {m_ph}/{tot}; телефон+артикул {m_phsku}/{tot}")

    # --- выгрузка образца в Firebase: поле «Источник трафика», товары, внешний номер ---
    if FIREBASE_DB_URL:
        srcfields = {}
        for m in md:
            for p, vals in _flat_str_values(m).items():
                if re.search(r"источник|джерел|трафик|traffic|source|utm|канал", p, re.I):
                    srcfields.setdefault(p, set()).update(vals)
        srcfields = {k: sorted(v)[:30] for k, v in srcfields.items()}
        # статистика маржи: продажна−дроп (валовая) против realMargin, наличие dropPrice
        n_drop = s_total = s_drop = s_real = 0
        for m in md:
            t = _num(m.get("total")); dp = _num(m.get("dropPrice")); rm = _num(m.get("realMargin"))
            if dp > 0:
                n_drop += 1
            s_total += t; s_drop += dp; s_real += rm
        margin_stats = {"orders": len(md), "withDropPrice": n_drop,
                        "sumTotal": round(s_total), "sumDrop": round(s_drop),
                        "grossMargin_total_minus_drop": round(s_total - s_drop),
                        "sumRealMargin": round(s_real)}
        dbg = {"at": dt.datetime.now().isoformat(), "count": len(md),
               "allKeys": sorted(str(k) for k in md[0].keys()),
               "trafficFields": srcfields, "marginStats": margin_stats,
               "sampleKeys": [sorted(str(k) for k in x.keys()) for x in md[:3] if isinstance(x, dict)]}  # no-pii-debug-1206: только ключи
        try:
            requests.put(f"{FIREBASE_DB_URL}/shop-reports/mydrop-debug.json",
                         data=json.dumps(dbg, ensure_ascii=False, default=str).encode("utf-8"),
                         headers={"Content-Type": "application/json"}, timeout=60)
            print("MyDrop debug -> shop-reports/mydrop-debug")
        except Exception as e:
            print(f"mydrop-debug: {e}")


def _prom_groups(token):
    """Категорії з Prom (groups/list) за токеном магазину."""
    if not token:
        return []
    cats, url, headers, last = {}, "https://my.prom.ua/api/v1/groups/list", {"Authorization": "Bearer " + token}, None
    for _ in range(60):
        params = {"limit": 100}
        if last:
            params["last_id"] = last
        r = requests.get(url, headers=headers, params=params, timeout=40)
        if r.status_code != 200:
            print(f"Prom groups HTTP {r.status_code}: {r.text[:150]}")
            break
        groups = (r.json() or {}).get("groups") or (r.json() or {}).get("data") or []
        if not groups:
            break
        for g in groups:
            nm = ((g.get("name_multilang") or {}).get("uk")) or g.get("name")
            if nm and str(nm).strip():
                cats[str(nm).strip()] = 1
        nl = max((g.get("id") or 0) for g in groups)
        if nl == last or len(groups) < 100:
            break
        last = nl
        time.sleep(0.2)
    return sorted(cats.keys())


def _horoshop_categories(cap=12000):
    """Категорії Blink з Horoshop (беремо з поля parent товарів)."""
    domain = os.environ.get("HOROSHOP_DOMAIN", "").strip().replace("https://", "").replace("http://", "").strip("/")
    login = os.environ.get("HOROSHOP_LOGIN", "").strip()
    pw = os.environ.get("HOROSHOP_PASSWORD", "").strip()
    if not (domain and login and pw):
        print(f"Horoshop: пусті секрети (domain={bool(domain)}, login={bool(login)}, pass={bool(pw)})")
        return []
    try:
        r = requests.post(f"https://{domain}/api/auth/", json={"login": login, "password": pw}, timeout=30)
        j = r.json()
        tok = (j.get("response") or {}).get("token") if isinstance(j.get("response"), dict) else None
        tok = tok or j.get("token") or ((j.get("data") or {}).get("token") if isinstance(j.get("data"), dict) else None)
    except Exception as e:
        print(f"Horoshop auth error: {e}"); return []
    if not tok:
        print(f"Horoshop {domain}: токен НЕ отримано. HTTP {r.status_code}, відповідь: {str(j)[:250]}")
        return []
    print(f"Horoshop {domain}: авторизація ок")
    cats, offset, first = set(), 0, True
    while offset < cap:
        try:
            r = requests.post(f"https://{domain}/api/catalog/export/",
                              json={"token": tok, "limit": 500, "offset": offset}, timeout=60)
        except Exception as e:
            print(f"Horoshop export error: {e}"); break
        if r.status_code != 200:
            print(f"Horoshop export HTTP {r.status_code}: {r.text[:200]}"); break
        j = r.json()
        resp = j.get("response") if isinstance(j.get("response"), (dict, list)) else j
        if isinstance(resp, dict):
            prods = resp.get("products") or resp.get("items") or []
        elif isinstance(resp, list):
            prods = resp
        else:
            prods = []
        if first:
            print(f"Horoshop export: товарів={len(prods)}")
            first = False
        if not prods:
            break
        for p in prods:
            # категорія Blink: parent = {"id":.., "value":"Чоловічий одяг/Футболки"}
            # додаємо ВСІ рівні шляху (і батьківські групи, і підгрупи)
            c = p.get("parent")
            if isinstance(c, dict):
                c = c.get("value") or c.get("title") or c.get("name")
            if isinstance(c, str):
                for seg in re.split(r"[\\/]", c):
                    seg = seg.strip()
                    if seg and not seg.isdigit():
                        cats.add(seg)
        offset += len(prods)
        if len(prods) < 500:
            break
        time.sleep(0.3)
    return sorted(cats)


def write_catlists():
    """Майстер-список категорій ПО КОЖНОМУ магазину -> Firebase shop-reports/ads-catlist."""
    out = {}
    bs = _prom_groups(os.environ.get("TOKEN_BLACKSTREET", "").strip())
    if bs:
        out["Сайт-Black-street"] = bs
    bn = _prom_groups(os.environ.get("TOKEN_BONNA", "").strip())
    if bn:
        out["Сайт-Bonna-shop"] = bn
    bl = _horoshop_categories()
    if bl:
        out["Хор-Blink"] = bl
    if out and FIREBASE_DB_URL:
        requests.patch(f"{FIREBASE_DB_URL}/shop-reports/ads-catlist.json",
                       data=json.dumps(out, ensure_ascii=False).encode("utf-8"),
                       headers={"Content-Type": "application/json"}, timeout=60)
    print("Майстер-список категорій: " + ", ".join(f"{k.split('-')[-1]}={len(v)}" for k, v in out.items()))


def build_pay_detail_index(md_orders, cap=None, pay_days=None):
    """Тип оплаты по ДЕТАЛЬНОЙ карточке -> {внешний_номер: (pay, depAmt)}.
    С КЭШЕМ (shop-reports/ads-pay-cache по id): деталь тянем только для НОВЫХ и СВЕЖИХ заказов
    (последние PAY_FRESH_DAYS дней — у них цвет/статус ещё меняется), старые берём из кэша.
    Список заказов окна берётся из md_orders (один проход по MyDrop на прогон)."""
    if not MYDROP_KEY:
        return {}
    from concurrent.futures import ThreadPoolExecutor
    cap = cap if cap is not None else int(os.environ.get("MD_PAY_CAP", "4000"))
    pay_days = pay_days if pay_days is not None else int(os.environ.get("PAY_DAYS", "20"))
    fresh_days = int(os.environ.get("PAY_FRESH_DAYS", "3"))   # карточку перечитываем 3 дня: статус берём из списка, карточка нужна ради примечания
    headers = {"X-API-KEY": MYDROP_KEY, "Accept": "application/json"}
    today = dt.date.today()
    fresh_cutoff = (today - dt.timedelta(days=fresh_days)).isoformat()
    # id+дата заказов окна PAY_DAYS. Берём из уже полученного списка md_orders, если он покрывает окно
    # (раньше здесь было 3 отдельных запроса «кусками по 7 дней», но MyDrop фильтр по дате игнорирует —
    # каждый кусок заново листал 500 страниц).
    pay_from = (today - dt.timedelta(days=pay_days)).isoformat()
    id_date = {}
    md_days = [_md_day(m) for m in (md_orders or []) if isinstance(m, dict)]
    md_days = [d for d in md_days if d]
    if md_days and min(md_days) <= pay_from:
        src_list = md_orders
        print(f"pay-detail: окно {pay_days} дн. из уже полученного списка MyDrop ({len(md_orders)} заказов)")
    else:
        try:
            src_list = mydrop_fetch(pay_days)
        except Exception as e:
            print(f"pay-detail list: {e}"); src_list = []
    for m in src_list:
        if isinstance(m, dict) and m.get("id"):
            d = _md_day(m)
            if d and d < pay_from:
                continue
            id_date[str(m.get("id"))] = d
    # кэш классификаций {id: {ext, pay, dep}}
    cache = {}
    try:
        cache = requests.get(f"{FIREBASE_DB_URL}/shop-reports/ads-pay-cache2.json", timeout=40).json() or {}
    except Exception:
        cache = {}
    # деталь тянем только для: новых (нет в кэше) ИЛИ свежих (дата >= cutoff — цвет/статус ещё меняется)
    todo = [mid for mid, day in id_date.items() if (mid not in cache) or (day and day >= fresh_cutoff)]
    todo = todo[:cap]
    print(f"pay-detail: месяц {len(id_date)} заказов, в кэше {len(cache)}, тянем деталь {len(todo)}")

    def work(mid):
        try:
            det = mydrop_detail(mid, headers) or {}
            d = det.get("data") if isinstance(det.get("data"), dict) else det
            if not isinstance(d, dict):
                return None
            ext = _extnum({"data": d})
            if not ext:
                return None
            pay, dep = _pay_from_detail(d)
            os_ = d.get("orderSource")
            os_title = (os_.get("title") if isinstance(os_, dict) else os_) or ""
            src = _src_from_mydrop_ordersource(os_title)   # магазин-источник (Сайт-Black-street / Хор-Blink / Хор-Blink-FB)
            return (mid, ext, pay, dep, src, 1 if _md_is_fb(d) else 0, 1 if _find_deposit_note(d) else 0)
        except Exception:
            return None
    new_cache = {}
    with ThreadPoolExecutor(max_workers=16) as ex:
        for r in ex.map(work, todo):
            if r:
                new_cache[r[0]] = {"ext": r[1], "pay": r[2], "dep": r[3], "src": r[4], "day": id_date.get(r[0], ""), "fb": r[5], "dn": r[6]}
                _old = cache.get(r[0])
                # 2026-11-25.1: карточка МойДроп не знает SalesDrive «Оплачено» и даёт «cod» — не затираем «full»,
                # который поставил sync_pay_to_cache (задача ads). Иначе частый прогон phone каждый час сбрасывал
                # полную оплату свежих заказов, и в портале «Повна оплата» за последние дни была 0.
                # Снять «full» может только sync_pay_to_cache (видит «Оплачено»); задаток по карточке главнее.
                if (r[2] == "cod" and isinstance(_old, dict) and _old.get("pay") == "full"
                        and str(_old.get("ext") or "") == str(r[1])):
                    new_cache[r[0]]["pay"] = "full"
                # 2026-11-28.1: так же не затираем задаток из «Оплачено» SalesDrive (dsd=1) — карточка его не видит.
                if (r[2] == "cod" and isinstance(_old, dict) and _old.get("pay") == "deposit" and _old.get("dsd")
                        and str(_old.get("ext") or "") == str(r[1])):
                    new_cache[r[0]].update({"pay": "deposit", "dep": _old.get("dep", 0), "dsd": 1})
                if isinstance(_old, dict) and "self" in _old and str(_old.get("ext") or "") == str(r[1]):
                    new_cache[r[0]]["self"] = _old["self"]   # «Сами оформили» не теряем при перезаписи записи
    cache.update(new_cache)
    if FIREBASE_DB_URL and new_cache:
        try:
            requests.patch(f"{FIREBASE_DB_URL}/shop-reports/ads-pay-cache2.json",
                           data=json.dumps(new_cache, ensure_ascii=False).encode("utf-8"),
                           headers={"Content-Type": "application/json"}, timeout=60)
        except Exception as e:
            print(f"pay-cache: {e}")
    # собрать pay_idx по всем заказам месяца (из кэша)
    # ИСТОЧНИК ЗАКАЗА — из shop-reports/mydrop-order-loc/<MyDrop id> (пишет stats.py, та же классификация,
    # что в «Звіти по магазинах»): если там Black-facebook / Blink-facebook — это FB-заказ. Так трекер и Звіти
    # никогда не разойдутся по тому, какой заказ считать Facebook.
    loc = {}
    try:
        loc = requests.get(f"{FIREBASE_DB_URL}/shop-reports/mydrop-order-loc.json", timeout=60).json() or {}
    except Exception as e:
        print(f"order-loc: {e}")
    out = {}
    fb_loc = 0
    for mid in id_date:
        c = cache.get(mid)
        if c and c.get("ext"):
            lsrc = str((loc.get(str(mid)) or {}).get("src") or "")
            fb = 1 if ("facebook" in lsrc.lower() or c.get("fb")) else 0
            if "facebook" in lsrc.lower():
                fb_loc += 1
            _cp, _cd = c.get("pay", "cod"), c.get("dep", 0)
            if _cp == "deposit" and c.get("dsd"):
                # задаток из «Оплачено» SalesDrive — не «примечание»: build_ord пересчитает его по свежим
                # «Оплачено»/«Сума» (доплатили до полной → full), поэтому в pay_idx не даём ему приоритет.
                _cp, _cd = "cod", 0
            _dn = 0 if (c.get("pay") == "deposit" and c.get("dsd")) else (1 if c.get("dn") else 0)
            out[c["ext"]] = (_cp, _cd, fb, _dn)   # (pay, depAmt, fb, упоминание задатка)
    print(f"pay-detail: FB по order-loc (MyDrop «Ист. трафика»): {fb_loc}")
    print(f"pay-detail: pay_idx готов на {len(out)} заказов")
    return out


def update_website_margins(md_orders, days, pay_idx=None):
    """MyDrop-only обновление маржи сайтовых заказов (без SalesDrive). Матч по номеру заказа (ext).
    Проставляет margin/drop/продажну уже существующим заказам ads-ord за последние `days` дней,
    чтобы у свежих заказов маржа дотягивалась быстро, не завися от квоты SalesDrive."""
    if not FIREBASE_DB_URL:
        return
    mbe = build_margin_index(md_orders)
    if not mbe:
        print("update-margins: индекс маржи пуст"); return
    today = dt.date.today()
    touched, patched = {}, 0
    for src in ("Сайт-Black-street", "Сайт-Bonna-shop", "Хор-Blink"):
        for dd in range(days + 1):
            day = (today - dt.timedelta(days=dd)).isoformat()
            url = f"{FIREBASE_DB_URL}/shop-reports/ads-ord/{quote(src, safe='')}/{day}.json"
            try:
                ords = requests.get(url, timeout=40).json() or {}
            except Exception:
                ords = {}
            if not ords:
                continue
            upd = {}
            for oid, o in ords.items():
                if not o or o.get("phone"):          # телефонные не трогаем — у них своя маржа
                    continue
                ext = str(o.get("ext") or "")
                m = mbe.get(ext)
                pd = (pay_idx or {}).get(ext)        # деталь: (pay, depAmt) — задаток/оплата
                if isinstance(m, dict) and m.get("hidden"):
                    upd[oid] = None
                    continue
                o2 = dict(o); changed = False
                # ТИП ОПЛАТЫ: здесь только ЗАДАТОК (по примечанию MyDrop). «full» ставится в build_ord
                # по SalesDrive «Оплачено» — его тут не трогаем (полный пересчёт делает build_ord).
                if pd and pd[0] == "deposit" and _num(pd[1]) > 0:
                    if o.get("pay") != "deposit" or o.get("depAmt") != pd[1]:
                        o2["pay"] = "deposit"; o2["depAmt"] = pd[1]; changed = True
                # МАРЖА/статусы — только если есть маржа в MyDrop (не перетираем нулём)
                if isinstance(m, dict) and m.get("gross"):
                    ups = _num(o.get("upsSum"))
                    sale = round(max(_num(m.get("total")) - ups, 0.0), 2) or o.get("sum")
                    gross = round(m["gross"], 2)
                    # задаток возвращаем в продажну/маржу (как в build_ord)
                    _dep = _num(o2.get("depAmt")) if o2.get("pay") == "deposit" else 0
                    if _dep > 0 and m["approved"]:
                        sale = round(_num(sale) + _dep, 2); gross = round(gross + _dep, 2)
                    o2.update({"margin": gross, "drop": m["drop"], "sum": sale,
                               "approved": m["approved"], "sold": m["sold"], "refused": m["refused"]})
                    changed = True
                if changed:
                    upd[oid] = o2
            if upd:
                requests.patch(url, data=json.dumps(upd, ensure_ascii=False).encode("utf-8"),
                               headers={"Content-Type": "application/json"}, timeout=60)
                patched += len(upd)
                touched.setdefault(src, {})[day] = True
    print(f"update-margins: обновлено сайтовых заказов {patched}")
    if touched:
        reaggregate_ads_from_ord(touched)


def _collector_heartbeat(which):
    """Пишет в Firebase, какой прогон и когда реально отработал (чтобы видеть, что крутится)."""
    if not FIREBASE_DB_URL:
        return
    try:
        requests.put(f"{FIREBASE_DB_URL}/shop-reports/collector-heartbeat.json",
                     data=json.dumps({"at": dt.datetime.utcnow().isoformat(), "which": which},
                                     ensure_ascii=False).encode("utf-8"),
                     headers={"Content-Type": "application/json"}, timeout=30)
    except Exception as e:
        print(f"heartbeat: {e}")


def _status_histogram(md_orders):
    """ДИАГНОСТИКА: гистограмма названий статусов MyDrop -> Firebase shop-reports/mydrop-status-debug.
    Нужна, чтобы увидеть ТОЧНОЕ имя статуса «Оплачен» (для детекта полной оплаты)."""
    if not FIREBASE_DB_URL:
        return
    try:
        hist = {}
        desc_nonempty = 0
        desc_deposit = 0
        desc_samples = []
        for m in md_orders:
            if not isinstance(m, dict):
                continue
            os_ = m.get("orderStatus")
            t = str((os_.get("title") if isinstance(os_, dict) else os_) or "—")
            hist[t] = hist.get(t, 0) + 1
            d = str(m.get("description") or "").strip()
            if d:
                desc_nonempty += 1
                if _DEPOSIT_RX.search(d):
                    desc_deposit += 1
                    if len(desc_samples) < 10:
                        desc_samples.append(_note_signs(d))
        # hist как СПИСОК {title,count} — названия статусов могут содержать . / # $ [ ] (запрещены в ключах Firebase)
        hist_list = [{"title": k, "count": v} for k, v in sorted(hist.items(), key=lambda kv: -kv[1])]
        payload = {"at": dt.datetime.utcnow().isoformat(), "hist": hist_list,
                   "descNonEmpty": desc_nonempty, "descDeposit": desc_deposit,
                   "depositSamples": desc_samples}
        requests.put(f"{FIREBASE_DB_URL}/shop-reports/mydrop-status-debug.json",
                     data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                     headers={"Content-Type": "application/json"}, timeout=40)
        print(f"status-debug: статусов {len(hist)}")
    except Exception as e:
        print(f"status-debug: {e}")


def _parse_ret_date(s):
    """'06.01' / '09/01' / '10,01' -> '2026-01-06' (год = RETURNS_YEAR)."""
    s = (s or "").strip().replace("/", ".").replace(",", ".")
    m = re.match(r"^(\d{1,2})\.(\d{1,2})", s)
    if not m:
        return None
    dd, mm = int(m.group(1)), int(m.group(2))
    if not (1 <= dd <= 31 and 1 <= mm <= 12):
        return None
    return f"{RETURNS_YEAR:04d}-{mm:02d}-{dd:02d}"


def fetch_returns():
    """Читает опубликованную CSV возвратов и пишет в Firebase shop-reports/returns/<день> = {count,sum}.
    Колонки: [тег, ФИО+ТТН, сумма НАМ, СУММА ВОЗВРАТА(3), ДАТА(4), карта, ...]."""
    if not RETURNS_CSV_URL:
        return
    try:
        import csv as _csv, io as _io
        r = requests.get(RETURNS_CSV_URL, timeout=40)
        if r.status_code != 200:
            print(f"returns: HTTP {r.status_code}"); return
        rows = list(_csv.reader(_io.StringIO(r.content.decode("utf-8", "replace"))))
    except Exception as e:
        print(f"returns fetch error: {e}"); return
    agg = {}
    for i, row in enumerate(rows):
        if i == 0 or len(row) < 5:
            continue
        day = _parse_ret_date(row[4])
        if not day:
            continue
        raw = re.sub(r"[^\d.]", "", str(row[3] or ""))
        amt = float(raw) if raw else 0.0
        cell = agg.setdefault(day, {"count": 0, "sum": 0.0})
        cell["count"] += 1
        cell["sum"] = round(cell["sum"] + amt, 2)
    if FIREBASE_DB_URL and agg is not None:
        try:
            requests.put(f"{FIREBASE_DB_URL}/shop-reports/returns.json",
                         data=json.dumps(agg, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json"}, timeout=60)
            tot = sum(c["count"] for c in agg.values())
            print(f"returns: записано дней {len(agg)}, всего возвратов {tot}")
        except Exception as e:
            print(f"returns push error: {e}")


def sd_order_by_ext(ext):
    """Один заказ SalesDrive по внешнему номеру (externalId) — чтобы взять артикулы для потерянного заказа."""
    if not SD_URL or not SD_KEYS or not ext:
        return None
    _ki, _key = _next_key()
    if not _key:
        return None
    try:
        r = _sd_get("/api/order/list/",
                         params={"limit": 5, "filter[externalId]": str(ext)},
                         headers={"Form-Api-Key": _key}, timeout=TIMEOUT)
        if r.status_code != 200:
            return None
        for o in orders_from(r.json()):
            if str(o.get("externalId")) == str(ext):
                return o
    except Exception:
        return None
    return None


def find_and_add_missing(md_orders, days=None):
    """Дописывает в ads-ord заказы, которые ЕСТЬ в MyDrop (магазин по orderSource), но ПОТЕРЯНЫ в приложении.
    Артикул/категорию берём из SalesDrive по внешнему номеру. Ничего существующего не трогаем."""
    if not FIREBASE_DB_URL:
        return
    try:
        cache = requests.get(f"{FIREBASE_DB_URL}/shop-reports/ads-pay-cache2.json", timeout=40).json() or {}
    except Exception:
        cache = {}
    pay_days = max(int(os.environ.get("PAY_DAYS", "20")), int(days or 0) + 1)   # «уже есть» — не уже окна списка MyDrop
    today = dt.date.today()
    srcs = ["Сайт-Black-street", "Сайт-Bonna-shop", "Хор-Blink", "Хор-Blink-FB", "Сайт-Black-street-FB"]
    # уже имеющиеся внешние номера в ads-ord за окно
    existing = set()
    for src in srcs:
        for dd in range(pay_days + 1):
            day = (today - dt.timedelta(days=dd)).isoformat()
            try:
                ords = requests.get(f"{FIREBASE_DB_URL}/shop-reports/ads-ord/{quote(src, safe='')}/{day}.json", timeout=40).json() or {}
            except Exception:
                ords = {}
            for o in ords.values():
                if o and o.get("ext"):
                    existing.add(str(o["ext"]))
    store_by_src = {"Сайт-Black-street": "blackstreet", "Сайт-Bonna-shop": "bonna",
                    "Хор-Blink": "blink", "Хор-Blink-FB": "blink", "Сайт-Black-street-FB": "blackstreet"}
    cap = int(os.environ.get("MISSING_CAP", "30"))   # лимит дозапросов SalesDrive за прогон (10/мин)
    sd_sleep = float(os.environ.get("MISSING_SD_SLEEP", "6.5"))
    added = {}
    n = 0
    for m in md_orders:
        if n >= cap:
            break
        if not isinstance(m, dict):
            continue
        c = cache.get(str(m.get("id")))
        if not c or not c.get("ext") or not c.get("src"):
            continue
        ext = str(c["ext"])
        if ext in existing:
            continue
        if _md_hidden(m):
            continue
        src = c["src"]; day = c.get("day") or str(m.get("dateTime") or "")[:10]
        if not day:
            continue
        # артикулы/категория из SalesDrive по ext (с паузой — лимит SalesDrive 10/мин)
        sd = sd_order_by_ext(ext)
        time.sleep(sd_sleep)
        cat = None; items = []
        oid_key = "md" + str(m.get("id"))
        if sd:
            if sd.get("id"):
                oid_key = str(sd.get("id"))   # тот же ключ, что у build_ord — чтобы полный прогон перезаписал, а не задвоил
            e = extract(sd)
            store = store_by_src.get(src)
            cats = []
            for sku in e["skus"]:
                cc = category_of(sku, store)
                if cc and cc not in cats:
                    cats.append(cc)
            if len(cats) > 1:
                catkey, catname = MIXED_KEY, "Потребує розподілу (кілька категорій)"
            elif cats:
                catkey, catname = fbkey(cats[0]), cats[0]
            else:
                catkey, catname = "_no_cat", "(без категорії)"
            for it in e["mainItems"]:
                info = product_of(it.get("sku"), store) if it.get("sku") else {}
                items.append({"sku": it.get("sku"), "name": it.get("name") or info.get("name") or "",
                              "img": info.get("img") or "", "href": it.get("href") or "", "price": it.get("price")})
            camp = camp_of(src, [it.get("name") for it in items])
        else:
            catkey, catname, camp = "_no_cat", "(без категорії)", ""
        info = _md_margin_info(m)
        if info.get("hidden"):
            continue
        ups = 0.0
        # тип оплаты: задаток (примечание MyDrop / кэш детали / комментарий SD) → SD «Оплачено» → накладений
        pay, depAmt = info.get("pay", "cod"), info.get("depAmt", 0)
        dsd = 0
        if not (pay == "deposit" and _num(depAmt) > 0):
            if c.get("pay") == "deposit" and _num(c.get("dep")) > 0 and not (sd and c.get("dsd")):
                pay, depAmt = "deposit", c.get("dep"); dsd = 1 if c.get("dsd") else 0
            elif sd and _deposit_amount(extract(sd).get("comment")) > 0:
                pay, depAmt = "deposit", _deposit_amount(extract(sd).get("comment"))
            elif sd:
                _e = extract(sd)
                pay, depAmt = _pay_by_sd(_e.get("payed"), _e.get("amount"))
                dsd = 1 if pay == "deposit" else 0
            else:
                pay, depAmt = "cod", 0
        _dep = _num(depAmt) if (pay == "deposit" and info["approved"]) else 0   # задаток → в продажну/маржу
        rec = {"catKey": catkey, "catName": catname, "camp": camp,
               "approved": info["approved"], "sold": info["sold"], "refused": info["refused"],
               "sum": round(_num(info["total"]) + _dep, 2), "upsSum": ups, "upsCount": 0,
               "margin": round(info["gross"] + _dep, 2), "drop": info["drop"],
               "pay": pay, "depAmt": depAmt, "dsd": dsd,
               "depNote": 1 if (pay == "deposit" or info.get("depNote") or (c.get("dn") and not c.get("dsd"))) else 0,
               "notCounted": 1 if info.get("notCounted") else 0,
               "items": items, "ext": ext, "fromMD": 1}
        _note = _sd_note(sd) if sd else ""
        if _note:
            rec["note"] = _note
        added.setdefault(src, {}).setdefault(day, {})[oid_key] = rec
        existing.add(ext)
        n += 1
    # запись
    cnt = 0
    for src, days in added.items():
        for day, ords in days.items():
            try:
                requests.patch(f"{FIREBASE_DB_URL}/shop-reports/ads-ord/{quote(src, safe='')}/{day}.json",
                               data=json.dumps(ords, ensure_ascii=False).encode("utf-8"),
                               headers={"Content-Type": "application/json"}, timeout=60)
                cnt += len(ords)
            except Exception as e:
                print(f"add-missing {src}/{day}: {e}")
    print(f"add-missing: дописано потерянных заказов {cnt}")


def phone_only_run():
    """Частый прогон: ТОЛЬКО MyDrop (не тратит квоту SalesDrive): ручные (web) заказы -> корзина «Телефон»,
    маржа/тип оплаты сайтовым заказам, потерянные заказы, возвраты.
    Окно: частый прогон — MD_FAST_DAYS (7), ночной полный — MD_FULL_DAYS (35). Один проход по MyDrop."""
    mode = run_mode("phone")
    window = FULL_DAYS if mode == "full" else FAST_DAYS
    print(f"run-mode: phone {mode}, окно {window} дн.")
    md = mydrop_fetch(window, MD_MAX_PAGES)   # mydrop_fetch сам останавливается на дате окна
    print(f"phone-only: MyDrop заказов {len(md)}")
    try:
        _collector_heartbeat("phone-only")
    except Exception as e:
        print(f"diag(phone): {e}")
    pay_idx = {}
    try:
        pay_idx = build_pay_detail_index(md, pay_days=window)
    except Exception as e:
        print(f"pay-detail: {e}")
    load_skucamp()
    tree = build_phone_bucket(md)
    n = sum(len(d) for s in tree.values() for d in s.values())
    print(f"phone-only: телефонных заказов {n}")
    if os.environ.get("PHONE_DETAIL_DEBUG", "").strip() in ("1", "true", "yes"):
        _phone_detail_debug(md)
    push_ord_firebase(tree)
    # маржа сайтовым заказам из MyDrop (по номеру) — без SalesDrive; ошибка шага не роняет прогон
    try:
        update_website_margins(md, window, pay_idx)
    except Exception as e:
        print(f"update-margins: пропущено из-за ошибки: {e}")
    try:
        find_and_add_missing(md, window)
    except Exception as e:
        print(f"add-missing: пропущено из-за ошибки: {e}")
    try:
        fetch_returns()
    except Exception as e:
        print(f"returns: пропущено из-за ошибки: {e}")
    if mode == "full":
        mark_full_done("phone")


def _phone_detail_debug(md_orders):
    """Разовая диагностика: где в MyDrop лежит «Источник заказа». Тянем карточку (detail)
    первых телефонных заказов и пишем ВСЕ ключи + сырой объект в phone-detail-debug."""
    if not FIREBASE_DB_URL or not MYDROP_KEY:
        return
    headers = {"X-API-KEY": MYDROP_KEY, "Accept": "application/json"}
    phone = [m for m in md_orders
             if str(m.get("createdWith") or "").lower() in MD_WEB_MARKERS_BUCKET]
    samples = []
    list_keys = set()
    for m in phone[:5]:
        oid = m.get("id")
        for k in m.keys():
            list_keys.add(k)
        det = mydrop_detail(oid, headers)
        d = det.get("data") if isinstance(det.get("data"), dict) else det
        samples.append({
            "id": oid,
            "createdWith": m.get("createdWith"),
            "listKeys": sorted(m.keys()),
            "detailKeys": sorted(d.keys()) if isinstance(d, dict) else [],
            # no-pii-debug-1206: только ключи (listKeys/detailKeys), сырые карточки с ПДн не пишем
        })
        time.sleep(0.2)
    payload = {"at": dt.datetime.now().isoformat(),
               "phoneCount": len(phone),
               "listKeysUnion": sorted(list_keys),
               "samples": samples}
    url = f"{FIREBASE_DB_URL}/shop-reports/phone-detail-debug.json"
    r = requests.put(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                     headers={"Content-Type": "application/json"}, timeout=60)
    print(f"phone-detail-debug: HTTP {r.status_code}, карточек {len(samples)}; ответ: {r.text[:200]}")


# ВЕРСИЯ СБОРЩИКА. Пишется в Firebase shop-reports/versions/ads при каждом запуске — портал «Звіти»
# сравнивает с требуемой и показывает красную плашку, если на сервере стоит старая копия.
COLLECTOR_VERSION = "2026-12-06.10"



# ──────────────────────────── САМООБНОВЛЕНИЕ ────────────────────────────
# Чат портала публикует новую версию скрипта в Firebase: shop-reports/scripts/{job} = {ver, code (gzip+base64), sig}.
# При запуске: если ver новее встроенной — проверяем HMAC-SHA256 подпись (ключ ниже; без него код не выполнится),
# сохраняем во временный файл и перезапускаемся на нём. Владельцу больше не нужно ставить zip ради правок скрипта.
# Отключить: переменная окружения NO_SELF_UPDATE=1.
# Ключ подписи НЕ хранится в GitHub (репо публичный): env SELF_UPDATE_KEY или файл .selfupdate-key рядом со скриптом
# (кладётся в пакет на сервер отдельно). Нет ключа — самообновление просто выключено.
def _load_self_update_key():
    k = os.environ.get("SELF_UPDATE_KEY", "").strip()
    if k:
        return k
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".selfupdate-key"), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""
SELF_UPDATE_KEY = _load_self_update_key()

def self_update(node, current_version, name):
    import subprocess, base64, gzip, hmac, hashlib
    if not FIREBASE_DB_URL or not SELF_UPDATE_KEY or os.environ.get("NO_SELF_UPDATE", "").strip() == "1":
        return
    try:
        r = requests.get(f"{FIREBASE_DB_URL}/shop-reports/scripts/{node}.json", timeout=20)
        meta = r.json() if r.status_code == 200 else None
        if not isinstance(meta, dict) or not meta.get("ver") or not meta.get("code") or not meta.get("sig"):
            return
        if str(meta["ver"]) <= str(current_version):
            return
        raw = base64.b64decode(meta["code"])
        sig = hmac.new(SELF_UPDATE_KEY.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, str(meta["sig"])):
            print(f"self-update: подпись версии {meta['ver']} не совпала — игнорирую"); return
        code = gzip.decompress(raw)
        compile(code, name, "exec")
        path = os.path.join(os.getcwd(), name)
        with open(path, "wb") as f:
            f.write(code)
        print(f"self-update: {current_version} -> {meta['ver']}, перезапускаюсь на новой версии"); sys.stdout.flush()
        env = dict(os.environ); env["NO_SELF_UPDATE"] = "1"
        rc = subprocess.call([sys.executable, "-u", path], env=env)
        sys.exit(rc)
    except SystemExit:
        raise
    except Exception as e:
        print(f"self-update: {e}")


def report_version(job):
    if not FIREBASE_DB_URL:
        return
    try:
        requests.put(f"{FIREBASE_DB_URL}/shop-reports/versions/{job}.json",
                     data=json.dumps({"ver": COLLECTOR_VERSION, "at": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z"}).encode("utf-8"),
                     headers={"Content-Type": "application/json"}, timeout=20)
        print(f"version: collector {COLLECTOR_VERSION}")
    except Exception as e:
        print(f"version: {e}")


def main():
    self_update("collector", COLLECTOR_VERSION, "collector_remote.py")
    report_version("phone" if os.environ.get("SD_PHONE_ONLY", "").strip() in ("1", "true", "yes") else "ads")
    if os.environ.get("SD_PHONE_ONLY", "").strip() in ("1", "true", "yes"):
        phone_only_run()
        return
    if os.environ.get("SD_MYDROP", "").strip() in ("1", "true", "yes"):
        mydrop_probe(DAYS)
        return
    if not SD_URL or not SD_KEYS:
        raise SystemExit("Нет SALESDRIVE_URL или SALESDRIVE_API_KEY — положи в Secrets/Variables.")
    global MAX_PAGES
    mode = run_mode("ads")
    # SalesDrive: частый — не больше 7 дней; полный (ночью) — 35 дней (и не меньше настройки ads_days)
    sd_days = max(DAYS, FULL_DAYS) if mode == "full" else min(DAYS, FAST_DAYS)
    if mode == "full":
        MAX_PAGES = max(MAX_PAGES, 100)   # 35 дн. ≈ 5 000 заказов SalesDrive
    print(f"run-mode: ads {mode}, окно {sd_days} дн.")
    date_from = (dt.date.today() - dt.timedelta(days=sd_days)).isoformat()
    print(f"SalesDrive: заказы с {date_from}, по {LIMIT}/страницу.")

    if PROBE:
        probe(fetch_page(1, date_from))
        return

    orders = fetch_all(date_from)
    mirror_compare(orders, date_from)
    print(f"Всего заказов за период: {len(orders)}")
    global SD_SELF_KEY
    _self_info = (None, None, "not-found")
    try:
        SD_SELF_KEY, _sl, _st, _how = detect_self_key(orders)
        _self_info = (_sl, _st, _how)
        print(f"self-flag: ключ поля «Сами оформили» = {SD_SELF_KEY!r} ({_how}, {_sl!r}, {_st!r})")
    except Exception as e:
        print(f"self-flag detect: {e}"); SD_SELF_KEY = None
    try:
        _fb_field_probe(orders)   # ДИАГНОСТИКА: в каком поле SalesDrive лежит «fb» (для источника Blink-FB)
    except Exception as e:
        print(f"fb-probe: {e}")

    # маржа из MyDrop по внешнему номеру (если задан ключ)
    mbe = {}
    mbe_ph = {}
    pay_idx = {}
    md = []
    if MYDROP_KEY:
        # один проход по MyDrop на прогон (окно режима, см. run_mode) — его же берут
        # маржа, «Телефон» и pay-detail (раньше 4 прохода по 500 страниц, см. mydrop_fetch).
        # MyDrop: окно SalesDrive + 1 день запаса — заказ SalesDrive без пары в MyDrop (mbe) старше 1 дня
        # build_ord УДАЛЯЕТ из базы, поэтому список MyDrop обязан покрыть всё окно SalesDrive.
        md_window = sd_days + 1
        md = mydrop_fetch(md_window)
        print(f"MyDrop: заказов {len(md)} (окно {md_window} дн.)")
        try:
            _collector_heartbeat("ads-full")  # пульс: идёт полный прогон
            _status_histogram(md)             # лёгкая диагностика статусов (список) — пусть будет
        except Exception as e:
            print(f"diag(ads): {e}")
        phone_debug(md)   # диагностика: какие заказы с «сайт» в примечании реально пришли из MyDrop
        mbe = build_margin_index(md)
        mbe_ph = build_margin_phone_index(md)
        try:
            pay_idx = build_pay_detail_index(md, pay_days=md_window)   # тип оплаты по детали (задаток/оплата по цвету) за весь месяц
        except Exception as e:
            print(f"pay-detail(ads): {e}"); pay_idx = {}
        site = [extract(x) for x in orders]
        site = [e for e in site if e["source"] in WANTED_SOURCES]
        cov = sum(1 for e in site if str(e["externalId"]) in mbe)
        cov2 = sum(1 for e in site if str(e["externalId"]) not in mbe and e.get("phone") in mbe_ph)
        print(f"Маржа сматчена: по номеру {cov}, доп. по телефону {cov2}, из {len(site)} сайтовых заказов")

    # карта артикул -> кампания (для разнесения заказов по кампаниям Google Ads)
    load_skucamp()

    agg, articles = aggregate(orders, mbe)

    # мастер-список каталога больше НЕ тянем: категории берём из рекламируемых
    # product_type Google Ads (узел ads-google-cat, пишется Google-скриптом).

    # сводка в лог (проверка перед записью)
    print("\n=== СВОДКА ПО КАМПАНИЯМ ===")
    for src in sorted(agg):
        tot = {}
        for day, cats in agg[src].items():
            for ck, c in cats.items():
                t = tot.setdefault(ck, {"cat": c["cat"], "leads": 0, "approved": 0, "sum": 0.0, "upsSum": 0.0, "margin": 0.0})
                t["leads"] += c["leads"]; t["approved"] += c["approved"]
                t["sum"] += c["sum"]; t["upsSum"] += c["upsSum"]; t["margin"] += c.get("margin", 0)
        print(f"\n[{src}]")
        for ck, t in sorted(tot.items(), key=lambda kv: -kv[1]["leads"]):
            print(f"  {t['cat'][:42]:<42} заявок={t['leads']:>4} апрув={t['approved']:>4} "
                  f"сума={t['sum']:>9.0f} маржа={t['margin']:>8.0f} допрод={t['upsSum']:>7.0f}")

    if not APRUV_STATUS:
        print("\n(!) APRUV_STATUS не задан — 'апрув' везде 0. Добавь секрет APRUV_STATUS "
              "со списком id статусов-апрув через запятую.")
    # поордерная детализация (товары, дроп, маржа) — постоянная история;
    # ads собираем ИЗ ads-ord, чтобы учитывались и телефонные заказы из MyDrop.
    try:
        ordtree = build_ord(orders, mbe, mbe_ph, pay_idx)
        # все ручные (web) заказы MyDrop -> корзина «Телефон» (магазин/кампанию назначают вручную)
        phone_tree = build_phone_bucket(md)
        nph = 0
        for src, days in phone_tree.items():
            for day, ords in days.items():
                ordtree.setdefault(src, {}).setdefault(day, {}).update(ords)
                nph += len(ords)
        if nph:
            print(f"Заказы по телефону (ручные web-заказы MyDrop): {nph}")
        # диагностика: покрытие заказов картой артикул->кампания (проверка item_id ↔ наш артикул)
        _cov_t = _cov_c = 0
        for _src, _days in ordtree.items():
            for _day, _os in _days.items():
                for _o in _os.values():
                    if not isinstance(_o, dict):   # None = скрытый заказ (помечен на удаление) — пропускаем
                        continue
                    _cov_t += 1
                    if _o.get("camp"):
                        _cov_c += 1
        print(f"Кампания по артикулу: сматчено {_cov_c}/{_cov_t} заказов")
        push_ord_firebase(ordtree)
        reaggregate_ads_from_ord(ordtree)
        try:
            sync_pay_to_cache(ordtree)
        except Exception as _e:
            print(f"pay-cache sync: {_e}")
        try:
            sync_self_to_cache(orders, SD_SELF_KEY, _self_info)
        except Exception as _e:
            print(f"self-flag sync: {_e}")
        try:
            fetch_returns()   # возвраты из Google-таблицы -> Firebase (раньше только в задаче phone, которая на сервере не запускалась)
        except Exception as _e:
            print(f"returns: {_e}")
    except Exception as e:
        print(f"ads-ord: {e}")
        push_ads_firebase(agg)   # запасной путь, если поордерная сборка упала
        return                   # полный прогон не засчитываем — повторится этой же ночью
    if mode == "full":
        mark_full_done("ads")


if __name__ == "__main__":
    main()
