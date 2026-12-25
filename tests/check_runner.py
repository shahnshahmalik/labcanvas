"""CI only: scripts that try to get out of the real script runner. Usage: check_runner.py <base url> <cookie jar>"""

import json
import sys
import time
import urllib.request

BASE, JAR = sys.argv[1:]
# curl's format: seven fields with tabs, the last two are the name and the value
COOKIES = "; ".join("=".join(line.split("\t")[5:7]) for line in open(JAR).read().splitlines() if line.count("\t") == 6)


def api(path, body=None, method=None):
    r = urllib.request.Request(BASE + "/api" + path, json.dumps(body).encode() if body is not None else None,
                               {"X-LabCanvas": "1", "Content-Type": "application/json", "Cookie": COOKIES}, method=method)
    text = urllib.request.urlopen(r, timeout=30).read()
    return json.loads(text) if text else None


def run(code, **spec):
    t = api("/tasks", {"title": "check", "kind": "script", "schedule": "0 0 1 1 *", "tz": "UTC", "spec": {"code": code, **spec}})
    api(f"/tasks/{t['id']}/switch", {"on": True, "version": t["version"]})
    api(f"/tasks/{t['id']}/run", method="POST", body={})
    for _ in range(300):
        r = next((r for r in api("/tasks")["runs"] if r["task_id"] == t["id"]), None)
        if r and r["ok"] is not None:
            api(f"/tasks/{t['id']}", method="DELETE")
            return r["ok"], "\n".join(x["text"] for x in r["detail"].get("log", []))
        time.sleep(0.1)
    raise SystemExit("timed out: " + code)


def check(name, code, want, ok=False, **spec):
    got = run(code, **spec)
    print("ok  " if got[0] == ok and want in got[1] else "FAIL", name, "->", got[1].splitlines()[-1:] or got)
    if got[0] != ok or want not in got[1]:
        print(got[1])
        failed.append(name)


failed = []
for _ in range(60):
    runner = api("/tasks")["runner"]
    if runner["connected"]:
        break
    time.sleep(0.5)
print(runner)
DEVICE = "/dev/loop-control"
assert runner["devices"] == [DEVICE], runner

check("libraries work", "import gpiod, smbus2, serial, json, ssl, sqlite3, datetime\nprint('fine')", "fine", ok=True)
check("own user, no privileges", "import os\ns = open('/proc/self/status').read()\nassert os.getuid() >= 20000 and os.getgid() >= 20000 and not os.getgroups()\n"
      "assert 'CapEff:\\t0000000000000000' in s and 'NoNewPrivs:\\t1' in s, s\nprint('fine')", "fine", ok=True)
check("no other process", "import subprocess\nsubprocess.run(['id'])", "BlockingIOError")
check("no fork", "import os\nos.fork()", "BlockingIOError")
check("no thread", "import threading\nthreading.Thread(target=print).start()", "can't start new thread")
check("memory", "x = b'x' * (200 << 20)", "MemoryError")
check("memory in small steps", "x = []\nwhile True: x.append(b'x' * 100000)", "MemoryError")
check("shared memory", "import mmap\nx = mmap.mmap(-1, 300 << 20)", "Cannot allocate memory")
check("memory files", "import os\nos.write(os.memfd_create('x'), b'x')", "File too large")
check("no raising limits", "import resource\nresource.setrlimit(resource.RLIMIT_DATA, (1 << 40, 1 << 40))", "not allowed")
for path in ("/tmp/x", "/dev/shm/x", "/srv/app/x", "/run/labcanvas-scripts/x", "/x"):
    check("no files: " + path, f"open({path!r}, 'w').write('x')", "Error")
check("no network", "import socket\nsocket.create_connection(('1.1.1.1', 53), 3)", "unreachable")
check("no name lookups", "import socket\nsocket.getaddrinfo('example.com', 80)", "gaierror")
check("not LabCanvas's socket", "import socket\nsocket.socket(socket.AF_UNIX).connect('/run/labcanvas-scripts/app.sock')", "PermissionError")
check("not the runner", "import os\nos.kill(1, 9)", "PermissionError")
check("not the runner's memory", "import os\nfor p in os.listdir('/proc'):\n    if p.isdigit() and int(p) != os.getpid():\n"
      "        try: open(f'/proc/{p}/mem', 'rb')\n        except PermissionError: pass\n        else: raise SystemExit('opened ' + p)\nprint('fine')", "fine", ok=True)
check("hardware needs permission", f"open({DEVICE!r}, 'rb')", "PermissionError")
check("allowed hardware", f"open({DEVICE!r}, 'rb')\nprint('fine')", "fine", ok=True, devices=[DEVICE])
check("only allowed hosts", "import canvas\ncanvas.fetch('https://example.com')", "not one of the allowed hosts")
check("allowed host", "import canvas\nprint(canvas.fetch('https://example.com').status)", "200", ok=True, hosts=["example.com"])
raise SystemExit(f"failed: {failed}" if failed else 0)
