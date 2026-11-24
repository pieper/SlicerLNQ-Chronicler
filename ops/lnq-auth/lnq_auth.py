#!/usr/bin/env python3
"""lnq-auth: sign-in for the LNQ web apps, in front of CouchDB proxy authentication.

Caddy asks this service about every request to a protected app (``forward_auth`` to
``/auth/check``). For a signed-in, allowlisted user it answers 200 with the three
``X-Auth-CouchDB-*`` headers. Caddy copies those onto the request it proxies to CouchDB, so
CouchDB sees the user's own name and roles. The validator then enforces ``created_by`` and
the writer role.

Two ways to sign in:
  * username + password (the default). Passwords are set by the person themselves through a
    one-time invite link (``lnq_auth.py invite <user>`` on the server, or
    ``ops/lnq-auth/deploy.sh invite <user>`` from the Mac); nobody else ever sees them.
  * Google (optional): only when the config has a Google client id and secret.

Routes (all under /auth/):
  login?next=/annotate/...&popup=1   the sign-in page (GET) and the password check (POST)
  login/google?next=...&popup=1      start the Google OpenID Connect code flow (PKCE + nonce)
  callback/google                    finish it, set the session cookie, go back to ``next``
  invite?t=...                       set your password from an invite link (GET form, POST)
  check                              forward_auth target (reads X-Forwarded-Method / -Uri)
  me?for=/annotate/                  who am I, and can I read / write that app (JSON)
  logout                             clear the session cookie
  (index)                            a landing page listing the apps this account can open
  healthz                            liveness

Command line (on the server, as the lnq-auth user):
  lnq_auth.py invite USER     print a one-time link that lets USER set (or reset) a password
  lnq_auth.py revoke USER     delete USER's password: their sessions end, the old link is void
  lnq_auth.py list            who is on the list, and who has a password

Design notes:
  * stdlib only (no pip on the server).
  * Passwords: PBKDF2-HMAC-SHA256, 600k iterations, 16-byte salt, in the state directory
    (/var/lib/lnq-auth/passwords.json, lnq-auth only). At least 12 characters. Failed attempts
    are limited per account+address (5 per 15 min), per address (20 per hour) and per account
    from anywhere (50 per hour); an existing session is not affected by a lock-out.
  * An invite link is signed, expires (72 h by default) and works once: it is void as soon as a
    password is set after it was made. Opening it (GET) changes nothing, so mail scanners that
    pre-fetch links cannot use it up.
  * The session cookie names the user and how they signed in. Roles are looked up in the
    allowlist on every check, so removing someone from users.json takes effect on their next
    request, and the file is re-read when it changes (no restart). A password session also ends
    when that password is changed or revoked.
  * Google: the ID token comes straight from Google's token endpoint over verified TLS, so per
    OpenID Connect Core 3.1.3.7(6) its signature does not need checking. iss, aud, exp, nonce
    and email_verified ARE checked.
  * CouchDB trusts the roles header as given (the token signs only the user name), so roles
    beginning with "_" (such as _admin) are never forwarded, whatever users.json says.
  * Writes (anything but GET/HEAD) need a write role for that app and must be same-origin
    (Sec-Fetch-Site / Origin), and so must the sign-in forms. The session cookie is
    SameSite=Lax as well.

Config: JSON, path from $LNQ_AUTH_CONF (default /etc/lnq-auth/lnq-auth.json). See
lnq-auth.example.json next to this file.
"""
import base64
import contextlib
import fcntl
import hashlib
import hmac
import html
import http.server
import ipaddress
import json
import os
import re
import secrets
import socketserver
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

GOOGLE_AUTHZ = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = ["https://accounts.google.com", "accounts.google.com"]
LOGIN_TTL = 600            # seconds a started Google sign-in stays valid
PBKDF2_ITERATIONS = 600_000
PW_MIN, PW_MAX = 12, 200
ROLE_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
USER_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
# Inside an app, <prefix>couch/... may only reach documents, their attachments and _all_docs.
COUCH_PATH_RE = re.compile(r"^(_all_docs|[^_/][^/]*(/[^/]+)?)$")
HASH_SLOTS = threading.BoundedSemaphore(2)    # password hashing is deliberately slow: bound the CPU


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


LOG = {"stream": None}      # the service logs to stdout (the journal); the command line to stderr


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg, file=LOG["stream"] or sys.stdout, flush=True)


def shown(user: str) -> str:
    """A user name as typed, safe for the log."""
    return user if USER_RE.match(user) else repr(user[:40])


