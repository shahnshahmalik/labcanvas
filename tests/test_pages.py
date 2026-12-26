from app import ai_tools
from .base import AppTest

URL = "http://192.0.2.10:3200/login"


class WebPages(AppTest):
    def setUp(self):
        super().setUp()
        self.sign_in()
        self.type(["page"])
        self.wid = self.add("site", "Site")["id"]

    def type(self, caps):
        ai_tools.run_tool("save_widget_type", {"id": "site", "name": "Site", "code": "x", "capabilities": caps})

    def widget(self):
        return self.http.get("/api/widgets").json()[0]

    def allow(self, url=URL, wid=None):
        return self.http.post(f"/api/widgets/{wid or self.wid}/page", json={"url": url})

    def test_the_address_needs_its_own_approval(self):
        self.assertNotIn("page", self.widget()["grants"])
        self.http.post(f"/api/widgets/{self.wid}/grant")
        self.assertNotIn("page", self.widget()["grants"])
        self.assertEqual(self.allow().json()["grants"]["page"], URL)
        self.http.post(f"/api/widgets/{self.wid}/grant")
        self.assertEqual(self.widget()["grants"]["page"], URL)

    def test_settings_cannot_change_it(self):
        self.allow()
        w = self.widget()
        w["grants"]["page"] = "http://evil.example/"
        w["config"]["props"]["url"] = "http://evil.example/"
        self.http.put(f"/api/widgets/{self.wid}", json=w)
        self.assertEqual(self.widget()["grants"]["page"], URL)

    def test_only_for_widgets_that_ask(self):
        self.assertEqual(self.allow(wid=self.add(x=3)["id"]).status_code, 400)

    def test_approval_covers_only_the_page(self):
        with self.subTest("other permissions stay pending"):
            ai_tools.run_tool("save_widget_type", {"id": "more", "name": "More", "code": "x", "capabilities": ["page", "logs"]})
            ai_tools.run_tool("add_widget", {"type": "more"})
            wid = [w for w in self.http.get("/api/widgets").json() if w["config"]["type"] == "more"][0]["id"]
            w = self.allow(wid=wid).json()
            self.assertEqual((w["grants"]["capabilities"], w["pending"]["capabilities"]), (["page"], ["logs"]))

    def test_bad_addresses(self):
        for url in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,x", "//x.example", "http://", "http://a:b@x.example/",
                    "http://x.example/\u202egnp", "http://x.example/a b", "http://x.example:99999/", "http://x.example/" + "a" * 2000):
            self.assertEqual(self.allow(url).status_code, 400, url)

    def test_undo(self):
        self.allow()
        self.http.post(f"/api/history/{self.http.get('/api/history').json()[0]['id']}/undo")
        self.assertNotIn("page", self.widget()["grants"])

    def test_the_assistant_cannot_approve(self):
        self.assertFalse([t for t in ai_tools.TOOLS if "grant" in str(t.get("name")) or "page" in str(t.get("name"))])

    def test_widget_code_is_always_sandboxed(self):
        csp = self.http.get(f"/frame/{self.wid}").headers["content-security-policy"]
        self.assertTrue(csp.endswith("; sandbox allow-scripts"), csp)
        self.assertIn("frame-src 'none'", csp)
