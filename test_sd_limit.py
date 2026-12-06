"""Тест sd-limit-1206: collector считает свои запросы к SalesDrive в sd-usage.json (формат сервера) и при лимите
выходит с кодом 3 (раньше 0 — «Здоровье» было зелёным без данных). Запуск: python3 test_sd_limit.py (сеть не нужна)."""
import json, os, sys, tempfile

tmp = tempfile.mkdtemp(prefix="sdl-")
os.environ["SD_USAGE_FILE"] = os.path.join(tmp, "sd-usage.json")
os.environ["SALESDRIVE_URL"] = "blink.salesdrive.me"
os.environ["SALESDRIVE_API_KEY"] = "k1"
os.environ["SALESDRIVE_API_KEY2"] = "k2"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collector as c  # noqa: E402

c.time.sleep = lambda s: None
fails = 0
def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails += 1

class R:
    def __init__(self, status, body):
        self.status_code, self.text, self._b = status, json.dumps(body), body
    def json(self):
        return self._b

MODE = {"m": "ok"}
seen = []
def fake_get(url, params=None, headers=None, timeout=None):
    seen.append(url)
    if MODE["m"] == "ok":
        return R(200, {"data": [{"id": 1}], "totalPage": 1})
    if MODE["m"] == "400":
        return R(400, {"status": "error", "message": "API limit reached. API period: 24 hour. API limit: 1000."})
    if MODE["m"] == "400param":
        return R(400, {"status": "error", "message": "Parameter limit must be <= 100"})
    if MODE["m"] == "503":
        return R(503, {"status": "error"})
    return R(429, {"status": "error"})
c.requests.get = fake_get

def usage():
    return json.load(open(os.environ["SD_USAGE_FILE"], encoding="utf-8"))

# 1) обычная страница — учтена как чтение списка, без отказа
r = c.fetch_page(1, "2026-12-01")
u = usage()
h = list(u["hours"].values())[0]
check("200: страница получена", isinstance(r, dict) and r.get("data"))
check("200: учёт who=collector, n=1, list=1, limited=0", u["who"] == "collector" and h == {"n": 1, "list": 1, "limited": 0} and u["last_limit_at"] is None)

# 2) оба ключа упёрлись в суточный лимит (400 «API limit reached») → код 3, отказ в учёте
MODE["m"] = "400"
code = None
try:
    c.fetch_page(1, "2026-12-01")
except SystemExit as e:
    code = e.code
u = usage()
check("400-лимит на всех ключах → выход с кодом 3 (было 0)", code == 3)
check("400-лимит → last_limit_at записан, limited > 0", u["last_limit_at"] is not None and list(u["hours"].values())[0]["limited"] >= 1)

def run_page():
    c._sd_dead.clear()
    seen.clear()
    try:
        c.fetch_page(1, "2026-12-01")
    except SystemExit as e:
        return e.code
    return None

# 3) 429 → сразу код 3, ОДИН запрос (повтор тоже съел бы лимит аккаунта)
MODE["m"] = "429"
code = run_page()
check("429 → код 3 (было 0)", code == 3)
check("429 → ровно 1 запрос, без повторов по ключам (было до 6)", len(seen) == 1)

# 4) 5xx → «SalesDrive недоступний», код 4 (не лимит), не больше SD_5XX_TRIES запросов
MODE["m"] = "503"
code = run_page()
check("503 → код 4 «недоступний», а не 3 «лимит»", code == 4)
check("503 → запросов не больше SD_5XX_TRIES", len(seen) == c.SD_5XX_TRIES)

# 5) 400 про параметр limit — не лимит: ни код 3, ни отметки в учёте
before_limit = usage()["last_limit_at"]
MODE["m"] = "400param"
code = run_page()
check("400 «Parameter limit…» — не считается лимитом (не код 3)", code not in (3, 0, None))
check("400 «Parameter limit…» — last_limit_at не сдвинулся", usage()["last_limit_at"] == before_limit)

# 6) поиск заказа по внешнему номеру тоже считается
c._sd_dead.clear()
MODE["m"] = "ok"
before = list(usage()["hours"].values())[0]["n"]
c.sd_order_by_ext("ABC-1")
check("sd_order_by_ext учтён в sd-usage.json", list(usage()["hours"].values())[0]["n"] == before + 1)

# 7) чтение через зеркало CF (/sd-mirror/<токен>) — не SalesDrive: в учёт не пишется (№47)
before = json.dumps(usage())
c.SD_URL = "frosty-base-dfesynchronization.bonnashops.workers.dev/sd-mirror/" + "k" * 24
c._sd_dead.clear()
MODE["m"] = "ok"
c.fetch_page(1, "2026-12-01")
check("через /sd-mirror/ — учёт не меняется (это не запрос к SalesDrive)", json.dumps(usage()) == before)
c.SD_URL = "blink.salesdrive.me"

# 8) в коде не осталось прямых запросов к SalesDrive мимо учёта
src = open(c.__file__, encoding="utf-8").read()
check("все запросы к SalesDrive — через _sd_get", '_base() + "/api' not in src)

print("ИТОГО:", "OK" if not fails else f"{fails} FAIL")
sys.exit(1 if fails else 0)
