import json
import os
import struct
import threading
from http.server import BaseHTTPRequestHandler

from tests.base import AppTest

import httpx

from app import helper, helper_client

CONTAINERS = [
    {"Id": "b" * 64, "Names": ["/web"], "Image": "nginx", "State": "running", "Status": "Up 2 hours (unhealthy)", "Created": 1,
     "Labels": {"com.docker.compose.project": "site", "secret.label": "hidden-value"},
     "Mounts": [{"Source": "/hidden-path"}],
     "Ports": [{"IP": "0.0.0.0", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"}, {"PrivatePort": 443, "Type": "tcp"}]},
    {"Id": "a" * 64, "Names": ["/db"], "Image": "postgres", "State": "exited", "Status": "Exited (1) 1 minute ago", "Created": 2,
     "Labels": None, "Ports": []},
]


def frame(stream: int, text: str) -> bytes:
    return struct.pack(">BxxxI", stream, len(text.encode())) + text.encode()


LOG = frame(1, "2026-01-01T10:00:00.000000000Z hello wörld\n") + frame(2, "2026-01-01T10:00:01.000000000Z oops\n")


class FakeDocker(BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_GET(self):
        self.seen.append(self.path)
        status, body, ctype = 404, b"{}", "application/json"
        if self.path.startswith("/containers/json"):
            status, body = 200, json.dumps(CONTAINERS).encode()
        elif self.path.startswith("/containers/web/logs"):
            status, body, ctype = 200, LOG, "application/vnd.docker.multiplexed-stream"
        elif self.path.startswith("/containers/db/logs"):  # started with a terminal: plain text
            status, body, ctype = 200, b"2026-01-01T10:00:00.0Z plain\r\n", "application/vnd.docker.raw-stream"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    address_string = helper.Handler.address_string
    log_message = helper.Handler.log_message


class HelperTest(AppTest):
    def setUp(self):
        super().setUp()
        self.sign_in()
        helper_client._cache.update(t=0.0, data=None)
        FakeDocker.seen.clear()

    def start(self):
        for path, handler in ((helper.DOCKER, FakeDocker), (helper.LISTEN, helper.Handler)):
            server = helper.Server(path, handler)
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
            self.addCleanup(os.unlink, path)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def test_containers(self):
        self.start()
        w = self.add("containers", "Containers")
        r = self.http.get(f"/api/widgets/{w['id']}/containers")
        self.assertEqual(r.status_code, 200, r.text)
        db, web = r.json()
        self.assertEqual((db["name"], db["state"], db["project"]), ("db", "exited", None))
        self.assertEqual((web["health"], web["project"], web["ports"][0]["public"]), ("unhealthy", "site", 8080))
        self.assertNotIn("hidden", r.text)

    def test_logs(self):
        self.start()
        w = self.add("container-logs", "Logs")
        url = f"/api/widgets/{w['id']}/logs"
        r = self.http.get(url, params={"container": "web", "tail": 9999}).json()
        self.assertEqual([(x["stream"], x["text"]) for x in r["lines"]], [("stdout", "hello wörld"), ("stderr", "oops")])
        self.assertIn("tail=500", FakeDocker.seen[-1])
        r = self.http.get(url, params={"container": "db"}).json()
        self.assertEqual(r["lines"][0]["text"], "plain")
        self.assertEqual(self.http.get(url, params={"container": "nope"}).status_code, 404)
        before = len(FakeDocker.seen)
        for bad in ("../images", "web/exec", "web?x=1", ""):
            self.assertEqual(self.http.get(url, params={"container": bad}).status_code, 400, bad)
        self.assertEqual(len(FakeDocker.seen), before)

    def test_widgets_need_permission(self):
        self.start()
        clock, containers = self.add("clock"), self.add("containers", "Containers", x=3)
        self.assertEqual(self.http.get(f"/api/widgets/{clock['id']}/containers").status_code, 403)
        # Seeing containers doesn't include reading their logs.
        self.assertEqual(self.http.get(f"/api/widgets/{containers['id']}/logs?container=web").status_code, 403)
        self.assertEqual(FakeDocker.seen, [])

    def test_without_the_helper(self):
        w = self.add("containers", "Containers")
        r = self.http.get(f"/api/widgets/{w['id']}/containers")
        self.assertEqual(r.status_code, 503)
        self.assertIn("helper", r.json()["detail"])

    def test_the_helper_only_reads_unless_cleanup_is_on(self):
        self.start()
        with httpx.Client(transport=httpx.HTTPTransport(uds=helper.LISTEN), base_url="http://helper") as c:
            for method in ("PUT", "DELETE", "PATCH"):
                self.assertEqual(c.request(method, "/containers").status_code, 501, method)
            for path in ("/containers", "/containers/web/stop", "/build/prune", "/images/prune", "/volumes/prune"):
                self.assertEqual(c.post(path, json={}).status_code, 404, path)
            self.assertEqual(c.get("/cleanup").json(), {"cleanup": False, "logs": False})
            days = {"images": 1, "build-cache": 1, "logs": 1}
            self.assertEqual(c.post("/cleanup/preview", json={"days": days}).status_code, 403)
            self.assertEqual(c.post("/cleanup/run", json={"before": {"images": 1}, "ids": ["image x"]}).status_code, 403)
            for path in ("/", "/images/json", "/containers/web/start", "/containers/web/json"):
                self.assertEqual(c.get(path).status_code, 404, path)
        self.assertEqual(FakeDocker.seen, [])
