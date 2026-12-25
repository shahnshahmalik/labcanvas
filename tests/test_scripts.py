import http.server
import json
import os
import socket
import threading
import time
import unittest
from unittest.mock import patch

from tests.base import AppTest

from app import ai_tools, runner, scripts

LINUX = os.path.exists("/proc/self/limits")


def script(code, schedule="always", **spec):
    return {"title": "Sensor", "kind": "script", "schedule": schedule, "tz": "UTC", "spec": {"code": code, **spec}}


class ScriptsTest(AppTest):
    """The real runner and real script processes, without the separate users (that needs root; see CI)."""

    def setUp(self):
        super().setUp()
        self.sign_in()
        scripts._values = None
        scripts._dirty.clear()
        scripts._always.clear()
        p = patch.object(scripts, "FIRST_RETRY", 0.1)
        p.start()
        self.addCleanup(p.stop)
        ours, theirs = socket.socketpair()
        self.link = scripts.Link(ours)
        self.runner = runner.Runner(theirs, isolate=False)
        threads = [threading.Thread(target=x.serve, daemon=True) for x in (self.link, self.runner)]
        for t in threads:
            t.start()

        def close():
            self.link.close()
            for t in threads:
                t.join(5)
        self.addCleanup(close)
        self.until(lambda: scripts.runner()["connected"])

    def until(self, check, seconds=8):
        end = time.time() + seconds
        while time.time() < end:
            if result := check():
                return result
            time.sleep(0.02)
        self.fail("timed out: " + json.dumps(self.http.get("/api/tasks").json())[:1500])

    def turn_on(self, body):
        r = self.http.post("/api/tasks", json=body)
        self.assertEqual(r.status_code, 201, r.text)
        t = r.json()
        r = self.http.post(f"/api/tasks/{t['id']}/switch", json={"on": True, "version": t["version"]})
        self.assertEqual(r.status_code, 204, r.text)
        return t["id"]

    def task(self):
        return self.http.get("/api/tasks").json()["tasks"][0]

    def run_once(self, code, **spec):
        tid = self.turn_on(script(code, "0 0 1 1 *", **spec))
        self.assertEqual(self.http.post(f"/api/tasks/{tid}/run").status_code, 202)
        run = self.until(lambda: next((r for r in self.http.get("/api/tasks").json()["runs"]
                                       if r["ok"] is not None and r["task_id"] == tid), None))
        self.http.delete(f"/api/tasks/{tid}")
        return run

    def output(self, run):
        return "\n".join(x["text"] for x in run["detail"]["log"])

    def test_publish_and_widget(self):
        self.turn_on(script("import canvas, time\nn = canvas.read('count', 0)\nwhile True:\n    n += 1\n    canvas.publish('count', n)\n    time.sleep(.05)"))
        self.until(lambda: scripts.published(["count"])["count"])
        allowed, other = self.add("clock"), self.add("clock", x=3)
        url = f"/api/widgets/{allowed['id']}/data"
        self.assertEqual(self.http.get(url, params={"name": "count"}).status_code, 403)
        ai_tools.run_tool("save_widget_type", {"id": "show", "name": "Show", "code": "x", "capabilities": ["data"]})
        w = self.add("show", "Show", x=6)
        r = self.http.get(f"/api/widgets/{w['id']}/data", params={"name": ["count", "none"]}).json()
        self.assertGreater(r["count"]["value"], 0)
        self.assertIsNone(r["none"])
        self.assertEqual(self.task()["publishes"], ["count"])
        # Written to disk only now and then, and read back after a restart.
        self.assertEqual(self.rows("SELECT * FROM published"), [])
        scripts.flush()
        self.assertEqual(len(self.rows("SELECT * FROM published")), 1)

    def test_stops_when_turned_off_changed_or_deleted(self):
        tid = self.turn_on(script("import time\nprint('one')\ntime.sleep(99)"))
        first = self.until(lambda: list(self.runner.scripts.values()))[0].process
        self.http.post(f"/api/tasks/{tid}/switch", json={"on": False})
        self.assertIsNotNone(first.wait(5))
        t = self.http.put(f"/api/tasks/{tid}", json=script("import time\nprint('two')\ntime.sleep(99)")).json()
        self.assertFalse(t["on"])
        self.http.post(f"/api/tasks/{tid}/switch", json={"on": True, "version": t["version"]})
        self.until(lambda: [x["text"] for x in (self.task()["status"] or {"log": []})["log"]] == ["two"])
        second = list(self.runner.scripts.values())[0].process
        self.http.delete(f"/api/tasks/{tid}")
        self.assertIsNotNone(second.wait(5))
        self.until(lambda: not self.runner.scripts and not scripts._runs)

    def test_restarts_after_a_crash(self):
        self.turn_on(script("import canvas\nn = canvas.read('n', 0) + 1\ncanvas.publish('n', n)\nif n < 3: raise ValueError('oops')\nimport time\ntime.sleep(99)"))
        self.until(lambda: (scripts.published(["n"])["n"] or {}).get("value") == 3)
        status = self.task()["status"]
        self.assertEqual(status["state"], "running")
        self.assertIn("ValueError: oops", "\n".join(x["text"] for x in status["log"]))

    def test_runs_once(self):
        run = self.run_once("print('hello')\nprint('done, all fine')")
        self.assertEqual((run["ok"], run["summary"]), (True, "done, all fine"))
        run = self.run_once("x = 1\nraise ValueError('broken')")
        self.assertEqual((run["ok"], run["summary"]), (False, "ValueError: broken"))
        self.assertIn('File "script", line 2', self.output(run))
        with patch.object(scripts, "MAX_SECONDS", 0.5):
            self.assertFalse(self.run_once("import time\ntime.sleep(99)")["ok"])

    def test_fetch_only_reaches_what_was_allowed(self):
        self.http.put("/api/secrets/MINE", json={"value": "s3cret-value"})
        self.http.put("/api/secrets/OTHER", json={"value": "0ther-value"})
        seen = []

        async def fake(req, grants, values):
            seen.append((req["url"], grants, values))
            return {"status": 200, "headers": {}, "body": '{"a": 1}'}
        code = "import canvas\nprint(canvas.fetch('https://api.example.com/x', json={'q': 1}).json()['a'])"
        with patch.object(scripts, "proxy_request", fake):
            self.assertEqual(self.run_once(code, hosts=["api.example.com"], secrets=["MINE"])["summary"], "1")
        self.assertEqual(seen, [("https://api.example.com/x", {"hosts": ["api.example.com"], "secrets": ["MINE"]}, {"MINE": "s3cret-value"})])
        run = self.run_once("import canvas\ncanvas.fetch('https://other.example.com')", hosts=["api.example.com"])
        self.assertIn("not one of the allowed hosts", run["summary"])
        run = self.run_once("import canvas\ncanvas.fetch('https://api.example.com/{{secret.OTHER}}')", hosts=["api.example.com"])
        self.assertIn("not allowed", run["summary"])

    def test_headers_reach_an_allowed_host_only(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Cookie"), self.headers.get("Host")))
                self.send_response(302 if self.path == "/away" else 200)
                if self.path == "/away":  # another port is another host
                    self.send_header("Location", f"http://127.0.0.1:{servers[1].server_port}/there")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        servers = [http.server.HTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        hosts = [f"127.0.0.1:{s.server_port}" for s in servers]
        for s in servers:
            threading.Thread(target=s.serve_forever, args=(0.05,), daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.http.put("/api/secrets/MINE", json={"value": "s3cret-value"})
        code = f"import canvas\nfor p in ('here', 'away'): canvas.fetch('http://{hosts[0]}/' + p, headers={{'Cookie': 'a={{{{secret.MINE}}}}', 'Host': 'x'}})"
        run = self.run_once(code, hosts=hosts, secrets=["MINE"])
        self.assertTrue(run["ok"], run)
        self.assertEqual(seen, [("/here", "a=s3cret-value", hosts[0]), ("/away", "a=s3cret-value", hosts[0]), ("/there", None, hosts[1])])

    def test_misbehaving_scripts(self):
        run = self.run_once("for i in range(100000): print('x' * 50)")
        self.assertLessEqual(len(run["detail"]["log"]), scripts.LOG_LINES)
        run = self.run_once("import canvas\ncanvas.publish('big', 'x' * 70000)")
        self.assertIn("64 KB", run["summary"])
        run = self.run_once("import canvas\ncanvas.publish('big', 'x' * 700000)")
        self.assertFalse(run["ok"])
        run = self.run_once("import canvas\nfor _ in range(9): canvas._out.write('{}\\n'); canvas._out.flush()\nimport time; time.sleep(99)")
        self.assertFalse(run["ok"])
        self.assertTrue(self.run_once("print('others still run')")["ok"])

    def test_names_belong_to_one_script(self):
        self.turn_on(script("import canvas, time\ncanvas.publish('a', 1)\ntime.sleep(99)"))
        self.until(lambda: scripts.published(["a"])["a"])
        run = self.run_once("import canvas\ncanvas.publish('a', 2)")
        self.assertIn("another script", run["summary"])
        self.http.delete(f"/api/tasks/{self.task()['id']}")
        self.assertIsNone(scripts.published(["a"])["a"])

    def test_without_the_runner(self):
        self.link.close()
        self.until(lambda: not scripts.runner()["connected"])
        run = self.run_once("print(1)")
        self.assertEqual(run["ok"], False)
        self.assertIn("runner", run["summary"])

    def test_bad_scripts(self):
        for spec, schedule in (({"code": ""}, "always"), ({"code": "def x(:"}, "always"), ({"code": "x", "hosts": "a.com"}, "always"),
                               ({"code": "x", "hosts": ["*"]}, "always"), ({"code": "x", "secrets": ["lower"]}, "always"),
                               ({"code": "x", "devices": ["/etc/passwd"]}, "always"), ({"code": "x", "devices": ["/dev/../etc/x"]}, "always"),
                               ({"code": "x" * 70000}, "always"), ({"code": "x"}, "sometimes")):
            r = self.http.post("/api/tasks", json={**script("x", schedule), "spec": spec})
            self.assertEqual(r.status_code, 400, spec)
        self.assertEqual(self.http.post("/api/tasks", json={**script("x"), "kind": "request", "spec": {"url": "https://a.com"}}).status_code, 400)

    def test_the_assistant(self):
        text, _, _ = ai_tools.run_tool("save_task", script("import time\nprint('ran')\ntime.sleep(99)"))
        tid = json.loads(text)["saved"]
        self.assertNotIn("print", ai_tools.run_tool("get_dashboard", {})[0])
        time.sleep(0.3)
        self.assertEqual(self.runner.scripts, {})  # off until the user turns it on
        self.http.post(f"/api/tasks/{tid}/switch", json={"on": True, "version": self.task()["version"]})
        self.until(lambda: self.task()["status"]["log"])
        out = json.loads(ai_tools.run_tool("get_task", {"id": tid})[0])
        self.assertEqual((out["state"], out["output"]), ("running", ["ran"]))
        self.assertIn("print('ran')", out["spec"]["code"])

    @unittest.skipUnless(LINUX, "kernel limits are tested on Linux")
    def test_limits(self):
        self.runner.isolate = True
        with patch.object(runner.os, "geteuid", lambda: 0), patch.object(runner.subprocess, "Popen", _popen_without_user):
            for code, error in (
                ("x = b'x' * (200 << 20)", "MemoryError"),
                ("import mmap\nmmap.mmap(-1, 300 << 20)", "Cannot allocate memory"),
                ("import os\nf = os.memfd_create('x')\nos.write(f, b'x')", "File too large"),
                ("import resource\nresource.setrlimit(resource.RLIMIT_DATA, (1 << 40, 1 << 40))", "not allowed to raise"),
            ):
                run = self.run_once(code)
                self.assertFalse(run["ok"], code)
                self.assertIn(error, self.output(run))


_popen = runner.subprocess.Popen


def _popen_without_user(*args, user=None, group=None, extra_groups=None, **kw):
    return _popen(*args, **kw)