class Config:
    def __init__(self, path: str):
        with open(path) as f:
            c = json.load(f)
        self.path = path
        self.listen = c.get("listen", "127.0.0.1:8789")
        self.public_url = c["public_url"].rstrip("/")
        self.origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(self.public_url))
        # Google is optional: an empty "google" section leaves only password sign-in.
        g = c.get("google") or {}
        self.client_id = g.get("client_id") or ""
        self.client_secret = g.get("client_secret") or ""
        self.google_ready = bool(self.client_id and self.client_secret)
        self.authz_endpoint = g.get("authorization_endpoint", GOOGLE_AUTHZ)
        self.token_endpoint = g.get("token_endpoint", GOOGLE_TOKEN)
        self.issuers = g.get("issuers", GOOGLE_ISSUERS)
        self.password_login = bool(c.get("password_login", True))
        self.password_file = c.get("password_file", "/var/lib/lnq-auth/passwords.json")
        self.iterations = int(c.get("pbkdf2_iterations", PBKDF2_ITERATIONS))     # tests lower it
        self.invite_s = int(float(c.get("invite_hours", 72)) * 3600)
        self.cookie_secret = c["cookie_secret"].encode()
        self.couch_secret = c["couch_proxy_secret"].encode()
        if len(self.cookie_secret) < 32 or len(self.couch_secret) < 16:
            raise ValueError("cookie_secret (>=32 chars) and couch_proxy_secret (>=16) are required")
        self.users_file = c["users_file"]
        self.session_s = int(float(c.get("session_days", 7)) * 86400)
        self.cookie_secure = bool(c.get("cookie_secure", True))
        self.cookie_name = "__Host-lnq_session" if self.cookie_secure else "lnq_session"
        self.apps = {}
        for prefix, a in c["apps"].items():
            if not (prefix.startswith("/") and prefix.endswith("/")):
                raise ValueError(f"app prefix {prefix!r} must start and end with /")
            self.apps[prefix] = {
                "db": a["db"], "title": a.get("title", prefix.strip("/")),
                "read_roles": set(a["read_roles"]), "write_roles": set(a["write_roles"]),
                "home": a.get("home", prefix),
            }
        self.ca_file = c.get("ca_file")  # tests can trust a local CA; normally the system store

    def app_for(self, path: str):
        """Longest matching prefix wins (/annotate-dev/ is not under /annotate/, but be safe)."""
        best = None
        for prefix in self.apps:
            if path.startswith(prefix) and (best is None or len(prefix) > len(best)):
                best = prefix
        return (best, self.apps[best]) if best else (None, None)


class Users:
    """users.json: {"users": [{"user": ..., "name": ..., "roles": [...], "email": ...}]}.
    "email" is only needed for Google sign-in. Re-read whenever the file changes."""

    def __init__(self, path: str):
        self.path = path
        self.stamp = None
        self.by_user, self.by_email = {}, {}
        self.lock = threading.Lock()

    def _fresh(self):
        with self.lock:
            try:
                st = os.stat(self.path)
            except OSError:
                if self.stamp is not None or self.by_user:
                    log(f"users file {self.path} missing; nobody can sign in")
                self.by_user, self.by_email, self.stamp = {}, {}, None
                return
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
            if stamp != self.stamp:
                self._load()
                self.stamp = stamp

    def get(self, user: str):
        self._fresh()
        return self.by_user.get(user)

    def by_google_email(self, email: str):
        self._fresh()
        return self.by_email.get(email.strip().lower())

    def all(self):
        self._fresh()
        return list(self.by_user.values())

    def _load(self):
        with open(self.path) as f:
            data = json.load(f)
        by_user, by_email = {}, {}
        for u in data.get("users", []):
            user = str(u.get("user", ""))
            email = str(u.get("email") or "").strip().lower()
            if not USER_RE.match(user) or (email and "@" not in email):
                log(f"users file: skipping invalid entry {u!r}")
                continue
            if user in by_user:
                log(f"users file: {user} is listed twice; keeping the first")
                continue
            roles = []
            for r in u.get("roles", []):
                if isinstance(r, str) and ROLE_RE.match(r):
                    roles.append(r)
                else:
                    log(f"users file: dropping role {r!r} for {user} (roles must match {ROLE_RE.pattern})")
            acct = {"user": user, "email": email or None, "roles": roles, "name": str(u.get("name") or user)}
            by_user[user] = acct
            if email:
                by_email[email] = acct
        self.by_user, self.by_email = by_user, by_email
        log(f"users file loaded: {len(by_user)} account(s)")


