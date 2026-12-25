import os
import tempfile

# Before any app import: the app opens its database on import.
_dir = tempfile.TemporaryDirectory()
os.environ["LABCANVAS_DB"] = os.path.join(_dir.name, "test.db")
os.environ["LABCANVAS_HELPER"] = os.path.join(_dir.name, "helper.sock")
os.environ["LABCANVAS_DOCKER_SOCKET"] = os.path.join(_dir.name, "docker.sock")
os.makedirs(os.path.join(_dir.name, "scripts"))
os.environ["LABCANVAS_SCRIPTS"] = os.path.join(_dir.name, "scripts", "app.sock")
for name in ("LABCANVAS_AUTH", "LABCANVAS_PASSWORD"):
    os.environ.pop(name, None)

import unittest  # noqa: E402
from contextlib import closing  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, history, store  # noqa: E402
from app.main import app  # noqa: E402

PASSWORD = "correct horse"
HEADERS = {"X-LabCanvas": "1"}


def client(address="192.0.2.1") -> TestClient:
    return TestClient(app, headers=HEADERS, client=(address, 50000))


class AppTest(unittest.TestCase):
    """Each test starts without a password, with an empty dashboard and no history."""

    def setUp(self):
        auth.reset()
        auth._failures.clear()
        auth._recent.clear()
        with closing(store.db()) as c:
            c.executescript("DELETE FROM widgets; DELETE FROM widget_storage; DELETE FROM history; "
                            "DELETE FROM tasks; DELETE FROM task_runs; DELETE FROM published; "
                            "DELETE FROM widget_defs WHERE source != 'builtin'; DELETE FROM themes WHERE source != 'builtin'; "
                            "DELETE FROM settings WHERE key='theme';")
        self.http = client()

    def sign_in(self):
        self.assertEqual(self.http.post("/api/auth/setup", json={"password": PASSWORD}).status_code, 200)

    def add(self, type_="clock", title="Clock", x=0, y=0):
        r = self.http.post("/api/widgets", json={"title": title, "x": x, "y": y, "w": 3, "h": 2,
                                                 "config": {"type": type_, "props": {}}})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def rows(self, sql, *args):
        with closing(store.db()) as c:
            return [dict(r) for r in c.execute(sql, args)]


__all__ = ["AppTest", "PASSWORD", "HEADERS", "client", "history"]
