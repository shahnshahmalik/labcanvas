import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from tests.base import AppTest

from app import ai_tools, cleanup, helper
from app.store import StoreError

NOW = time.time()
DAY = 86400


def iso(days_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(time.time() - days_ago * DAY))


def image(name, tags, days_ago=100, digest=True, **extra):
    return {"Id": f"sha256:{name}", "RepoTags": tags, "RepoDigests": ["x@sha256:1"] if digest else [],
            "Created": int(NOW - days_ago * DAY), "Size": 100_000_000, **extra}


class FakeDocker(BaseHTTPRequestHandler):
    """Remembers every request, and refuses anything cleanup shouldn't send."""
    images: list[dict] = []
    inspect: dict[str, dict] = {}
    cache: list[dict] = []
    changes: list[str] = []
    refuse: set[str] = set()

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/containers/json":
            assert "all=1" in url.query  # stopped containers count too
            return self.send([{"ImageID": "sha256:used", "Image": "app:1"}, {"ImageID": "sha256:gone", "Image": "byname:latest"}])
        if url.path == "/images/json":
            return self.send(self.images)
        if url.path == "/system/df":
            return self.send({"BuildCacheUsage": {"Items": self.cache}})
        if url.path.startswith("/images/"):
            return self.send(self.inspect.get(unquote(url.path.split("/")[2]), {}))
        self.send({}, 404)

    def do_DELETE(self):
        self.changes.append("DELETE " + unquote(self.path))
        name = unquote(self.path.removeprefix("/images/"))
        self.send([], 409 if name in self.refuse else 200)

    def do_POST(self):
        self.changes.append("POST " + unquote(self.path))
        self.send({"SpaceReclaimed": 5_000_000_000})

    def send(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    address_string = helper.Handler.address_string
    log_message = helper.Handler.log_message


class CleanupTest(AppTest):
    def setUp(self):
        super().setUp()
        self.sign_in()
        D = FakeDocker
        D.changes, D.refuse, D.inspect, D.images, D.cache = [], set(), {}, [], []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = os.path.join(tmp.name, "log")
        self.outside = os.path.join(tmp.name, "outside")
        os.makedirs(os.path.join(self.logs, "journal", "abc"))
        os.makedirs(self.outside)
        for p in (patch.object(cleanup, "ENABLED", True), patch.object(cleanup, "LOGS", self.logs)):
            p.start()
            self.addCleanup(p.stop)
        for path, handler in ((helper.DOCKER, D), (helper.LISTEN, helper.Handler)):
            server = helper.Server(path, handler)
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
            for f in (lambda path=path: os.unlink(path), server.server_close, server.shutdown):
                self.addCleanup(f)

    def file(self, path, days_ago=100, root=None):
        path = os.path.join(root or self.logs, path)
        with open(path, "w") as f:
            f.write("x" * 5000)
        os.utime(path, (NOW - days_ago * DAY,) * 2)
        return path

    def preview(self, **days):
        r = self.http.post("/api/cleanup/preview", json={"days": {k.replace("_", "-"): v for k, v in days.items()}})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def run_cleanup(self, preview, ids=None):
        r = self.http.post("/api/cleanup/run", json={"before": preview["before"], "ids": ids or [i["id"] for i in preview["items"]]})
        self.assertEqual(r.status_code, 202, r.text)
        return self.last_run()

    def last_run(self):
        for _ in range(200):
            run = self.http.get("/api/tasks").json()["runs"][0]
            if run["ok"] is not None:
                return run
            time.sleep(0.02)
        self.fail("still running")

    def test_only_safe_images_go(self):
        FakeDocker.images = [
            image("used", ["app:1"]), image("byname", ["byname:latest"]),
            image("old", ["nginx:1.20", "nginx:mainline"]), image("untagged", ["<none>:<none>"]), image("null", None, digest=False),
            image("roll", ["app:rollback-0.4.0"]), image("pre", ["bot:pre-3f2a1c"]), image("both", ["nginx:1", "nginx:backup"]),
            image("new", ["redis:7"], days_ago=2), image("retagged", ["redis:6"]),
            image("local", ["mine:latest"], digest=False),
            image("ctd", ["mine2:latest"], Descriptor={}),  # containerd store before Docker 29: origin unknown
            image("built", ["mine3:latest"], Descriptor={}), image("pulled", ["alpine:latest"], Descriptor={}),
        ]
        FakeDocker.inspect = {"sha256:retagged": {"Metadata": {"LastTagTime": iso(1)}},
                              "sha256:old": {"Metadata": {"LastTagTime": "0001-01-01T00:00:00Z"}},
                              "sha256:built": {"Identity": {"Build": [{}]}}, "sha256:pulled": {"Identity": {"Pull": [{}]}}}
        p = self.preview(images=30)
        self.assertEqual([i["id"] for i in p["items"]], ["image sha256:" + x for x in ("old", "untagged", "null", "pulled")])
        self.assertEqual({k["label"] for k in p["kept"]}, {
            "app:rollback-0.4.0", "bot:pre-3f2a1c", "nginx:1, nginx:backup", "redis:7", "redis:6", "mine:latest", "mine2:latest", "mine3:latest"})
        self.assertEqual(FakeDocker.changes, [])
        # Asking for the others doesn't help: the helper checks again.
        run = self.run_cleanup(p, ["image sha256:" + i["Id"][7:] for i in FakeDocker.images])
        self.assertEqual(run["ok"], True)
        self.assertEqual(FakeDocker.changes, ["DELETE /images/nginx:1.20", "DELETE /images/nginx:mainline",
                                              "DELETE /images/sha256:untagged", "DELETE /images/sha256:null", "DELETE /images/alpine:latest"])

    def test_only_what_was_in_the_preview(self):
        FakeDocker.images = [image("a", ["a:1"]), image("b", ["b:1"])]
        p = self.preview(images=30)
        FakeDocker.images = [image("a", ["a:1"]), image("b", ["b:rollback"]), image("c", ["c:1"])]
        run = self.run_cleanup(p)
        self.assertEqual(FakeDocker.changes, ["DELETE /images/a:1"])
        self.assertEqual([x["label"] for x in run["detail"]["done"]], ["a:1"])

    def test_one_failure_does_not_stop_the_rest(self):
        FakeDocker.images = [image("a", ["a:1"]), image("b", ["b:1"])]
        FakeDocker.refuse = {"a:1"}
        run = self.run_cleanup(self.preview(images=30))
        self.assertEqual((run["ok"], run["detail"]["count"], len(run["detail"]["failed"])), (False, 1, 1))
        self.assertIn("1 step failed", run["summary"])

    def test_build_cache(self):
        FakeDocker.cache = [
            {"ID": "1", "Size": 4_000_000_000, "LastUsedAt": iso(20)}, {"ID": "2", "Size": 7, "Shared": True, "LastUsedAt": iso(20)},
            {"ID": "3", "Size": 9, "InUse": True, "LastUsedAt": iso(20)}, {"ID": "4", "Size": 9, "LastUsedAt": iso(1.5)}]
        p = self.preview(build_cache=7)
        self.assertEqual([(i["label"], i["size"]) for i in p["items"]], [("Docker build cache (2 entries)", 4_000_000_000)])
        run = self.run_cleanup(p)
        self.assertEqual(run["summary"], "Freed about 5.0 GB")
        [change] = FakeDocker.changes
        url = urlsplit(change.removeprefix("POST "))
        self.assertEqual(url.path, "/build/prune")
        [until] = json.loads(parse_qs(url.query)["filters"][0])["until"]
        self.assertTrue(7 * DAY <= int(until[:-1]) <= 7 * DAY + 10, until)

    def test_logs(self):
        gone = [self.file(n) for n in ("syslog.1", "syslog.2.gz", "app-20250101", "app.log-20250101.gz", "journal/abc/system@0-1.journal")]
        stay = [self.file(n) for n in ("syslog", "app.log", "notes.txt", "data.db", "log.192.168.1.20", "release-1.2", "journal/abc/system.journal")]
        stay += [self.file("fresh"), self.file("fresh.1", days_ago=3), self.file("other.1", root=self.outside)]
        stay.append(self.file("link"))
        os.symlink(os.path.join(self.outside, "other.1"), os.path.join(self.logs, "link.1"))
        os.symlink(self.outside, os.path.join(self.logs, "folder"))
        p = self.preview(logs=30)
        self.assertEqual({i["label"] for i in p["items"]}, {os.path.relpath(g, self.logs) for g in gone})
        self.run_cleanup(p, [i["id"] for i in p["items"]] + ["log syslog", "log ../outside/other.1", "log folder/other.1", "log link.1"])
        self.assertEqual([x for x in gone if os.path.exists(x)], [])
        self.assertEqual([x for x in stay if not os.path.exists(x)], [])
        self.assertTrue(os.path.islink(os.path.join(self.logs, "link.1")))

    def test_bad_requests(self):
        self.file("a.gz", days_ago=0.5)
        for days in ({}, {"volumes": 30}, {"images": 0}, {"images": "30"}, {"images": True}, {"logs": -1}):
            self.assertEqual(self.http.post("/api/cleanup/preview", json={"days": days}).status_code, 400, days)
        # The one-day minimum also holds for a request that skips the preview.
        self.assertFalse(self.run_cleanup({"before": {"logs": time.time()}}, ["log a.gz"])["ok"])
        self.assertFalse(self.run_cleanup({"before": {"volumes": 1}}, ["x"])["ok"])
        self.assertTrue(os.path.exists(os.path.join(self.logs, "a.gz")))

    def test_the_assistant_only_gets_totals(self):
        self.file("private-name.gz")
        text, changed, summary = ai_tools.run_tool("preview_cleanup", {"days": {"logs": 30}})
        self.assertNotIn("private-name", text + summary)
        self.assertEqual((json.loads(text)["would_free"]["logs"]["items"], changed), (1, False))
        for name in ("run_cleanup", "switch_task", "enable_task"):
            with self.assertRaises(StoreError):
                ai_tools.run_tool(name, {})
        self.assertFalse([t["name"] for t in ai_tools.TOOLS if "run" in t["name"] or "switch" in t["name"]])