class Passwords:
    """passwords.json: {"users": {"<user>": {"hash": "pbkdf2_sha256$<iter>$<salt>$<key>", "set_at": <unix time>}}}.
    Written by the service (invite links) and by the command line (revoke), under a file lock."""

    def __init__(self, path: str, iterations: int):
        self.path, self.iterations = path, iterations
        self.stamp, self.data = None, {}
        self.lock = threading.Lock()
        self._dummy = None

    def _read(self):
        try:
            st = os.stat(self.path)
        except OSError:
            self.stamp, self.data = None, {}
            return self.data
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        if stamp != self.stamp:
            with open(self.path) as f:
                self.data = json.load(f).get("users", {})
            self.stamp = stamp
        return self.data

    def record(self, user: str):
        with self.lock:
            return self._read().get(user)

    def _derive(self, password: str, salt: bytes, iterations: int) -> bytes:
        with HASH_SLOTS:
            return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)

    def _hash(self, password: str) -> str:
        salt = secrets.token_bytes(16)
        key = self._derive(password, salt, self.iterations)
        return f"pbkdf2_sha256${self.iterations}${b64u(salt)}${b64u(key)}"

    def verify(self, user: str, password: str):
        """-> the password's set_at if it is right, else None. Takes as long either way."""
        rec = self.record(user)
        try:
            algo, iters, salt, key = rec["hash"].split("$")
            if algo != "pbkdf2_sha256":
                raise ValueError(algo)
            got = self._derive(password, b64u_dec(salt), int(iters))
            return rec["set_at"] if hmac.compare_digest(got, b64u_dec(key)) else None
        except (TypeError, KeyError, ValueError):
            if self._dummy is None:
                self._dummy = secrets.token_bytes(16)
            self._derive(password, self._dummy, self.iterations)       # same work for unknown users
            return None

    @contextlib.contextmanager
    def _locked(self):
        os.makedirs(os.path.dirname(self.path) or ".", mode=0o700, exist_ok=True)
        with self.lock, os.fdopen(os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT, 0o600), "r+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            self.stamp = None
            yield self._read()

    def _write(self, users: dict):
        tmp = f"{self.path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"users": users}, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self.stamp = None

    def set(self, user: str, password: str, unless_set_since=None):
        """Store a new password; -> its set_at. With unless_set_since, refuse (-> None) if a password
        was set at or after that time (an invite link that has been used already)."""
        h = self._hash(password)                       # outside the lock: it is slow
        with self._locked() as cur:
            old = cur.get(user)
            if unless_set_since is not None and old and old.get("set_at", 0) >= unless_set_since:
                return None
            now = time.time()
            users = dict(cur)
            users[user] = {"hash": h, "set_at": now}
            self._write(users)
            return now

    def remove(self, user: str) -> bool:
        with self._locked() as cur:
            if user not in cur:
                return False
            users = dict(cur)
            del users[user]
            self._write(users)
            return True


class Throttle:
    """Failed password sign-ins, in memory (a restart forgets them, which is fine at this scale)."""
    RULES = (("pair", 5, 900), ("ip", 20, 3600), ("user", 50, 3600))   # (key, failures, window = lock-out seconds)
    WINDOW = 3600

    def __init__(self):
        self.fails = {}
        self.lock = threading.Lock()

    @staticmethod
    def _keys(user, ip, known: bool):
        try:
            a = ipaddress.ip_address(ip)
            if a.version == 6:                       # one IPv6 user can hold a whole /64
                ip = str(ipaddress.ip_network(f"{a}/64", strict=False))
        except ValueError:
            pass
        keys = {"ip": ("ip", ip)}
        if known:                                    # per-account keys only for real accounts (bounded)
            keys["pair"], keys["user"] = ("pair", user, ip), ("user", user)
        return keys

    def wait(self, user, ip, known: bool, now=None) -> int:
        """Seconds until this sign-in may be tried, 0 if now."""
        now = now or time.time()
        worst = 0.0
        with self.lock:
            keys = self._keys(user, ip, known)
            for kind, n, win in self.RULES:
                if kind not in keys:
                    continue
                ts = [t for t in self.fails.get(keys[kind], []) if now - t < win]
                if len(ts) >= n:
                    worst = max(worst, ts[-n] + win - now)
        return int(worst) + 1 if worst > 0 else 0

    def failed(self, user, ip, known: bool, now=None):
        now = now or time.time()
        with self.lock:
            if len(self.fails) > 20000:              # a flood of addresses: forget old ones first
                self.fails = {k: v for k, v in self.fails.items() if v and now - v[-1] < self.WINDOW}
                if len(self.fails) > 20000:
                    self.fails = {k: v for k, v in self.fails.items() if k[0] != "ip"}
            for k in self._keys(user, ip, known).values():
                ts = [t for t in self.fails.get(k, []) if now - t < self.WINDOW]
                ts.append(now)
                self.fails[k] = ts[-100:]

    def succeeded(self, user, ip):
        with self.lock:
            self.fails.pop(self._keys(user, ip, True)["pair"], None)


def password_problem(pw: str, acct) -> str:
    """'' if the new password is acceptable, else what to fix (shown to the person)."""
    if len(pw) < PW_MIN:
        return f"Use at least {PW_MIN} characters. A few words with spaces between them is fine."
    if len(pw) > PW_MAX:
        return f"Use at most {PW_MAX} characters."
    low = pw.lower()
    names = [acct["user"]] + [p for p in acct["name"].lower().split() if len(p) >= 4]
    if any(n in low for n in names):
        return "Don't use your name or username in the password."
    if len(set(pw)) < 5:
        return "Use more different characters."
    return ""


