"""Тест mirror-compare-1206 (№47): сравнение зеркала CF и зеркала сервера. Запуск: python3 test_mirror_compare.py (сеть не нужна)."""
import json, os, sys, tempfile

tmp = tempfile.mkdtemp(prefix="mc-")
os.environ["MIRROR_COMPARE_FILE"] = os.path.join(tmp, "mirror-compare.jsonl")
os.environ["SD_USAGE_FILE"] = os.path.join(tmp, "sd-usage.json")
os.environ["SALESDRIVE_URL"] = "frosty-base-dfesynchronization.bonnashops.workers.dev/sd-mirror/" + "k" * 24
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collector as c  # noqa: E402

fails = 0
def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails += 1

class R:
    def __init__(self, status, body):
        self.status_code, self._b = status, body
    def json(self):
        return self._b

A = [{"id": 1, "statusId": 5, "paymentAmount": 1000}, {"id": 2, "statusId": 6, "paymentAmount": 500}]
SERVER = {"rows": list(A), "code": 200}
seen = []
def fake_get(url, params=None, headers=None, timeout=None):
    seen.append(url)
    return R(SERVER["code"], {"data": SERVER["rows"], "totals": {"pages": 1}})
c.requests.get = fake_get

# 1) адрес сравнения выводится из ключа зеркала CF
check("адрес зеркала сервера — тот же ключ", c._compare_url() == "https://5-222-43-145.sslip.io/api/cf/frosty/sd-mirror/" + "k" * 24)

# 2) совпадает — ok, строка в файле
d = c.mirror_compare(A, "2026-11-29")
check("совпадают — ok:true", d["ok"] is True and d["a"] == 2 and d["b"] == 2)
check("запрос ушёл в зеркало сервера, не в SalesDrive", seen and seen[-1].startswith("https://5-222-43-145.sslip.io/api/cf/frosty/sd-mirror/"))

# 3) расхождения: нет заявки, другой статус, другая сумма
SERVER["rows"] = [{"id": 1, "statusId": 4, "paymentAmount": 1000}, {"id": 3, "statusId": 5, "paymentAmount": 10}]
d = c.mirror_compare(A + [{"id": 4, "statusId": 1, "paymentAmount": 7}], "2026-11-29")
check("расхождения посчитаны (нет на сервере 2, лишняя 1, статус 1)", d["ok"] is False and d["only_a"] == 2 and d["only_b"] == 1 and d["status"] == 1)
SERVER["rows"] = [{"id": 1, "statusId": 5, "paymentAmount": 999}, {"id": 2, "statusId": 6, "paymentAmount": 500}]
check("другая сумма — расхождение", c.mirror_compare(A, "2026-11-29")["sum"] == 1)

# 4) зеркало сервера недоступно — ошибка в строке, прогон не падает
SERVER["code"] = 503
d = c.mirror_compare(A, "2026-11-29")
check("503 — ok:false с ошибкой, без исключения", d["ok"] is False and "503" in d["error"])

# 4б) ошибка сети с адресом зеркала — ключ НЕ попадает в лог и файл
def boom(url, params=None, headers=None, timeout=None):
    raise ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}/api/order/list/?page=1")
c.requests.get = boom
d = c.mirror_compare(A, "2026-11-29")
check("ошибка сети — ключ зеркала замаскирован (<ключ>)", "k" * 24 not in json.dumps(d, ensure_ascii=False) and "<ключ>" in d["error"])
c.requests.get = fake_get

# 5) в файле — по строке на прогон, без ПДн (только счётчики и id)
lines = open(os.environ["MIRROR_COMPARE_FILE"], encoding="utf-8").read().strip().split("\n")
check("mirror-compare.jsonl — 5 строк, ключа нет", len(lines) == 5 and "k" * 24 not in "".join(lines) and all(json.loads(l).get("at") for l in lines))

# 6) не в SalesDrive и не в учёт лимита
check("учёт sd-usage не тронут (сравнение не ходит в SalesDrive)", not os.path.exists(os.environ["SD_USAGE_FILE"]))

# 7) прямой SalesDrive или SD_COMPARE_BASE=off — сравнения нет
c.SD_URL = "blink.salesdrive.me"
check("прямой SalesDrive — сравнения нет", c.mirror_compare(A, "2026-11-29") is None)
c.SD_URL = "x.workers.dev/sd-mirror/" + "k" * 24
c.SD_COMPARE_BASE = "off"
check("SD_COMPARE_BASE=off — выключено", c.mirror_compare(A, "2026-11-29") is None)

print("ИТОГО:", "OK" if not fails else f"{fails} FAIL")
sys.exit(1 if fails else 0)
