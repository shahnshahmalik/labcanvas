import json
import time
from contextlib import closing
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.base import AppTest

from app import ai_tools, cron, store, tasks
from app.store import StoreError

BERLIN = ZoneInfo("Europe/Berlin")


def at(*args, fold=0) -> float:
    return datetime(*args, tzinfo=BERLIN, fold=fold).timestamp()


class CronTest(AppTest):
    def next(self, expr, *after):
        t = cron.next_run(expr, "Europe/Berlin", at(*after))
        return t and datetime.fromtimestamp(t, BERLIN).strftime("%Y-%m-%d %H:%M")

    def test_next_run(self):
        for expr, after, want in (
            ("0 4 * * *", (2026, 1, 1, 4, 0), "2026-01-02 04:00"),
            ("0 4 * * sun", (2026, 1, 1), "2026-01-04 04:00"),
            ("0 4 * * 7", (2026, 1, 1), "2026-01-04 04:00"),
            ("*/20 9-10 * * 1-5", (2026, 1, 2, 10, 40), "2026-01-05 09:00"),
            ("0 0 13 * 5", (2026, 1, 1), "2026-01-02 00:00"),  # day or weekday
            ("30 1 29 2 *", (2026, 1, 1), "2028-02-29 01:30"),
            ("0 0 30 2 *", (2026, 1, 1), None),
            ("30 2 * * *", (2026, 3, 28, 12), "2026-03-30 02:30"),  # 02:30 doesn't exist on the 29th
        ):
            self.assertEqual(self.next(expr, *after), want, expr)

    def test_due(self):
        self.assertTrue(cron.due("30 2 * * *", "Europe/Berlin", at(2026, 10, 25, 2, 30)))
        self.assertFalse(cron.due("30 2 * * *", "Europe/Berlin", at(2026, 10, 25, 2, 30, fold=1)))  # only once
        self.assertTrue(cron.due("30 * * * *", "Europe/Berlin", at(2026, 10, 25, 2, 30, fold=1)))
        self.assertFalse(cron.due("30 2 * * *", "UTC", at(2026, 1, 1, 2, 30)))

    def test_bad_schedules(self):
        for expr in ("", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "*/0 * * * *", "5-1 * * * *", "a * * * *", "* * * * 8", "@daily", "1;2 * * * *"):
            with self.assertRaises(StoreError, msg=expr):
                cron.parse(expr)
        cron.zone("Asia/Calcutta")  # an old name that browsers still use
        for tz in ("Mars/Base", "../etc/passwd", "", None):
            with self.assertRaises(StoreError):
                cron.zone(tz)

    def test_words(self):
        for expr, want in (("5 4 * * *", "Every day at 04:05"), ("0 4 * * 0", "Every Sunday at 04:00"),
                           ("0 4 1 * *", "Every month on day 1 at 04:00"), ("*/5 * * * *", "Every 5 minutes"),
                           ("0 4 1 * 1", "Schedule 0 4 1 * 1")):
            self.assertEqual(cron.describe(expr), want)


CLEAN = {"title": "Weekly", "kind": "cleanup", "spec": {"days": {"build-cache": 7}}, "schedule": "0 4 * * 0", "tz": "UTC"}
CALL = {"title": "Ping", "kind": "request", "schedule": "* * * * *", "tz": "UTC",
        "spec": {"method": "POST", "url": "https://hooks.example.com/x?k={{secret.HOOK}}", "headers": {}, "body": "hi"}}