class Auth:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.users = Users(cfg.users_file)
        self.passwords = Passwords(cfg.password_file, cfg.iterations)
        self.throttle = Throttle()
        self.pending = {}           # state -> {nonce, verifier, next, popup, t}
        self.lock = threading.Lock()
        self.ssl_ctx = ssl.create_default_context(cafile=cfg.ca_file) if cfg.ca_file else ssl.create_default_context()

    def sign(self, purpose: str, body: str) -> str:
        return b64u(hmac.new(self.cfg.cookie_secret, f"{purpose}.{body}".encode(), hashlib.sha256).digest())

    # ── session cookie ──────────────────────────────────────────────────────────
    def make_session(self, user: str, method: str, pv=0) -> str:
        """method "pw" (pv = the password's set_at) or "google" (pv = the Google email)."""
        now = int(time.time())
        body = b64u(json.dumps({"u": user, "m": method, "pv": pv, "iat": now, "exp": now + self.cfg.session_s},
                               separators=(",", ":")).encode())
        return f"v2.{body}.{self.sign('v2', body)}"

    def read_session(self, value: str):
        try:
            v, body, sig = value.split(".")
            if v != "v2" or not hmac.compare_digest(self.sign("v2", body), sig):
                return None
            s = json.loads(b64u_dec(body))
            if int(s["exp"]) < time.time():
                return None
            return s
        except Exception:
            return None

    def account(self, headers):
        """The allowlisted account behind the request's session cookie, or (None, None)."""
        raw = headers.get("Cookie", "")
        val = None
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == self.cfg.cookie_name:
                val = v
        s = self.read_session(val) if val else None
        if not s:
            return None, None
        acct = self.users.get(str(s.get("u", "")))
        if not acct:
            return None, None
        if s.get("m") == "pw":
            rec = self.passwords.record(acct["user"])
            if not self.cfg.password_login or not rec or rec.get("set_at") != s.get("pv"):
                return None, None                # password changed or revoked since this sign-in
        elif s.get("m") == "google":
            if not self.cfg.google_ready or not acct["email"] or s.get("pv") != acct["email"]:
                return None, None                # Google switched off, or this account's email changed
        else:
            return None, None
        return acct, s

    def couch_headers(self, acct):
        roles = [r for r in acct["roles"] if ROLE_RE.match(r)]          # never "_admin" etc.
        token = hmac.new(self.cfg.couch_secret, acct["user"].encode(), hashlib.sha256).hexdigest()
        return {"X-Auth-CouchDB-UserName": acct["user"], "X-Auth-CouchDB-Roles": ",".join(roles),
                "X-Auth-CouchDB-Token": token}

    # ── passwords ───────────────────────────────────────────────────────────────
    def password_sign_in(self, user: str, password: str, ip: str):
        """-> (acct, set_at, '') on success, else (None, None, message safe to show)."""
        acct = self.users.get(user) if USER_RE.match(user) else None
        wait = self.throttle.wait(user, ip, bool(acct))
        if wait:
            log(f"sign-in for {shown(user)} from {ip} refused: locked for {wait} s after repeated failures")
            return None, None, f"Too many failed attempts. Please wait {max(1, round(wait / 60))} minute(s) and try again."
        set_at = self.passwords.verify(user if acct else "", password)
        if acct and set_at is not None:
            self.throttle.succeeded(user, ip)
            return acct, set_at, ""
        self.throttle.failed(user, ip, bool(acct))
        log(f"failed password sign-in for {shown(user)} from {ip}" + ("" if acct else " (no such account)"))
        return None, None, "Wrong username or password."

    def make_invite(self, user: str) -> str:
        now = time.time()
        body = b64u(json.dumps({"u": user, "iat": now, "exp": now + self.cfg.invite_s, "n": secrets.token_urlsafe(9)},
                               separators=(",", ":")).encode())
        return f"{self.cfg.public_url}/auth/invite?t={body}.{self.sign('invite.v1', body)}"

    def read_invite(self, token: str):
        """-> (acct, claims) or raises ValueError with a message safe to show."""
        try:
            body, sig = token.split(".")
            ok = hmac.compare_digest(self.sign("invite.v1", body), sig)
            claims = json.loads(b64u_dec(body)) if ok else None
        except Exception:
            claims = None
        if not claims:
            raise ValueError("This link is not valid. Please check that it was copied completely.")
        if float(claims.get("exp", 0)) < time.time():
            raise ValueError("This link has expired.")
        acct = self.users.get(str(claims.get("u", "")))
        if not acct:
            raise ValueError("This account is not enabled.")
        rec = self.passwords.record(acct["user"])
        if rec and rec.get("set_at", 0) >= float(claims["iat"]):
            raise ValueError("This link has already been used to set a password.")
        return acct, claims

    # ── Google ──────────────────────────────────────────────────────────────────
    def start_login(self, next_path: str, popup: bool) -> str:
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = b64u(hashlib.sha256(verifier.encode()).digest())
        with self.lock:
            now = time.time()
            for k in [k for k, p in self.pending.items() if now - p["t"] > LOGIN_TTL]:
                del self.pending[k]
            if len(self.pending) > 2000:
                self.pending.clear()
            self.pending[state] = {"nonce": nonce, "verifier": verifier, "next": next_path, "popup": popup, "t": now}
        q = urllib.parse.urlencode({
            "client_id": self.cfg.client_id, "response_type": "code", "scope": "openid email profile",
            "redirect_uri": self.redirect_uri(), "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account",
        })
        return f"{self.cfg.authz_endpoint}?{q}"

    def redirect_uri(self) -> str:
        return f"{self.cfg.public_url}/auth/callback/google"

    def finish_login(self, code: str, state: str):
        """-> (claims, pending) or raises ValueError with a message safe to show."""
        if not self.cfg.google_ready:
            raise ValueError("Google sign-in is not set up on this server")
        with self.lock:
            p = self.pending.pop(state, None)
        if not p or time.time() - p["t"] > LOGIN_TTL:
            raise ValueError("this sign-in link has expired; please start again")
        body = urllib.parse.urlencode({
            "code": code, "client_id": self.cfg.client_id, "client_secret": self.cfg.client_secret,
            "redirect_uri": self.redirect_uri(), "grant_type": "authorization_code", "code_verifier": p["verifier"],
        }).encode()
        req = urllib.request.Request(self.cfg.token_endpoint, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20, context=self.ssl_ctx) as r:
                tok = json.load(r)
        except urllib.error.HTTPError as e:
            log(f"token endpoint HTTP {e.code}: {e.read()[:300]!r}")
            raise ValueError("Google did not accept the sign-in; please try again")
        idt = tok.get("id_token")
        if not idt or idt.count(".") != 2:
            raise ValueError("Google returned no identity token")
        claims = json.loads(b64u_dec(idt.split(".")[1]))
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        now = time.time()
        if claims.get("iss") not in self.cfg.issuers:
            raise ValueError("identity token from an unexpected issuer")
        if self.cfg.client_id not in auds:
            raise ValueError("identity token was not issued for this site")
        if float(claims.get("exp", 0)) < now - 60:
            raise ValueError("identity token expired")
        if not hmac.compare_digest(str(claims.get("nonce", "")), p["nonce"]):
            raise ValueError("identity token does not match this sign-in")
        if claims.get("email_verified") not in (True, "true") or not claims.get("email"):
            raise ValueError("Google reports this email address as unverified")
        return claims, p

    # ── authorization of one proxied request ────────────────────────────────────
    def decide(self, acct, method: str, uri: str, headers):
        """-> (status, reason). 200 means allowed."""
        path = urllib.parse.urlsplit(uri).path
        prefix, app = self.cfg.app_for(path)
        if not app:
            return 403, "no such app"
        roles = set(acct["roles"])
        if not roles & (app["read_roles"] | app["write_roles"]):
            return 403, f"{acct['user']} is not enabled for {app['title']}"
        rest = path[len(prefix):]
        if rest.startswith("couch/"):
            sub = urllib.parse.unquote(rest[len("couch/"):])
            if ".." in sub.split("/") or not COUCH_PATH_RE.match(sub):
                return 403, "only documents, attachments and _all_docs are reachable"
        if method not in ("GET", "HEAD"):
            if not rest.startswith("couch/"):
                return 403, "read-only path"
            if not roles & app["write_roles"]:
                return 403, f"{acct['user']} has view-only access to {app['title']}"
            if not same_origin(headers, self.cfg.origin):
                return 403, "cross-site write refused"
        return 200, "ok"


