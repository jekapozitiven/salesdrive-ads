"""Тест no-pii-debug-1206: в отладочные узлы Firebase (phone-debug, mydrop-status-debug.depositSamples,
mydrop-debug, phone-detail-debug) НЕ уходит ни текст примітки, ни телефоны, ни ФИО — только признаки.
ads-ord.note (текст нужен порталу) чистится _clean_note с основами ФИО контактов, включая surname.
Запуск: python3 test_no_pii_debug.py (сеть не нужна)."""
import os, re, sys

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

NOTE1 = "Артеменко\nхл 190 90\nцена 2399 завдаток 200, оформил с сайта блек Arm-637"
NOTE2 = "Отримувач Шевчишин Богдан, з сайту, тел +38 (050) 123-45-67, 067 111 22 33, завдаток 150"
ORDERS = [
    {"id": 1, "phone": "+380501234567", "name": "Олена", "surname": "Артеменко", "dateTime": "2026-12-06 10:00",
     "description": NOTE1, "orderStatus": {"title": "Оформленные"}},
    {"id": 2, "phone": "0671112233", "name": "Ігор", "surname": "Коваль", "dateTime": "2026-12-06 11:00",
     "description": NOTE2, "orderStatus": {"title": "Оформленные"}},
]
# каждое слово примітки (3+ букв) и каждая группа цифр-телефон не должны попасть в запись
NOTE_WORDS = {w for n in (NOTE1, NOTE2) for w in re.findall(r"[A-Za-zА-Яа-яІіЇїЄєҐґ'’]{3,}", n)}

fails = 0
def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails += 1

def body_of(node):
    sent = [kw.get("data") for u, kw in calls if node in u]
    return sent[0].decode("utf-8") if sent and isinstance(sent[0], bytes) else (str(sent[0]) if sent else "")

def leaks(text):
    t = re.sub(r'"(at|dateTime)": "[^"]*"', "", text)
    found = sorted(w for w in NOTE_WORDS if w in t)
    if re.search(r"\d(?:[\s().\-+]*\d){6,}", t):
        found.append("<телефон>")
    return found

# 1) без PHONE_DEBUG — phone-debug не пишется
calls.clear()
collector.phone_debug(ORDERS)
check("без PHONE_DEBUG=1 phone-debug не пишется", not body_of("phone-debug"))

# 2) с PHONE_DEBUG=1 — пишется, только признаки
os.environ["PHONE_DEBUG"] = "1"
calls.clear()
collector.phone_debug(ORDERS)
b = body_of("phone-debug")
check("с PHONE_DEBUG=1 phone-debug пишется", bool(b))
check("phone-debug: ни слова из примітки, ни телефона " + str(leaks(b)), bool(b) and not leaks(b))
check("phone-debug: признаки есть (deposit 200, len)", '"deposit": 200' in b and '"len":' in b)

# 3) mydrop-status-debug.depositSamples — каждый полный прогон, без флага
os.environ.pop("PHONE_DEBUG", None)
calls.clear()
collector._status_histogram(ORDERS)
sb = body_of("mydrop-status-debug")
check("mydrop-status-debug пишется", bool(sb))
check("depositSamples: ни слова из примітки " + str(leaks(sb)), bool(sb) and not leaks(sb))
check("depositSamples: признаки (deposit 150)", '"deposit": 150' in sb)

# 4) ads-ord.note (текст нужен порталу): фамилия из surname контакта маскируется
o = {"statusId": "6", "comment": "Артеменко передумала, тел 067 111 22 33",
     "primaryContact": {"surname": "Артеменко", "name": "Олена"}}
n = collector._sd_note(o)
check("ads-ord.note: фамилия из surname → [ім'я] (" + n + ")", "Артеменко" not in n and "[ім'я]" in n and "[номер]" in n)
o2 = {"statusId": "7", "comment": "повернення, Шевчишин відмовився", "primaryContact": {"lName": "Шевчишин", "fName": "Богдан"}}
n2 = collector._sd_note(o2)
check("ads-ord.note: фамилия из lName → [ім'я] (" + n2 + ")", "Шевчишин" not in n2)
n3 = collector._sd_note({"statusId": "6", "comment": "Артеменко: клієнт передумав", "primaryContact": {"lName": "Коваль"}})
check("ads-ord.note: менеджер КЦ без совпадения с клиентом остаётся (" + n3 + ")", "Артеменко" in n3)

# 5) ручные дампы — только ключи, мёртвый код удалён, номера в коде нет
src = open(collector.__file__, encoding="utf-8").read()
check("mydrop-debug без сырых заказов", '"samples": md[:3]' not in src)
check("phone-detail-debug без listRaw/detailRaw", "listRaw" not in src and "detailRaw" not in src)
check("мёртвые _probe_examples/_detail_sample_debug удалены", "_probe_examples" not in src and "_detail_sample_debug" not in src)
m = re.search(r'MD_DEBUG_PHONE",\s*"(\d*)"', src)
check("MD_DEBUG_PHONE без номера по умолчанию", m is not None and m.group(1) == "")

print("ИТОГО:", "OK" if not fails else f"{fails} FAIL")
sys.exit(1 if fails else 0)
