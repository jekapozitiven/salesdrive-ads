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

# 8) PR #6: свежие (моложе 10 мин) — отдельно и не дают ok:false; старые — дают; номера все
import datetime as _dt
NOW = _dt.datetime(2026, 12, 6, 14, 37, 6, tzinfo=_dt.timezone.utc)   # 16:37:06 Киев
def row(i, st, upd):
    return {"id": i, "statusId": st, "paymentAmount": 1, "updateAt": upd}
a_rows = [row(i, 4, "2026-12-06 16:20:00") for i in range(1, 16)] + [row(100, 4, "2026-12-06 10:00:00")]
b_rows = [row(i, 5, "2026-12-06 16:32:40") for i in range(1, 16)] + [row(100, 4, "2026-12-06 10:00:00")]
d = c.mirror_diff(a_rows, b_rows, now=NOW)
check("15 статусов изменены за 4 мин — все свежие, старых 0", d["status"] == 15 and d["fresh_n"] == 15 and d["old"] == 0 and d["ex"] == [])
check("номера — все 15, не первые 10, по порядку", d["fresh"] == [str(i) for i in range(1, 16)])
b_rows2 = list(b_rows); b_rows2[-1] = row(100, 9, "2026-12-06 16:00:00")   # изменена 37 мин назад
d = c.mirror_diff(a_rows, b_rows2, now=NOW)
check("старое расхождение (37 мин) — в ex, считается", d["old"] == 1 and d["ex"] == ["100"] and d["fresh_n"] == 15)
d = c.mirror_diff([row(i, 1, "2026-12-01 10:00:00") for i in range(200, 215)], [row(i, 2, "2026-12-01 10:00:00") for i in range(200, 215)], now=NOW)
check("15 старых расхождений — в ex все 15", d["old"] == 15 and len(d["ex"]) == 15)
d = c.mirror_diff([row(7, 1, "")], [row(7, 2, None)], now=NOW)
check("время неизвестно — считаем старой (строже)", d["old"] == 1 and d["ex"] == ["7"])
d = c.mirror_diff([], [row(15876, 1, "2026-12-06 16:31:13")], now=NOW)
check("новая заявка только на сервере, 6 мин — свежая", d["only_b"] == 1 and d["fresh"] == ["15876"] and d["old"] == 0)

# 9) mirror_compare: ok зависит только от старых
c.SD_URL = "x.workers.dev/sd-mirror/" + "k" * 24
c.SD_COMPARE_BASE = "https://5-222-43-145.sslip.io/api/cf/frosty"
_now = _dt.datetime.now(_dt.timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("Europe/Kyiv")).strftime("%Y-%m-%d %H:%M:%S")
SERVER["code"] = 200
SERVER["rows"] = [row(1, 5, _now)]
d = c.mirror_compare([row(1, 4, "2026-12-06 09:00:00")], "2026-11-29")
check("mirror_compare: только свежее расхождение — ok:true", d["ok"] is True and d["fresh_n"] == 1)
SERVER["rows"] = [row(1, 5, "2026-12-01 09:00:00")]
d = c.mirror_compare([row(1, 4, "2026-12-01 09:00:00")], "2026-11-29")
check("mirror_compare: старое расхождение — ok:false", d["ok"] is False and d["ex"] == ["1"])

print("ИТОГО:", "OK" if not fails else f"{fails} FAIL")
sys.exit(1 if fails else 0)