def same_origin(headers, origin: str) -> bool:
    site = headers.get("Sec-Fetch-Site")
    if site and site not in ("same-origin", "none"):
        return False
    o = headers.get("Origin")
    return not o or o == origin


def safe_next(n: str) -> str:
    if not n or not n.startswith("/") or n.startswith("//") or "\\" in n or any(ord(ch) < 32 for ch in n):
        return "/auth/"
    return n


def page(title: str, body_html: str) -> bytes:
    return ("<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>body{{font:15px/1.5 system-ui,sans-serif;background:#16181d;color:#e6e6e6;"
            "max-width:560px;margin:12vh auto;padding:0 16px}a{color:#8fc3ff}h1{font-size:20px}.muted{color:#9aa}"
            "a.btn,button{display:inline-block;margin:6px 0;padding:8px 14px;border:1px solid #456;border-radius:6px;"
            "text-decoration:none;font:inherit;color:#e6e6e6;background:#243046;cursor:pointer}"
            "label{display:block;margin:10px 0}input{display:block;box-sizing:border-box;width:100%;max-width:360px;"
            "margin-top:4px;padding:7px 9px;font:inherit;color:#e6e6e6;background:#0f1115;border:1px solid #456;border-radius:6px}"
            ".err{color:#ffb3a8;border-left:3px solid #d0604f;padding-left:10px}[hidden]{display:none!important}"
            f"</style></head><body>{body_html}</body></html>").encode()


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def make_handler(auth: Auth):
    cfg = auth.cfg

    class H(http.server.BaseHTTPRequestHandler):
        server_version = "lnq-auth"
        sys_version = ""

        def log_message(self, fmt, *args):     # access log comes from Caddy; keep ours for decisions
            pass

        def send(self, status, body=b"", ctype="text/html; charset=utf-8", headers=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if ctype.startswith("text/html"):
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy", "frame-ancestors 'none'; form-action 'self'")
                # not "no-referrer": with it, browsers send Origin: null on same-site form posts
                self.send_header("Referrer-Policy", "same-origin")
            for k, v in (headers or {}).items():
                if isinstance(v, list):
                    for x in v:
                        self.send_header(k, x)
                else:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def json_out(self, status, obj, headers=None):
            self.send(status, json.dumps(obj).encode(), "application/json", headers)

        def cookie(self, value: str, max_age: int) -> str:
            c = f"{cfg.cookie_name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"
            return c + ("; Secure" if cfg.cookie_secure else "")

        def wants_html(self) -> bool:
            return self.headers.get("Sec-Fetch-Mode") == "navigate" or (
                "text/html" in self.headers.get("Accept", "") and not self.headers.get("Sec-Fetch-Mode"))

        def client_ip(self) -> str:
            # Caddy sets X-Forwarded-For to the address it sees (it does not trust a client's copy)
            xff = self.headers.get("X-Forwarded-For", "")
            return xff.split(",")[-1].strip() if xff else self.client_address[0]

        def form(self):
            """The posted form as a dict, or None if it is cross-site, too big or not a form."""
            if not same_origin(self.headers, cfg.origin):
                return None
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if n > 8192 or not self.headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
                return None
            return dict(urllib.parse.parse_qsl(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True))

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            p = u.path
            try:
                if p == "/auth/healthz":
                    return self.send(200, b"ok", "text/plain")
                if p == "/auth/check":
                    return self.check()
                if p == "/auth/me":
                    return self.me(q.get("for", ""))
                if p == "/auth/login":
                    nxt, popup = safe_next(q.get("next", "")), q.get("popup") == "1"
                    if cfg.password_login:
                        return self.send(200, self.login_page(nxt, popup))
                    if cfg.google_ready:
                        return self.send(302, b"", headers={"Location": auth.start_login(nxt, popup)})
                    return self.not_ready()
                if p == "/auth/login/google":
                    if not cfg.google_ready:
                        return self.send(404, page("Not available", "<h1>Google sign-in is not available</h1>"
                                                   "<p><a class=btn href='/auth/login'>Sign in</a></p>"))
                    return self.send(302, b"", headers={"Location": auth.start_login(safe_next(q.get("next", "")), q.get("popup") == "1")})
                if p == "/auth/callback/google":
                    return self.callback(q)
                if p == "/auth/invite":
                    return self.invite_get(q.get("t", ""))
                if p == "/auth/logout":
                    nxt = q.get("next")
                    hdr = {"Set-Cookie": self.cookie("", 0)}
                    if nxt:
                        hdr["Location"] = safe_next(nxt)
                        return self.send(302, b"", headers=hdr)
                    return self.send(200, page("Signed out", "<h1>Signed out</h1><p><a class=btn href='/auth/login'>Sign in again</a></p>"), headers=hdr)
                if p in ("/auth", "/auth/"):
                    return self.index()
                return self.send(404, page("Not found", "<h1>Not found</h1>"))
            except Exception as e:      # never leak a traceback to the browser
                log(f"error on {p}: {e!r}")
                return self.send(500, page("Error", "<h1>Something went wrong</h1><p class=muted>Please try again.</p>"))

        def do_POST(self):
            p = urllib.parse.urlsplit(self.path).path
            try:
                if p not in ("/auth/login", "/auth/invite") or (p == "/auth/login" and not cfg.password_login):
                    return self.send(405, b"", "text/plain")
                f = self.form()
                if f is None:
                    return self.send(403, page("Refused", "<h1>Refused</h1><p>That form did not come from this site.</p>"))
                if p == "/auth/login":
                    return self.login_post(f)
                return self.invite_post(f)
            except Exception as e:
                log(f"error on POST {p}: {e!r}")
                return self.send(500, page("Error", "<h1>Something went wrong</h1><p class=muted>Please try again.</p>"))

        def not_ready(self):
            return self.send(503, page("Sign-in not ready", "<h1>Sign-in is not set up yet</h1>"
                                       "<p class=muted>Sign-in for LNQ Annotate hasn't been configured on this "
                                       "server yet. Please try again later.</p>"))

        # ── password sign-in ────────────────────────────────────────────────────
        def login_page(self, nxt: str, popup: bool, user: str = "", err: str = "") -> bytes:
            g = ""
            if cfg.google_ready:
                gq = urllib.parse.urlencode({"next": nxt, **({"popup": "1"} if popup else {})})
                g = f"<p class=muted>or <a class=btn href='/auth/login/google?{esc(gq)}'>Sign in with Google</a></p>"
            return page("LNQ sign-in", (
                "<h1>Sign in to LNQ</h1>"
                + (f"<p class=err role=alert>{esc(err)}</p>" if err else "")
                + "<form method=post action='/auth/login'>"
                f"<input type=hidden name=next value='{esc(nxt)}'><input type=hidden name=popup value='{'1' if popup else ''}'>"
                f"<label>Username<input name=user value='{esc(user)}' autocomplete=username autocapitalize=none "
                f"spellcheck=false required {'' if user else 'autofocus'}></label>"
                f"<label>Password<input type=password name=password autocomplete=current-password required {'autofocus' if user else ''}></label>"
                "<button type=submit>Sign in</button></form>" + g
                + "<p class=muted>Forgot your password, or don't have one yet? Ask the project lead for a sign-in link.</p>"))

        def login_post(self, f):
            user = f.get("user", "").strip().lower()
            nxt, popup = safe_next(f.get("next", "")), f.get("popup") == "1"
            acct, set_at, err = auth.password_sign_in(user, f.get("password", ""), self.client_ip())
            if not acct:
                status = 429 if err.startswith("Too many") else 401
                return self.send(status, self.login_page(nxt, popup, user if USER_RE.match(user) else "", err))
            log(f"sign-in {acct['user']} (password) from {self.client_ip()}")
            return self.signed_in(acct, auth.make_session(acct["user"], "pw", set_at), nxt, popup)

        def signed_in(self, acct, session: str, nxt: str, popup: bool, status_redirect=303):
            hdr = {"Set-Cookie": self.cookie(session, cfg.session_s)}
            if popup:
                msg = json.dumps({"lnqAuth": "ok", "user": acct["user"]})
                js = (f"<script>try{{window.opener&&window.opener.postMessage({msg},location.origin)}}catch(e){{}}"
                      "setTimeout(function(){window.close()},300)</script>")
                return self.send(200, page("Signed in", f"<h1>Signed in as {esc(acct['name'])}</h1>"
                                           "<p>You can close this window; your work continues in the other one.</p>" + js), headers=hdr)
            hdr["Location"] = nxt
            return self.send(status_redirect, b"", headers=hdr)

        # ── invite links ────────────────────────────────────────────────────────
        def invite_page(self, acct, token: str, err: str = "") -> bytes:
            return page("Set your LNQ password", (
                f"<h1>Set a password for {esc(acct['name'])}</h1>"
                f"<p class=muted>Your username is <b>{esc(acct['user'])}</b>. Use at least {PW_MIN} characters; "
                "a few unrelated words with spaces between them is easy to type and hard to guess. "
                "This link works once.</p>"
                + (f"<p class=err role=alert>{esc(err)}</p>" if err else "")
                + "<form method=post action='/auth/invite'>"
                f"<input type=hidden name=t value='{esc(token)}'>"
                f"<input type=text name=user value='{esc(acct['user'])}' autocomplete=username readonly hidden>"
                "<label>New password<input type=password name=password autocomplete=new-password required autofocus></label>"
                "<label>Type it again<input type=password name=password2 autocomplete=new-password required></label>"
                "<button type=submit>Set password and sign in</button></form>"))

        def invite_error(self, e):
            return self.send(400, page("Link not usable", f"<h1>This link can't be used</h1><p>{esc(e)}</p>"
                                       "<p class=muted>Ask the project lead for a new sign-in link.</p>"
                                       "<p><a class=btn href='/auth/login'>Sign in</a></p>"))

        def invite_get(self, token: str):
            try:
                acct, _ = auth.read_invite(token)
            except ValueError as e:
                return self.invite_error(e)
            return self.send(200, self.invite_page(acct, token))

        def invite_post(self, f):
            token = f.get("t", "")
            try:
                acct, claims = auth.read_invite(token)
            except ValueError as e:
                return self.invite_error(e)
            pw = f.get("password", "")
            if pw != f.get("password2", ""):
                return self.send(400, self.invite_page(acct, token, "The two passwords are not the same."))
            problem = password_problem(pw, acct)
            if problem:
                return self.send(400, self.invite_page(acct, token, problem))
            set_at = auth.passwords.set(acct["user"], pw, unless_set_since=float(claims["iat"]))
            if set_at is None:
                return self.invite_error("This link has already been used to set a password.")
            log(f"password set for {acct['user']} from an invite link, from {self.client_ip()}")
            return self.signed_in(acct, auth.make_session(acct["user"], "pw", set_at), "/auth/", False)

        # ── the rest ────────────────────────────────────────────────────────────
        def check(self):
            method = self.headers.get("X-Forwarded-Method", "GET").upper()
            uri = self.headers.get("X-Forwarded-Uri", "/")
            acct, _ = auth.account(self.headers)
            if not acct:
                if self.wants_html() and method in ("GET", "HEAD"):
                    loc = "/auth/login?" + urllib.parse.urlencode({"next": safe_next(uri)})
                    return self.send(302, b"", headers={"Location": loc})
                return self.json_out(401, {"error": "unauthorized", "reason": "sign in required", "login": "/auth/login"})
            status, reason = auth.decide(acct, method, uri, self.headers)
            if status != 200:
                log(f"deny {acct['user']} {method} {uri}: {reason}")
                if self.wants_html():
                    return self.send(status, page("No access", f"<h1>No access</h1><p>{esc(reason)}</p>"
                                                  "<p><a href='/auth/'>Your apps</a> · <a href='/auth/logout'>Sign out</a></p>"))
                return self.json_out(status, {"error": "forbidden", "reason": reason})
            return self.send(200, b"", "text/plain", auth.couch_headers(acct))

        def me(self, for_path: str):
            acct, s = auth.account(self.headers)
            if not acct:
                return self.json_out(401, {"error": "unauthorized", "login": "/auth/login"})
            out = {"user": acct["user"], "name": acct["name"], "roles": acct["roles"],
                   "signed_in_with": "password" if s["m"] == "pw" else "google", "expires_at": int(s["exp"])}
            if acct["email"]:
                out["email"] = acct["email"]
            prefix, app = cfg.app_for(urllib.parse.urlsplit(for_path).path) if for_path else (None, None)
            if app:
                r = set(acct["roles"])
                out["app"] = {"prefix": prefix, "db": app["db"], "title": app["title"],
                              "can_read": bool(r & (app["read_roles"] | app["write_roles"])),
                              "can_write": bool(r & app["write_roles"])}
            return self.json_out(200, out)

        def callback(self, q):
            if "error" in q:
                return self.send(400, page("Sign-in cancelled", f"<h1>Sign-in cancelled</h1><p class=muted>{esc(q['error'])}</p>"
                                           "<p><a class=btn href='/auth/login'>Try again</a></p>"))
            try:
                claims, p = auth.finish_login(q.get("code", ""), q.get("state", ""))
            except ValueError as e:
                return self.send(400, page("Sign-in failed", f"<h1>Sign-in failed</h1><p>{esc(e)}</p>"
                                           "<p><a class=btn href='/auth/login'>Start again</a></p>"))
            email = str(claims["email"]).lower()
            acct = auth.users.by_google_email(email)
            if not acct:
                log(f"refused Google sign-in for {email} (not on the list) from {self.client_ip()}")
                return self.send(403, page("Not enabled", f"<h1>This account is not enabled</h1><p>{esc(email)} is not on the "
                                           "LNQ list. If you should have access, send this address to the project lead.</p>"
                                           "<p class=muted>Signed in with the wrong Google account? "
                                           "<a href='/auth/login'>Choose another</a>.</p>"))
            log(f"sign-in {acct['user']} <{email}> (Google) from {self.client_ip()}")
            return self.signed_in(acct, auth.make_session(acct["user"], "google", email), p["next"], p["popup"], 302)

        def index(self):
            acct, _ = auth.account(self.headers)
            if not acct:
                return self.send(200, page("LNQ sign-in", "<h1>LNQ</h1><p><a class=btn href='/auth/login'>Sign in</a></p>"))
            r = set(acct["roles"])
            items = []
            for prefix, app in cfg.apps.items():
                if r & (app["read_roles"] | app["write_roles"]):
                    mode = "" if r & app["write_roles"] else " <span class=muted>(view only)</span>"
                    items.append(f"<p><a class=btn href='{esc(app['home'])}'>{esc(app['title'])}</a>{mode}</p>")
            body = (f"<h1>Signed in as {esc(acct['name'])}</h1><p class=muted>username {esc(acct['user'])}</p>"
                    + ("".join(items) or "<p>No apps are enabled for this account yet.</p>")
                    + "<p class=muted><a href='/auth/logout'>Sign out</a></p>")
            return self.send(200, page("LNQ", body))

    return H


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # HTTPServer.server_bind does a reverse-DNS lookup (getfqdn) that can stall for many
        # seconds on hosts without a resolver entry for the bind address; skip it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def serve(cfg: Config):
    host, port = cfg.listen.rsplit(":", 1)
    auth = Auth(cfg)
    srv = Server((host, int(port)), make_handler(auth))
    ways = ", ".join(w for w, on in (("password", cfg.password_login), ("Google", cfg.google_ready)) if on) or "none"
    log(f"lnq-auth listening on {cfg.listen} for {cfg.public_url}; apps {', '.join(cfg.apps)}; sign-in: {ways}")
    if cfg.iterations < 100_000:
        log(f"WARNING: pbkdf2_iterations = {cfg.iterations} (tests only)")
    return srv, auth


def cli(args) -> int:
    LOG["stream"] = sys.stderr
    cfg = Config(os.environ.get("LNQ_AUTH_CONF", "/etc/lnq-auth/lnq-auth.json"))
    auth = Auth(cfg)
    cmd = args[0]
    if cmd == "list":
        for a in auth.users.all():
            rec = auth.passwords.record(a["user"])
            pw = time.strftime("password set %Y-%m-%d %H:%M UTC", time.gmtime(rec["set_at"])) if rec else "no password yet"
            print(f"  {a['user']:<12} {pw:<34} {', '.join(a['roles'])}  ({a['name']})")
        return 0
    if cmd in ("invite", "revoke") and len(args) == 2:
        user = args[1]
        if not USER_RE.match(user) or not auth.users.get(user):
            print(f"{user!r} is not in {cfg.users_file}; add them there first (ops/lnq-auth/deploy.sh users)", file=sys.stderr)
            return 1
        if cmd == "invite":
            url = auth.make_invite(user)
            exp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(time.time() + cfg.invite_s))
            print(f"One-time link for {user} to set a password (valid until {exp}; once a password is set, this and any older link stop working):")
            print(url)
            return 0
        removed = auth.passwords.remove(user)
        log(f"password for {user} {'revoked' if removed else 'was not set'} (command line)")
        print(f"{user}: {'password deleted; their sessions have ended' if removed else 'had no password'}")
        return 0
    print(__doc__.split("Command line")[1].split("Design notes")[0], file=sys.stderr)
    return 2


def main():
    if len(sys.argv) > 1:
        return cli(sys.argv[1:])
    cfg = Config(os.environ.get("LNQ_AUTH_CONF", "/etc/lnq-auth/lnq-auth.json"))
    srv, _ = serve(cfg)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
