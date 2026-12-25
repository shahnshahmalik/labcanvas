from tests.base import AppTest, history

from app import ai_tools


class HistoryTest(AppTest):
    def setUp(self):
        super().setUp()
        self.sign_in()

    def entries(self):
        return self.http.get("/api/history").json()

    def undo(self, i=0):
        r = self.http.post(f"/api/history/{self.entries()[i]['id']}/undo")
        self.assertEqual(r.status_code, 200, r.text)

    def titles(self):
        return sorted(w["title"] for w in self.http.get("/api/widgets").json())

    def test_removed_widget_comes_back_with_its_data(self):
        w = self.add("notes", "Notes")
        self.http.put(f"/api/widgets/{w['id']}/storage/text", json={"value": "milk"})
        self.http.delete(f"/api/widgets/{w['id']}")
        self.assertEqual(self.titles(), [])
        self.undo()
        self.assertEqual(self.http.get("/api/widgets").json(), [w])
        self.assertEqual(self.http.get(f"/api/widgets/{w['id']}/storage/text").json(), {"value": "milk"})

    def test_undo_can_be_undone(self):
        self.add(title="A")
        self.undo()
        self.assertEqual(self.titles(), [])
        self.undo()
        self.assertEqual(self.titles(), ["A"])

    def test_go_back_several_steps(self):
        for i, t in enumerate("ABC"):
            self.add(title=t, x=i * 3)
        self.http.put("/api/theme", json={"id": "paper"})
        self.undo(2)  # before B was added
        self.assertEqual(self.titles(), ["A"])
        self.assertNotEqual(self.http.get("/api/theme").json()["id"], "paper")
        self.undo()
        self.assertEqual(self.titles(), ["A", "B", "C"])
        self.assertEqual(self.http.get("/api/theme").json()["id"], "paper")

    def test_layout_changes_join(self):
        w = self.add()
        rect = {k: w[k] for k in ("id", "x", "y", "w", "h")}
        self.http.put("/api/layout?auto=1", json=[{**rect, "y": 1}])  # joins "Added"
        self.assertEqual(len(self.entries()), 1)
        for x in (1, 2, 3):
            self.http.put("/api/layout", json=[{**rect, "x": x}])
        self.assertEqual([e["label"] for e in self.entries()], ["Changed the layout", "Added Clock"])
        self.undo()
        self.assertEqual(self.http.get("/api/widgets").json()[0]["x"], 0)

    def test_one_assistant_request_is_one_entry(self):
        change = ("Add a hello widget", "request-1")
        ai_tools.run_tool("get_dashboard", {}, change=change)
        ai_tools.run_tool("save_widget_type", {"id": "hello", "name": "Hello", "code": "<b>1</b>"}, change=change)
        ai_tools.run_tool("add_widget", {"type": "hello"}, change=change)
        ai_tools.run_tool("save_theme", {"id": "mine", "name": "Mine", "vars": {"--accent": "#ff0000"}}, change=change)
        self.assertEqual([(e["actor"], e["label"]) for e in self.entries()], [("assistant", "Add a hello widget")])
        self.undo()
        self.assertEqual(self.titles(), [])
        self.assertNotIn("hello", [d["id"] for d in self.http.get("/api/widget-defs").json()])
        self.assertNotIn("mine", [t["id"] for t in self.http.get("/api/themes").json()])

    def test_old_widget_code_comes_back_with_a_new_revision(self):
        def save(code, group):
            ai_tools.run_tool("save_widget_type", {"id": "hello", "name": "Hello", "code": code}, change=("x", group))
        save("one", "a")
        save("two", "b")
        self.undo()
        d = self.rows("SELECT code, version FROM widget_defs WHERE id='hello'")[0]
        self.assertEqual(d, {"code": "one", "version": 3})  # open pages only reload when it changes

    def test_undo_never_restores_more_access_than_was_allowed(self):
        ai_tools.run_tool("save_widget_type", {"id": "net", "name": "Net", "code": "x", "hosts": ["a.example.com"]})
        ai_tools.run_tool("add_widget", {"type": "net"})
        wid = self.http.get("/api/widgets").json()[0]["id"]
        self.http.post(f"/api/widgets/{wid}/grant")
        self.undo()
        w = self.http.get("/api/widgets").json()[0]
        self.assertEqual((w["grants"]["hosts"], w["pending"]["hosts"]), ([], ["a.example.com"]))

    def test_secrets_stay_out(self):
        self.http.put("/api/secrets/TOKEN", json={"value": "hunter2hunter2"})
        self.http.put("/api/ai/config", json={"provider": "openai", "api_key": "sk-very-secret"})
        self.add()
        self.assertEqual(len(self.entries()), 1)
        dump = str(self.rows("SELECT * FROM history"))
        self.assertNotIn("hunter2", dump)
        self.assertNotIn("sk-very", dump)
        self.assertNotIn("scrypt", dump)

    def test_clearing_deletes_data_of_removed_widgets(self):
        kept, gone = self.add("notes", "Kept"), self.add("notes", "Gone", x=3)
        for w in (kept, gone):
            self.http.put(f"/api/widgets/{w['id']}/storage/text", json={"value": "x"})
        self.http.delete(f"/api/widgets/{gone['id']}")
        self.assertEqual(len(self.rows("SELECT * FROM widget_storage")), 2)
        self.http.delete("/api/history")
        self.assertEqual(self.entries(), [])
        self.assertEqual([r["wid"] for r in self.rows("SELECT wid FROM widget_storage")], [kept["id"]])

    def test_history_is_limited(self):
        old, history.MAX_ENTRIES = history.MAX_ENTRIES, 3
        try:
            for i in range(5):
                self.http.put("/api/theme", json={"id": ("paper", "ember")[i % 2]})
            self.assertEqual(len(self.entries()), 3)
        finally:
            history.MAX_ENTRIES = old
