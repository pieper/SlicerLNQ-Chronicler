#!/usr/bin/env python3
"""Unit tests for lnq-auth: password sign-in, invite links, lock-outs, and Google against fake_google
(no network, no Caddy, no CouchDB).

  python3 ops/lnq-auth/test_lnq_auth.py -v
"""
import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fake_google  # noqa: E402
import lnq_auth  # noqa: E402

CLIENT_ID, CLIENT_SECRET = "test-client.apps.example", "test-secret"
COUCH_SECRET = "c" * 40


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def http(url, headers=None, method="GET", body=None):
    """-> (status, headers, body) without following redirects."""
    req = urllib.request.Request(url, headers=headers or {}, method=method, data=body)
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


class AuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.fg = fake_google.FakeGoogle(CLIENT_ID, CLIENT_SECRET, ["idris@example.test"])
        cls.fgs = fake_google.start(cls.fg)
        fg_url = f"http://127.0.0.1:{cls.fgs.server_address[1]}"
        cls.users_path = os.path.join(cls.tmp, "users.json")
        cls.write_users([
            {"email": "Idris@Example.test", "user": "idris", "name": "Tagwa Idris",
             "roles": ["lnq-annotator", "lnq-dev-annotator", "_admin"]},          # _admin must be dropped
            {"email": "viewer@example.test", "user": "pieper", "roles": ["lnq-viewer", "lnq-dev-annotator"]},
            {"email": "devonly@example.test", "user": "devonly", "roles": ["lnq-dev-annotator"]},
        ])
        conf = {
            "listen": "127.0.0.1:0", "public_url": "http://127.0.0.1:9", "cookie_secure": False,
            "google": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                       "authorization_endpoint": fg_url + "/authorize", "token_endpoint": fg_url + "/token"},
            "cookie_secret": "k" * 48, "couch_proxy_secret": COUCH_SECRET, "users_file": cls.users_path,
            "session_days": 7, "password_file": os.path.join(cls.tmp, "state", "passwords.json"), "pbkdf2_iterations": 1000,
            "apps": {"/annotate/": {"db": "lnq", "title": "LNQ Annotate", "read_roles": ["lnq-annotator", "lnq-viewer"],
                                    "write_roles": ["lnq-annotator"]},
                     "/annotate-dev/": {"db": "lnq-dev", "title": "LNQ Annotate (practice)",
                                        "read_roles": ["lnq-dev-annotator", "lnq-dev-viewer"], "write_roles": ["lnq-dev-annotator"]}},
        }
        cls.conf_path = cpath = os.path.join(cls.tmp, "conf.json")
        with open(cpath, "w") as f:
            json.dump(conf, f)
        cfg = lnq_auth.Config(cpath)
        cls.srv, cls.auth = lnq_auth.serve(cfg)
        port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{port}"
        cfg.public_url = cls.base                 # redirect_uri must point back at us
        cfg.origin = cls.base
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.fgs.shutdown()

    @classmethod
    def write_users(cls, users):
        with open(cls.users_path, "w") as f:
            json.dump({"users": users}, f)
        st = os.stat(cls.users_path)                # make sure mtime moves even within one tick
        os.utime(cls.users_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    def setUp(self):
        self.fg.overrides = {}
        self.auth.throttle.fails.clear()

    # helpers ---------------------------------------------------------------------
    def login(self, email="idris@example.test", next_path="/annotate/lnq-annotate-worklist.html", popup=False):
        q = {"next": next_path}
        if popup:
            q["popup"] = "1"
        s, h, _ = http(f"{self.base}/auth/login/google?{urllib.parse.urlencode(q)}")
        self.assertEqual(s, 302)
        authz = h["Location"]
        s, h, _ = http(authz + "&" + urllib.parse.urlencode({"as": email}))
        self.assertEqual(s, 302, "fake google should redirect back")
        s, h, body = http(h["Location"])
        return s, h, body

    def cookie_of(self, h):
        sc = h.get("Set-Cookie", "")
        return sc.split(";")[0]

    def check(self, cookie, uri, method="GET", extra=None):
        hdr = {"X-Forwarded-Method": method, "X-Forwarded-Uri": uri, "Sec-Fetch-Mode": "cors"}
        if cookie:
            hdr["Cookie"] = cookie
        hdr.update(extra or {})
        return http(f"{self.base}/auth/check", hdr)

    # tests -----------------------------------------------------------------------
    def test_anonymous(self):
        s, _, body = self.check(None, "/annotate/couch/_all_docs")
        self.assertEqual(s, 401)
        self.assertEqual(json.loads(body)["error"], "unauthorized")
        s, h, _ = http(f"{self.base}/auth/check", {"X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/annotate/x.html",
                                                    "Sec-Fetch-Mode": "navigate"})
        self.assertEqual(s, 302)
        self.assertTrue(h["Location"].startswith("/auth/login?next=%2Fannotate%2Fx.html"))
        s, _, _ = http(f"{self.base}/auth/me")
        self.assertEqual(s, 401)

    def test_login_and_headers(self):
        s, h, _ = self.login()
        self.assertEqual(s, 302)
        self.assertEqual(h["Location"], "/annotate/lnq-annotate-worklist.html")
        sc = h["Set-Cookie"]
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Lax", sc)
        c = self.cookie_of(h)
        s, h, _ = self.check(c, "/annotate/couch/annotation%3Alnqweb.x.MED_LYMPH_001.v001")
        self.assertEqual(s, 200)
        self.assertEqual(h["X-Auth-CouchDB-UserName"], "idris")
        roles = h["X-Auth-CouchDB-Roles"].split(",")
        self.assertNotIn("_admin", roles)
        self.assertIn("lnq-annotator", roles)
        want = hmac.new(COUCH_SECRET.encode(), b"idris", hashlib.sha256).hexdigest()
        self.assertEqual(h["X-Auth-CouchDB-Token"], want)
        s, _, body = http(f"{self.base}/auth/me?for=/annotate/lnq-annotate.html", {"Cookie": c})
        me = json.loads(body)
        self.assertEqual((me["user"], me["app"]["db"], me["app"]["can_write"]), ("idris", "lnq", True))

    def test_write_rules(self):
        _, h, _ = self.login()
        ann = self.cookie_of(h)
        _, h, _ = self.login("viewer@example.test")
        view = self.cookie_of(h)
        doc = "/annotate/couch/annotation%3Alnqweb.x.MED_LYMPH_001.v001"
        self.assertEqual(self.check(ann, doc, "PUT", {"Sec-Fetch-Site": "same-origin"})[0], 200)
        self.assertEqual(self.check(view, doc, "PUT", {"Sec-Fetch-Site": "same-origin"})[0], 403)
        self.assertEqual(self.check(view, doc, "GET")[0], 200)
        # the viewer is an annotator in the practice app
        self.assertEqual(self.check(view, doc.replace("/annotate/", "/annotate-dev/"), "PUT")[0], 200)
        self.assertEqual(self.check(ann, doc, "PUT", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.check(ann, doc, "PUT", {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.check(ann, "/annotate/config.json", "PUT")[0], 403)    # only couch/ is writable

    def test_couch_path_policy(self):
        _, h, _ = self.login()
        c = self.cookie_of(h)
        ok = ["/annotate/couch/_all_docs?include_docs=true", "/annotate/couch/blob%3Aabc/MED_LYMPH_001_x.seg.nrrd",
              "/annotate/couch/annotation%3Alnqweb.a.b.v001"]
        bad = ["/annotate/couch/_changes", "/annotate/couch/_design/lnq", "/annotate/couch/_bulk_docs",
               "/annotate/couch/_find", "/annotate/couch/a/b/c", "/annotate/couch/../_users",
               "/annotate/couch/%2e%2e/_users", "/annotate/couch/_local/x", "/annotate/couch/"]
        for u in ok:
            self.assertEqual(self.check(c, u)[0], 200, u)
        for u in bad:
            self.assertEqual(self.check(c, u)[0], 403, u)

    def test_app_scoping(self):
        _, h, _ = self.login("devonly@example.test", next_path="/annotate-dev/")
        c = self.cookie_of(h)
        self.assertEqual(self.check(c, "/annotate-dev/lnq-annotate.html")[0], 200)
        self.assertEqual(self.check(c, "/annotate/lnq-annotate.html")[0], 403)
        self.assertEqual(self.check(c, "/somewhere-else/")[0], 403)

    def test_tampered_and_expired(self):
        _, h, _ = self.login()
        c = self.cookie_of(h)
        name, val = c.split("=", 1)
        v, body, sig = val.split(".")
        forged = lnq_auth.b64u(json.dumps({"u": "pieper", "m": "google", "pv": "viewer@example.test", "iat": 0, "exp": 9999999999}).encode())
        self.assertEqual(self.check(f"{name}={v}.{forged}.{sig}", "/annotate/x")[0], 401)
        self.assertEqual(self.check(f"{name}={val}x", "/annotate/x")[0], 401)
        self.assertEqual(self.check(f"{name}=v1.{body}.{sig}", "/annotate/x")[0], 401)       # old cookie format
        old = self.auth.cfg.session_s
        try:
            self.auth.cfg.session_s = -10
            _, h, _ = self.login()
            self.assertEqual(self.check(self.cookie_of(h), "/annotate/x")[0], 401)
        finally:
            self.auth.cfg.session_s = old

    def test_unknown_account(self):
        s, h, body = self.login("stranger@example.test")
        self.assertEqual(s, 403)
        self.assertNotIn("Set-Cookie", h)
        self.assertIn(b"not enabled", body)

    def test_bad_tokens(self):
        for over, why in [({"aud": "someone-else"}, "not issued for this site"), ({"iss": "https://evil"}, "unexpected issuer"),
                          ({"email_verified": False}, "unverified"), ({"nonce": "replayed"}, "does not match"),
                          ({"exp": 1}, "expired")]:
            self.fg.overrides = over
            s, h, body = self.login()
            self.assertEqual(s, 400, over)
            self.assertNotIn("Set-Cookie", h)
            self.assertIn(why.encode(), body, over)

    def test_state_single_use(self):
        s, h, _ = http(f"{self.base}/auth/login/google?next=/annotate/")
        s, h, _ = http(h["Location"] + "&as=idris%40example.test")
        cb = h["Location"]
        self.assertEqual(http(cb)[0], 302)
        self.assertEqual(http(cb)[0], 400)            # replaying the callback fails

    def test_open_redirect(self):
        for n in ["//evil.example/x", "https://evil.example/", "\\\\evil", "/ok\r\nSet-Cookie: x=y"]:
            s, h, _ = self.login(next_path=n)
            self.assertEqual(s, 302)
            self.assertEqual(h["Location"], "/auth/", n)

    def test_popup(self):
        s, h, body = self.login(popup=True)
        self.assertEqual(s, 200)
        self.assertIn("Set-Cookie", h)
        self.assertIn(b"postMessage", body)
        self.assertIn(b'"lnqAuth": "ok"', body)

    def test_allowlist_reload(self):
        _, h, _ = self.login("devonly@example.test", next_path="/annotate-dev/")
        c = self.cookie_of(h)
        self.assertEqual(self.check(c, "/annotate-dev/x")[0], 200)
        with open(self.users_path) as f:
            users = json.load(f)["users"]
        try:
            self.write_users([u for u in users if u["user"] != "devonly"])
            self.assertEqual(self.check(c, "/annotate-dev/x")[0], 401)       # removed: session no longer maps
        finally:
            self.write_users(users)
        self.assertEqual(self.check(c, "/annotate-dev/x")[0], 200)

    def test_index_and_logout(self):
        _, h, _ = self.login()
        c = self.cookie_of(h)
        s, _, body = http(f"{self.base}/auth/", {"Cookie": c})
        self.assertIn(b"Tagwa Idris", body)
        self.assertIn(b"LNQ Annotate", body)
        s, h, _ = http(f"{self.base}/auth/logout?next=/auth/", {"Cookie": c})
        self.assertEqual(s, 302)
        self.assertIn("Max-Age=0", h["Set-Cookie"])

    def test_google_email_change_ends_session(self):
        _, h, _ = self.login("devonly@example.test", next_path="/annotate-dev/")
        c = self.cookie_of(h)
        with open(self.users_path) as f:
            users = json.load(f)["users"]
        try:
            self.write_users([dict(u, email="other@example.test") if u["user"] == "devonly" else u for u in users])
            self.assertEqual(self.check(c, "/annotate-dev/x")[0], 401)
        finally:
            self.write_users(users)

    # passwords -------------------------------------------------------------------
    PW = "correct horse battery"

    def post(self, path, fields, extra=None):
        hdr = {"Content-Type": "application/x-www-form-urlencoded", "Origin": self.base, "Sec-Fetch-Site": "same-origin"}
        hdr.update(extra or {})
        return http(f"{self.base}{path}", hdr, "POST", urllib.parse.urlencode(fields).encode())

    def pw_login(self, user="idris", pw=None, ip=None, **kw):
        fields = {"user": user, "password": self.PW if pw is None else pw, "next": kw.get("next", "/annotate/"),
                  "popup": "1" if kw.get("popup") else ""}
        return self.post("/auth/login", fields, {"X-Forwarded-For": ip} if ip else None)

    def set_pw(self, user="idris", pw=None):
        return self.auth.passwords.set(user, self.PW if pw is None else pw)

    def test_login_page(self):
        s, h, body = http(f"{self.base}/auth/login?next=/annotate/")
        self.assertEqual(s, 200)
        self.assertIn(b"name=password", body)
        self.assertIn(b"/auth/login/google", body)             # Google is configured here: offered as well
        self.assertIn(b"value='/annotate/'", body)
        self.assertEqual(h["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
        self.assertEqual(h["Referrer-Policy"], "same-origin")      # no-referrer makes browsers post Origin: null
        s, _, body = http(f"{self.base}/auth/login?next=//evil.example/")
        self.assertIn(b"value='/auth/'", body)                  # next is sanitized in the form too

    def test_invite_flow(self):
        self.auth.passwords.remove("idris")
        link = self.auth.make_invite("idris")
        path = link[len(self.auth.cfg.public_url):]
        token = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)["t"][0]
        for _ in range(2):                                      # opening it (mail scanners do) changes nothing
            s, _, body = http(f"{self.base}{path}")
            self.assertEqual(s, 200)
            self.assertIn(b"Tagwa Idris", body)
            self.assertIn(b"<b>idris</b>", body)
        for pw, pw2, why in [("short one", "short one", b"at least 12"), (self.PW, self.PW + "x", b"not the same"),
                             ("idris is my name", "idris is my name", b"your name"), ("aaaaaaaaaaaaaaa", "aaaaaaaaaaaaaaa", b"different")]:
            s, h, body = self.post("/auth/invite", {"t": token, "password": pw, "password2": pw2})
            self.assertEqual(s, 400, why)
            self.assertIn(why, body)
            self.assertNotIn("Set-Cookie", h)
        self.assertIsNone(self.auth.passwords.record("idris"))
        s, h, _ = self.post("/auth/invite", {"t": token, "password": self.PW, "password2": self.PW})
        self.assertEqual(s, 303)
        self.assertEqual(h["Location"], "/auth/")
        c = self.cookie_of(h)
        s, h, _ = self.check(c, "/annotate/couch/annotation%3Alnqweb.x.MED_LYMPH_001.v001")
        self.assertEqual((s, h["X-Auth-CouchDB-UserName"]), (200, "idris"))
        me = json.loads(http(f"{self.base}/auth/me", {"Cookie": c})[2])
        self.assertEqual(me["signed_in_with"], "password")
        rec = self.auth.passwords.record("idris")
        self.assertTrue(rec["hash"].startswith("pbkdf2_sha256$1000$"))
        self.assertNotIn(self.PW, open(self.auth.cfg.password_file).read())
        self.assertEqual(os.stat(self.auth.cfg.password_file).st_mode & 0o777, 0o600)
        # used: the same link (and any older one) no longer works; a newer one does (password reset)
        s, h, body = self.post("/auth/invite", {"t": token, "password": "another fine password", "password2": "another fine password"})
        self.assertEqual(s, 400)
        self.assertIn(b"already been used", body)
        self.assertIn(b"already been used", http(f"{self.base}{path}")[2])
        time.sleep(0.01)
        token2 = urllib.parse.parse_qs(urllib.parse.urlsplit(self.auth.make_invite("idris")).query)["t"][0]
        s, h, _ = self.post("/auth/invite", {"t": token2, "password": "another fine password", "password2": "another fine password"})
        self.assertEqual(s, 303)
        self.assertEqual(self.check(c, "/annotate/x")[0], 401)       # the session from the old password ended

    def test_invite_bad_links(self):
        link = self.auth.make_invite("idris")
        token = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)["t"][0]
        body, sig = token.split(".")
        forged = lnq_auth.b64u(json.dumps({"u": "pieper", "iat": time.time(), "exp": time.time() + 999}).encode())
        for t, why in [(token[:-2], b"not valid"), (f"{forged}.{sig}", b"not valid"), ("", b"not valid")]:
            s, _, page_ = http(f"{self.base}/auth/invite?t={urllib.parse.quote(t)}")
            self.assertEqual(s, 400)
            self.assertIn(why, page_)
        old = self.auth.cfg.invite_s
        try:
            self.auth.cfg.invite_s = -10
            t = urllib.parse.parse_qs(urllib.parse.urlsplit(self.auth.make_invite("idris")).query)["t"][0]
        finally:
            self.auth.cfg.invite_s = old
        self.assertIn(b"expired", http(f"{self.base}/auth/invite?t={t}")[2])
        t = urllib.parse.parse_qs(urllib.parse.urlsplit(self.auth.make_invite("devonly")).query)["t"][0]
        with open(self.users_path) as f:
            users = json.load(f)["users"]
        try:
            self.write_users([u for u in users if u["user"] != "devonly"])
            self.assertIn(b"not enabled", http(f"{self.base}/auth/invite?t={t}")[2])
        finally:
            self.write_users(users)

    def test_password_login(self):
        self.set_pw()
        s, h, _ = self.pw_login()
        self.assertEqual(s, 303)
        self.assertEqual(h["Location"], "/annotate/")
        self.assertIn("HttpOnly", h["Set-Cookie"])
        c = self.cookie_of(h)
        self.assertEqual(self.check(c, "/annotate/couch/_all_docs")[0], 200)
        for user, pw in [("idris", "wrong password here"), ("nobody", self.PW), ("IDRIS", "nope nope nope"), ("pieper", self.PW)]:
            s, h, body = self.pw_login(user, pw)                   # pieper has no password at all
            self.assertEqual(s, 401, user)
            self.assertNotIn("Set-Cookie", h)
            self.assertIn(b"Wrong username or password", body)
        s, h, _ = self.pw_login("  Idris ")                        # typed with capitals / spaces
        self.assertEqual(s, 303)
        s, h, body = self.pw_login(popup=True)
        self.assertEqual(s, 200)
        self.assertIn(b'"lnqAuth": "ok"', body)
        self.assertIn("Set-Cookie", h)

    def test_cross_site_forms_refused(self):
        self.set_pw()
        for extra in [{"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Content-Type": "text/plain"}]:
            s, h, _ = self.post("/auth/login", {"user": "idris", "password": self.PW, "next": "/annotate/"}, extra)
            self.assertEqual(s, 403, extra)
            self.assertNotIn("Set-Cookie", h)
        tok = urllib.parse.parse_qs(urllib.parse.urlsplit(self.auth.make_invite("idris")).query)["t"][0]
        s, _, _ = self.post("/auth/invite", {"t": tok, "password": "evil chosen password", "password2": "evil chosen password"},
                            {"Origin": "https://evil.example"})
        self.assertEqual(s, 403)
        self.assertEqual(self.pw_login()[0], 303)                  # password unchanged
        self.assertEqual(http(f"{self.base}/auth/other", {"Content-Type": "application/x-www-form-urlencoded"}, "POST", b"")[0], 405)

    def test_lockout(self):
        self.set_pw()
        for _ in range(5):
            self.assertEqual(self.pw_login(pw="not the password", ip="198.51.100.7")[0], 401)
        s, h, body = self.pw_login(ip="198.51.100.7")                 # even the right password now waits
        self.assertEqual(s, 429)
        self.assertIn(b"Too many failed attempts", body)
        self.assertNotIn("Set-Cookie", h)
        self.assertEqual(self.pw_login(ip="198.51.100.8")[0], 303)    # from elsewhere she still gets in
        # one address trying many names
        for i in range(20):
            self.pw_login(f"guess{i}", "whatever whatever", ip="203.0.113.9")
        self.assertEqual(self.pw_login(ip="203.0.113.9")[0], 429)
        # an IPv6 /64 counts as one address
        for i in range(20):
            self.pw_login(f"guess{i}", "whatever whatever", ip=f"2001:db8:1:2::{i + 1:x}")
        self.assertEqual(self.pw_login(ip="2001:db8:1:2:ffff::1")[0], 429)
        self.assertEqual(self.pw_login(ip="2001:db8:1:3::1")[0], 303)

    def test_throttle_windows(self):
        t = lnq_auth.Throttle()
        now = 1_000_000.0
        for i in range(5):
            t.failed("idris", "1.2.3.4", True, now + i)
        self.assertGreater(t.wait("idris", "1.2.3.4", True, now + 5), 800)
        self.assertEqual(t.wait("idris", "1.2.3.4", True, now + 901), 0)    # the window slides
        self.assertEqual(t.wait("idris", "5.6.7.8", True, now + 5), 0)
        for i in range(50):
            t.failed("idris", f"10.0.{i}.1", True, now + 10)                # many addresses, one account
        self.assertGreater(t.wait("idris", "10.9.9.9", True, now + 11), 0)
        self.assertEqual(t.wait("pieper", "10.9.9.9", True, now + 11), 0)
        t.failed("nobody", "1.1.1.1", False, now)
        self.assertNotIn(("user", "nobody"), t.fails)                     # no per-account keys for unknown names

    def test_password_change_and_revoke_end_sessions(self):
        self.set_pw()
        c = self.cookie_of(self.pw_login()[1])
        self.assertEqual(self.check(c, "/annotate/x")[0], 200)
        self.set_pw(pw="a brand new passphrase")
        self.assertEqual(self.check(c, "/annotate/x")[0], 401)
        self.assertEqual(self.pw_login()[0], 401)                          # the old password is gone
        c = self.cookie_of(self.pw_login(pw="a brand new passphrase")[1])
        self.assertEqual(self.check(c, "/annotate/x")[0], 200)
        self.assertTrue(self.auth.passwords.remove("idris"))
        self.assertEqual(self.check(c, "/annotate/x")[0], 401)
        self.assertEqual(self.pw_login(pw="a brand new passphrase")[0], 401)

    def test_removed_from_list(self):
        self.set_pw("devonly")
        c = self.cookie_of(self.pw_login("devonly", next="/annotate-dev/")[1])
        self.assertEqual(self.check(c, "/annotate-dev/x")[0], 200)
        with open(self.users_path) as f:
            users = json.load(f)["users"]
        try:
            self.write_users([u for u in users if u["user"] != "devonly"])
            self.assertEqual(self.check(c, "/annotate-dev/x")[0], 401)
            self.assertEqual(self.pw_login("devonly", next="/annotate-dev/")[0], 401)
        finally:
            self.write_users(users)

    def test_cli(self):
        import contextlib
        import io
        os.environ["LNQ_AUTH_CONF"] = self.conf_path
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(lnq_auth.cli(["invite", "pieper"]), 0)
        link = [x for x in out.getvalue().split() if "/auth/invite?t=" in x][0]
        # the CLI signs with the config's secret: the running server accepts the link
        s, _, body = http(self.base + link[link.index("/auth/invite"):])
        self.assertEqual(s, 200)
        self.assertIn(b"<b>pieper</b>", body)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(lnq_auth.cli(["invite", "stranger"]), 1)
            self.assertEqual(lnq_auth.cli(["invite", "a;rm -rf"]), 1)
            self.assertEqual(lnq_auth.cli(["bogus"]), 2)
        self.set_pw("pieper")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lnq_auth.cli(["list"])
            lnq_auth.cli(["revoke", "pieper"])
        self.assertIn("pieper", out.getvalue())
        self.assertIn("password deleted", out.getvalue())
        self.assertIsNone(self.auth.passwords.record("pieper"))

    def test_password_rules(self):
        acct = {"user": "idris", "name": "Tagwa Idris"}
        self.assertEqual(lnq_auth.password_problem("purple tractor lagoon", acct), "")
        for bad in ["short", "x" * 201, "my name is tagwa ok", "IDRIS-1234567890", "abababababababab"]:
            self.assertNotEqual(lnq_auth.password_problem(bad, acct), "", bad)


class PasswordOnlyTest(unittest.TestCase):
    """The production setup without Google: password sign-in only, everything still protected."""

    def test_no_google(self):
        tmp = tempfile.mkdtemp()
        users = os.path.join(tmp, "users.json")
        with open(users, "w") as f:
            json.dump({"users": [{"user": "idris", "name": "Tagwa Idris", "roles": ["lnq-annotator"]}]}, f)
        conf = {"listen": "127.0.0.1:0", "public_url": "http://127.0.0.1:9", "cookie_secure": False, "google": {},
                "cookie_secret": "k" * 48, "couch_proxy_secret": COUCH_SECRET, "users_file": users,
                "password_file": os.path.join(tmp, "state", "passwords.json"), "pbkdf2_iterations": 1000,
                "apps": {"/annotate/": {"db": "lnq", "read_roles": ["lnq-viewer"], "write_roles": ["lnq-annotator"]}}}
        cpath = os.path.join(tmp, "conf.json")
        with open(cpath, "w") as f:
            json.dump(conf, f)
        cfg = lnq_auth.Config(cpath)
        self.assertFalse(cfg.google_ready)
        self.assertEqual(cfg.iterations, 1000)
        srv, auth = lnq_auth.serve(cfg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        cfg.public_url = cfg.origin = base
        try:
            s, _, body = http(f"{base}/auth/login?next=/annotate/")
            self.assertEqual(s, 200)
            self.assertIn(b"name=password", body)
            self.assertNotIn(b"Google", body)
            self.assertEqual(http(f"{base}/auth/login/google?next=/annotate/")[0], 404)
            s, _, _ = http(f"{base}/auth/check", {"X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/annotate/couch/x",
                                                  "Sec-Fetch-Mode": "cors"})
            self.assertEqual(s, 401)
            s, h, _ = http(f"{base}/auth/callback/google?code=x&state=y")
            self.assertNotEqual(s, 200)
            self.assertNotIn("Set-Cookie", h)
            # an invite, then sign in with the password
            tok = urllib.parse.parse_qs(urllib.parse.urlsplit(auth.make_invite("idris")).query)["t"][0]
            form = {"Content-Type": "application/x-www-form-urlencoded", "Origin": base}
            pw = "seven blue herons"
            s, h, _ = http(f"{base}/auth/invite", form, "POST", urllib.parse.urlencode({"t": tok, "password": pw, "password2": pw}).encode())
            self.assertEqual(s, 303)
            s, h, _ = http(f"{base}/auth/login", form, "POST", urllib.parse.urlencode({"user": "idris", "password": pw, "next": "/annotate/"}).encode())
            self.assertEqual((s, h["Location"]), (303, "/annotate/"))
            c = h["Set-Cookie"].split(";")[0]
            s, h, _ = http(f"{base}/auth/check", {"X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/annotate/couch/x", "Cookie": c})
            self.assertEqual((s, h["X-Auth-CouchDB-UserName"]), (200, "idris"))
            self.assertEqual(http(f"{base}/auth/healthz")[0], 200)
            # a pre-existing production config (no password_file key) uses the state directory
            del conf["password_file"], conf["pbkdf2_iterations"]
            with open(cpath, "w") as f:
                json.dump(conf, f)
            c2 = lnq_auth.Config(cpath)
            self.assertEqual((c2.password_file, c2.iterations), ("/var/lib/lnq-auth/passwords.json", 600_000))
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
