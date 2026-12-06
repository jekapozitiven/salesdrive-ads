"""Тест mask-key-1206: значение ключа зеркала не попадает ни в stdout, ни в stderr (трассировки), ни в mirror-compare.jsonl.
Запуск: python3 test_mask_key.py — запускает collector в подпроцессе (подмена stdout ставится при импорте)."""
import os, subprocess, sys, tempfile

KEY = "secretKEY" + "x" * 20
here = os.path.dirname(os.path.abspath(__file__))
tmp = tempfile.mkdtemp(prefix="mk-")
env = dict(os.environ, SALESDRIVE_URL="frosty-base.example.workers.dev/sd-mirror/" + KEY, SD_USAGE_FILE=os.path.join(tmp, "u.json"),
           MIRROR_COMPARE_FILE=os.path.join(tmp, "mc.jsonl"), PYTHONPATH=here)
code = r'''
import sys, collector as c
print("лог с ключом:", c.SD_URL)
print("в ошибке requests: Max retries exceeded with url: https://x/sd-mirror/%s/api/order/list/" % c._MIRROR_KEY, file=sys.stderr)
class R:
    status_code = 200
    def json(self): return {"data": [], "totals": {"pages": 1}}
def boom(*a, **k): raise ConnectionError("url: " + c.SD_URL + " and raw " + c._MIRROR_KEY)
c.requests.get = boom
c.mirror_compare([], "2026-12-01")
raise RuntimeError("трассировка с ключом " + c._MIRROR_KEY)
'''
p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=tmp)
out = p.stdout + p.stderr
mc = open(os.path.join(tmp, "mc.jsonl"), encoding="utf-8").read() if os.path.exists(os.path.join(tmp, "mc.jsonl")) else ""
fails = 0
def check(n, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + n)
    if not ok: fails += 1
check("ключа нет в stdout/stderr (print, ошибка, трассировка)", KEY not in out)
check("вместо ключа — <ключ>", out.count("<ключ>") >= 3)
check("трассировка дошла (подмена не ломает вывод ошибок)", "RuntimeError" in out)
check("ключа нет в mirror-compare.jsonl", mc and KEY not in mc)
print("ИТОГО:", "OK" if not fails else f"{fails} FAIL"); sys.exit(1 if fails else 0)
