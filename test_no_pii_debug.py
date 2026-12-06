"""Тест no-pii-debug-1206: phone-debug (ПДн клиентов в Firebase) пишется ТОЛЬКО при PHONE_DEBUG=1,
и даже тогда — без номеров телефонов. Запуск: python3 test_no_pii_debug.py (сеть не нужна)."""
import os, re, sys, json, importlib

os.environ["FIREBASE_DB_URL"] = "https://example.invalid"
os.environ.pop("PHONE_DEBUG", None)
os.environ.pop("MD_DEBUG_PHONE", None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collector  # noqa: E402

calls = []
class FakeResp:
    status_code = 200
    text = "{}"
collector.requests.put = lambda url, **kw: calls.append((url, kw)) or FakeResp()

NOTE_PII = "оформил с сайта блек Arm-637, Іваненко Олена 067 111 22 33, запасний +38 (050) 123-45-67, ще 050-123-45-67 завдаток 200"
ORDERS = [
    {"id": 1, "phone": "+380501234567", "name": "Іваненко Олена", "dateTime": "2026-12-06 10:00", "description": NOTE_PII,
     "orderStatus": {"title": "Оформленные"}},
    {"id": 2, "phone": "0671112233", "dateTime": "2026-12-06 11:00", "description": "обычный заказ"},
]

fails = 0
def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails += 1

# 1) без PHONE_DEBUG — в Firebase ничего не уходит
calls.clear()
collector.phone_debug(ORDERS)
check("без PHONE_DEBUG=1 phone-debug не пишется", not any("phone-debug" in u for u, _ in calls))

# 2) с PHONE_DEBUG=1 — пишется, но без телефонов (нет цепочек из 9+ цифр)
os.environ["PHONE_DEBUG"] = "1"
calls.clear()
collector.phone_debug(ORDERS)
sent = [kw.get("data") for u, kw in calls if "phone-debug" in u]
check("с PHONE_DEBUG=1 phone-debug пишется", len(sent) == 1)
body = sent[0].decode("utf-8") if sent and isinstance(sent[0], bytes) else str(sent[0] if sent else "")
check("в phone-debug нет номеров телефонов", not re.search(r"\d{9,}", re.sub(r"\d{4}-\d{2}-\d{2}T[\d:.]+", "", body)))

DIGITS = re.compile(r"\d(?:[\s().\-+]*\d){6,}")
def pii_free(text):
    return not DIGITS.search(text) and "Іваненко" not in text and "Олена" not in text
check("в phone-debug примітка без ФИО и телефонов (пробелы/скобки/дефисы)", pii_free(re.sub(r'"at": "[^"]*"|"dateTime": "[^"]*"', "", body)))

# 4) mydrop-status-debug.depositSamples — каждый полный прогон, без флага: тоже без ПДн
os.environ.pop("PHONE_DEBUG", None)
calls.clear()
collector._status_histogram(ORDERS)
st = [kw.get("data") for u, kw in calls if "mydrop-status-debug" in u]
sb = st[0].decode("utf-8") if st and isinstance(st[0], bytes) else ""
check("mydrop-status-debug пишется", bool(sb))
check("depositSamples без ФИО и телефонов", bool(sb) and pii_free(re.sub(r'"at": "[^"]*"', "", sb)) and "[номер]" in sb)

# 5) ручные дампы — только ключи, мёртвый код удалён
src0 = open(collector.__file__, encoding="utf-8").read()
check("mydrop-debug без сырых заказов (samples: md[:3])", '"samples": md[:3]' not in src0)
check("phone-detail-debug без listRaw/detailRaw", "listRaw" not in src0 and "detailRaw" not in src0)
check("мёртвые _probe_examples/_detail_sample_debug удалены", "_probe_examples" not in src0 and "_detail_sample_debug" not in src0)

# 3) в коде нет зашитого номера телефона по умолчанию
src = open(collector.__file__, encoding="utf-8").read()
m = re.search(r'MD_DEBUG_PHONE",\s*"(\d*)"', src)
check("MD_DEBUG_PHONE без номера по умолчанию", m is not None and m.group(1) == "")

print("ИТОГО:", "OK" if not fails else f"{fails} FAIL")
sys.exit(1 if fails else 0)