class TasksTest(AppTest):
    def setUp(self):
        super().setUp()
        self.sign_in()
        self.asked = []

        async def fake(req, grants, secrets):
            self.asked.append((req, grants, secrets))
            return {"status": 204, "headers": {}, "body": ""}
        p = patch.object(tasks, "proxy_request", fake)
        p.start()
        self.addCleanup(p.stop)

    def create(self, body):
        r = self.http.post("/api/tasks", json=body)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def state(self):
        return self.http.get("/api/tasks").json()

    def turn_on(self, t):
        r = self.http.post(f"/api/tasks/{t['id']}/switch", json={"on": True, "version": t["version"]})
        self.assertEqual(r.status_code, 204, r.text)

    def tick(self):
        tasks.queue_due(int(time.time() // 60))
        while not tasks._queue.empty():
            tasks.run_next()

    def test_runs_only_when_turned_on(self):
        with closing(store.db()) as c:
            c.execute("INSERT OR REPLACE INTO secrets VALUES ('HOOK','s3cret-value'), ('OTHER','no')")
            c.commit()
        t = self.create(CALL)
        self.assertFalse(t["on"])
        self.tick()
        self.assertEqual(self.http.post(f"/api/tasks/{t['id']}/run").status_code, 400)
        self.assertEqual(self.asked, [])
        self.turn_on(t)
        self.assertGreater(self.state()["tasks"][0]["next"], time.time())
        self.tick()
        [(_, grants, secrets)] = self.asked
        self.assertEqual((grants, secrets), ({"hosts": ["hooks.example.com"], "secrets": ["HOOK"]}, {"HOOK": "s3cret-value"}))
        state = self.http.get("/api/tasks")
        self.assertEqual((state.json()["runs"][0]["ok"], state.json()["runs"][0]["summary"]), (True, "hooks.example.com answered 204"))
        self.assertNotIn("s3cret-value", state.text)

    def test_a_change_turns_it_off(self):
        t = self.create(CLEAN)
        self.turn_on(t)
        url = f"/api/tasks/{t['id']}"
        self.assertTrue(self.http.put(url, json={**CLEAN, "title": "New name"}).json()["on"])
        for change in ({"schedule": "0 5 * * 0"}, {"tz": "Asia/Tokyo"}, {"spec": {"days": {"images": 1}}}):
            self.assertFalse(self.http.put(url, json={**CLEAN, **change}).json()["on"], change)
            self.assertFalse(self.http.put(url, json=CLEAN).json()["on"], "changing it back must not turn it on")
            self.turn_on(t)

    def test_turning_on_needs_the_version_you_saw(self):
        t = self.create(CLEAN)
        self.http.put(f"/api/tasks/{t['id']}", json={**CLEAN, "spec": {"days": {"images": 1}}})
        for version in (t["version"], None, ""):
            r = self.http.post(f"/api/tasks/{t['id']}/switch", json={"on": True, "version": version})
            self.assertEqual(r.status_code, 400)
        self.assertFalse(self.state()["tasks"][0]["on"])

    def test_the_assistant_cannot_turn_on(self):
        text, _, _ = ai_tools.run_tool("save_task", {**CLEAN, "on": True, "approved": "x"}, timezone="Europe/Berlin")
        saved = json.loads(text)
        self.assertEqual((saved["on"], saved["timezone"]), (False, "Europe/Berlin"))
        t = self.state()["tasks"][0]
        self.turn_on(t)
        ai_tools.run_tool("save_task", {**CLEAN, "id": t["id"], "spec": {"days": {"images": 1, "logs": 1}}})
        self.assertFalse(self.state()["tasks"][0]["on"])
        ai_tools.run_tool("delete_task", {"id": t["id"]})
        self.assertEqual(self.state()["tasks"], [])

    def test_undo(self):
        t = self.create(CLEAN)
        self.turn_on(t)
        self.http.delete(f"/api/tasks/{t['id']}")
        self.http.post(f"/api/history/{self.http.get('/api/history').json()[0]['id']}/undo")
        [back] = self.state()["tasks"]
        self.assertEqual((back["id"], back["on"]), (t["id"], True))

    def test_turned_off_while_waiting(self):
        t = self.create(CALL)
        self.turn_on(t)
        minute = int(time.time() // 60)
        tasks.queue_due(minute)
        tasks.queue_due(minute + 1)
        self.assertEqual(tasks._queue.qsize(), 1)  # not lined up twice
        self.http.post(f"/api/tasks/{t['id']}/switch", json={"on": False})
        tasks.run_next()
        self.assertEqual((self.asked, self.state()["runs"]), ([], []))

    def test_without_the_helper(self):
        t = self.create({**CLEAN, "schedule": "* * * * *"})
        self.turn_on(t)
        self.assertEqual(self.state()["cleanup"]["state"], "no-helper")
        self.tick()
        run = self.state()["runs"][0]
        self.assertEqual(run["ok"], False)
        self.assertIn("helper", run["summary"])

    def test_bad_tasks(self):
        for bad in ({"kind": "shell"}, {"title": " "}, {"schedule": "0 0 30 2 *"}, {"tz": "Nowhere"}, {"spec": {"days": {"volumes": 1}}},
                    {"spec": {}}, {"spec": {"days": {"logs": 0}}}):
            self.assertEqual(self.http.post("/api/tasks", json={**CLEAN, **bad}).status_code, 400, bad)
        for url in ("ftp://x.com", "https://", "https://{{secret.HOST}}/x", "https://u:p@x.com", "javascript:alert(1)", "http://x:99999999/"):
            self.assertEqual(self.http.post("/api/tasks", json={**CALL, "spec": {"url": url}}).status_code, 400, url)
        self.assertEqual(self.state()["tasks"], [])
