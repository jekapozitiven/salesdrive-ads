#!/usr/bin/env python3
"""Локальный самотест логики collector.py (без сети). Запуск:  python test_logic.py"""
import importlib.util, os
spec = importlib.util.spec_from_file_location(
    "collector", os.path.join(os.path.dirname(os.path.abspath(__file__)), "collector.py"))
c = importlib.util.module_from_spec(spec); spec.loader.exec_module(c)

ok = True
def check(name, cond):
    global ok
    if not cond:
        ok = False; print(f"FAIL {name}")

# --- источник по sajt / допродажи (extract) ---
samples = [
  ({"id": 1, "externalId": "428260271", "sajt": 22, "expensesAmount": 0, "orderTime": "2026-09-17 10:00:00",
    "products": [{"sku": "Ads-637", "price": 1589, "amount": 1, "upsell": 0, "href": "https://black-street.com.ua/x"}]},
   {"source": "Сайт-Black-street", "shop": "Black-street", "upsellSum": 0}),
  ({"id": 3, "externalId": "1879", "sajt": 19, "expensesAmount": 0, "orderTime": "2026-09-17 10:00:00",
    "products": [{"sku": "Arm-A574", "price": 2099, "amount": 1, "upsell": 0, "href": "https://blink.in.ua/x"},
                 {"sku": "", "price": 250, "amount": 1, "upsell": 1, "text": "Покращена Модель"}]},
   {"source": "Хор-Blink", "shop": "Blink", "upsellSum": 250}),
]
for o, exp in samples:
    e = c.extract(o)
    for k, v in exp.items():
        check(f"extract id={o['id']} {k}: ждали {v!r}, получили {e[k]!r}", e[k] == v)

# --- note: комментарий менеджера (sd-note-1201) ---
cn = c._clean_note
check("телефон +38 (067) 123-45-67", "123" not in cn("клієнт +38 (067) 123-45-67 передумав") and "[номер]" in cn("клієнт +38 (067) 123-45-67 передумав"))
check("телефон 0671234567", cn("тел 0671234567 не бере") == "тел [номер] не бере")
check("телефон 067 123 45 67", cn("067 123 45 67 відмова") == "[номер] відмова")
check("ТТН 20450012345678", cn("ТТН 20450012345678 повернення") == "ТТН [номер] повернення")
check("почта", cn("пише на a.b-c@gmail.com") == "пише на [почта]")
check("сумма и дата остаются", cn("передплата 200 грн, 01.12.2026 не забрав") == "передплата 200 грн, 01.12.2026 не забрав")
check("короткие числа остаются (розмір 42, 3 дні)", cn("розмір 42 малий, 3 дні") == "розмір 42 малий, 3 дні")
check("пробелы схлопнуты", cn("  дорого \n\n  дуже  ") == "дорого дуже")
long = cn("а" * 1000)
check("≤300 символов", len(long) == 300 and long.endswith("…"))
check("пусто/None", cn(None) == "" and cn("") == "")

sn = c._sd_note
check("Відмова(6) → note", sn({"statusId": 6, "comment": "не підійшов розмір"}) == "не підійшов розмір")
check("Повернення(7) → note", sn({"statusId": "7", "comment": "брак"}) == "брак")
check("Нелід(16) → note", sn({"statusId": 16, "comment": "не замовляв"}) == "не замовляв")
check("Продаж(5) → без note", sn({"statusId": 5, "comment": "все ок"}) == "")
check("Нове(1) → без note", sn({"statusId": 1, "comment": "x"}) == "")
check("Відмова без коментаря → ''", sn({"statusId": 6, "comment": None}) == "")

# --- build_ord: поле note попадает в ads-ord только у отказов ---
c.product_of = lambda sku, store=None: {"category": "Штани", "name": sku, "img": ""}
c.APRUV_STATUS = {"2"}
today = c.dt.date.today().isoformat()
def sdo(i, st, com):
    return {"id": i, "externalId": f"E{i}", "sajt": 22, "expensesAmount": 0, "orderTime": f"{today} 09:00:00",
            "statusId": st, "comment": com, "primaryContact": {"phone": "+380671234567"},
            "products": [{"sku": "Ads-637", "price": 1000, "amount": 1, "upsell": 0}]}
out = c.build_ord([sdo(101, 6, "Клієнт 0671234567 сказав дорого"), sdo(102, 5, "продаж, тел 0671234567"),
                   sdo(103, 16, "")])
day = out.get(c.fbkey("Сайт-Black-street"), {}).get(today, {})
check("build_ord: Відмова note без телефона", day.get("101", {}).get("note") == "Клієнт [номер] сказав дорого")
check("build_ord: Продаж без note", "note" not in day.get("102", {"note": 1}))
check("build_ord: Нелід без коментаря — без note", "note" not in day.get("103", {"note": 1}))
check("build_ord: прочие поля на месте", day.get("101", {}).get("ext") == "E101" and "sum" in day.get("101", {}))

check("COLLECTOR_VERSION 2026-12-01.1", c.COLLECTOR_VERSION == "2026-12-01.1")

print("ВСЁ ЗЕЛЁНОЕ" if ok else "ЕСТЬ ОШИБКИ")
raise SystemExit(0 if ok else 1)
