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

ORDERS = [
    {"id": 1, "phone": "+380501234567", "dateTime": "2026-12-06 10:00", "description": "оформил с сайта блек Arm-637"},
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

# 3) в коде нет зашитого номера телефона по умолчанию
src = open(collector.__file__, encoding="utf-8").read()
m = re.search(r'MD_DEBUG_PHONE",\s*"(\d*)"', src)
check("MD_DEBUG_PHONE без номера по умолчанию", m is not None and m.group(1) == "")

print("ИТОГО:", "OK" if not fails else f"{fails} FAIL")
sys.exit(1 if fails else 0)
