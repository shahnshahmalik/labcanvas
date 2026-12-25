from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from tests.base import PASSWORD, AppTest, client

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import auth
from app.main import app


class AuthTest(AppTest):
    def test_every_route_needs_a_session(self):
        """Also covers routes added later: they are protected unless is_public() lists them."""
        open_routes = set()
        for path, methods in [(r.path, r.methods) for r in app.routes if isinstance(r, APIRoute)] + \
                [("/docs", {"GET"}), ("/openapi.json", {"GET"})]:
            url = path.replace("{key:path}", "k").replace("{entry_id}", "1")
            url = url.replace("{", "").replace("}", "")
            for m in methods:
                if self.http.request(m, url).status_code != 401:
                    open_routes.add(path)
        self.assertEqual(open_routes, {"/", "/edit/{wid}", "/api/auth/status", "/api/auth/setup", "/api/auth/login",
                                       "/api/auth/password", "/api/auth/logout"})

    def test_page_and_assets_load_without_a_session(self):
        for path in ("/", "/app.js", "/login.js", "/style.css", "/vendor/preact.mjs", "/fonts/fonts.css", "/sw.js"):
            self.assertEqual(self.http.get(path).status_code, 200, path)

    def test_setup_login_logout(self):
        self.assertTrue(self.http.get("/api/auth/status").json()["setup_needed"])
        self.assertEqual(self.http.post("/api/auth/setup", json={"password": "short"}).status_code, 400)
        self.sign_in()
        self.assertEqual(self.http.get("/api/widgets").status_code, 200)
        other = client()
        self.assertEqual(other.post("/api/auth/setup", json={"password": "another one"}).status_code, 409)
        self.assertEqual(other.post("/api/auth/login", json={"password": "wrong"}).status_code, 403)
        self.assertEqual(other.get("/api/widgets").status_code, 401)
        self.assertEqual(other.post("/api/auth/login", json={"password": PASSWORD}).status_code, 200)
        self.assertEqual(other.get("/api/widgets").status_code, 200)
        token = other.cookies[auth.COOKIE]
        other.post("/api/auth/logout")
        other.cookies.set(auth.COOKIE, token)  # a copied cookie is useless after signing out
        self.assertEqual(other.get("/api/widgets").status_code, 401)

    def test_changing_the_password_signs_out_other_devices(self):
        self.sign_in()
        other = client()
        other.post("/api/auth/login", json={"password": PASSWORD})
        r = self.http.post("/api/auth/password", json={"current": "nope", "new": "brand new one"})
        self.assertEqual(r.status_code, 403)
        r = self.http.post("/api/auth/password", json={"current": PASSWORD, "new": "brand new one"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.http.get("/api/widgets").status_code, 200)
        self.assertEqual(other.get("/api/widgets").status_code, 401)

    def test_changes_need_the_header(self):
        self.sign_in()
        cross_site = TestClient(app, cookies={auth.COOKIE: self.http.cookies[auth.COOKIE]})
        self.assertEqual(cross_site.put("/api/theme", json={"id": "paper"}).status_code, 403)
        self.assertEqual(cross_site.get("/api/theme").status_code, 200)

    def guess(self, address, password="wrong guess", http=None):
        return (http or client(address)).post("/api/auth/login", json={"password": password})

    def later(self, seconds):
        return mock.patch("app.auth.time.time", return_value=auth.time.time() + seconds)

    def test_one_address_has_to_wait_longer_and_longer(self):
        self.sign_in()
        codes = [self.guess("198.51.100.7").status_code for _ in range(7)]
        self.assertEqual(codes, [403] * 5 + [429] * 2)
        r = self.guess("198.51.100.7", PASSWORD)  # no answer at all, not even for the right password
        self.assertEqual(r.status_code, 429)
        self.assertGreater(int(r.headers["Retry-After"]), 0)
        self.assertEqual(self.guess("198.51.100.8", PASSWORD).status_code, 200)  # others are not affected
        checked, start = 0, auth.time.time()
        with mock.patch("app.auth.time.time") as now:
            for minute in range(24 * 60):  # a whole day of trying every minute
                now.return_value = start + minute * 60
                try:
                    auth._claim_attempt("198.51.100.7", known=False)
                    checked += 1
                except auth.AuthError:
                    pass
        self.assertLess(checked, 110)

    def test_the_wait_ends(self):
        self.sign_in()
        for _ in range(6):
            self.guess("198.51.100.7")
        with self.later(auth.MAX_WAIT + 1):
            self.assertEqual(self.guess("198.51.100.7", PASSWORD).status_code, 200)

    def test_many_addresses_share_a_limit(self):
        self.sign_in()
        codes = [self.guess(f"10.0.{i // 200}.{i % 200}").status_code for i in range(300)]
        self.assertEqual(codes.count(403), auth.WINDOW_MAX)
        self.assertEqual(set(codes[auth.WINDOW_MAX:]), {429})
        self.assertEqual(self.http.get("/api/widgets").status_code, 200)  # signed-in devices keep working
        self.assertEqual(self.guess("203.0.113.1", PASSWORD).status_code, 429)
        with self.later(auth.WINDOW + 1):
            self.assertEqual(self.guess("203.0.113.1", PASSWORD).status_code, 200)

    def test_an_attack_does_not_lock_out_a_known_device(self):
        self.sign_in()
        self.http.post("/api/auth/logout")
        for i in range(150):
            self.guess(f"10.0.0.{i}")
        for _ in range(6):
            self.guess("192.0.2.1")  # even from the owner's own address (reverse proxy)
        self.assertEqual(self.guess(None, PASSWORD, http=self.http).status_code, 200)

    def test_a_known_device_is_limited_too(self):
        self.sign_in()
        self.http.post("/api/auth/logout")
        codes = [self.guess(None, http=self.http).status_code for _ in range(7)]
        self.assertEqual(codes, [403] * 5 + [429] * 2)

    def test_a_made_up_device_cookie_does_not_help(self):
        self.sign_in()
        codes = []
        for i in range(7):
            c = client("198.51.100.7")
            c.cookies.set(auth.DEVICE_COOKIE, f"made-up-{i}")
            codes.append(self.guess(None, http=c).status_code)
        self.assertEqual(codes, [403] * 5 + [429] * 2)

    def test_guesses_sent_at_the_same_moment_are_all_counted(self):
        self.sign_in()
        with ThreadPoolExecutor(40) as pool:
            codes = list(pool.map(lambda _: self.guess("198.51.100.7").status_code, range(80)))
        self.assertEqual(codes.count(403), auth.FREE_ATTEMPTS)

    def test_ipv6_addresses_of_one_connection_count_as_one(self):
        self.sign_in()
        codes = [self.guess(f"2001:db8:1:2::{i:x}").status_code for i in range(1, 8)]
        self.assertEqual(codes, [403] * 5 + [429] * 2)
        self.assertEqual(self.guess("2001:db8:1:3::1").status_code, 403)

    def test_the_password_form_is_no_way_around_the_limit(self):
        self.sign_in()
        r = client().post("/api/auth/password", json={"current": PASSWORD, "new": "brand new one"})
        self.assertEqual(r.status_code, 401)
        codes = [self.http.post("/api/auth/password", json={"current": "guess", "new": "brand new one"}).status_code
                 for _ in range(7)]
        self.assertEqual(codes, [403] * 5 + [429] * 2)

    def test_easy_passwords_are_refused(self):
        for bad in ("short", "1234567890", "9876543210", "aaaaaaaaaaaa", "P@ssw0rd2026!", "labcanvas123", "password1234",
                    "abcdefghijk", "qwertyuiop", "adminadmin", "2026-12-25!!", "raspberrypi5"):
            self.assertEqual(self.http.post("/api/auth/setup", json={"password": bad}).status_code, 400, bad)
        for good in ("correct horse", "tulip-harbor-92", "xK9#mQ2$vL"):
            auth._check_new(good)

    def test_sessions_expire(self):
        self.sign_in()
        with mock.patch("app.auth.time.time", return_value=auth.time.time() + auth.SESSION_DAYS * 86400 + 60):
            self.assertEqual(self.http.get("/api/widgets").status_code, 401)

    def test_password_from_environment(self):
        with mock.patch.object(auth, "ENV_PASSWORD", "from the environment"):
            auth.init()
            self.assertFalse(self.http.get("/api/auth/status").json()["setup_needed"])
            r = self.http.post("/api/auth/login", json={"password": "from the environment"})
            self.assertEqual(r.status_code, 200)
            auth.init()  # a restart keeps people signed in
            self.assertEqual(self.http.get("/api/widgets").status_code, 200)

    def test_can_be_turned_off(self):
        with mock.patch.object(auth, "ENABLED", False):
            plain = TestClient(app)
            self.assertEqual(plain.get("/api/widgets").status_code, 200)
            self.assertEqual(plain.put("/api/theme", json={"id": "paper"}).status_code, 200)

    def test_nothing_secret_is_stored(self):
        self.sign_in()
        token = self.http.cookies[auth.COOKIE]
        dump = str(self.rows("SELECT * FROM sessions")) + str(self.rows("SELECT * FROM settings"))
        self.assertNotIn(token, dump)
        self.assertNotIn(PASSWORD, dump)
