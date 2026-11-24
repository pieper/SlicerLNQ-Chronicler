#!/usr/bin/env python3
"""A stand-in for Google's OpenID Connect endpoints, for testing lnq-auth without Google.

  /authorize  shows an account chooser (or, with ?as=<email>, picks that account at once) and
              redirects back with a code, like accounts.google.com would
  /token      checks client id + secret, redirect_uri, the code and the PKCE verifier, then
              returns an (unsigned) ID token carrying the nonce

Accounts are given on the command line or by the test. `--claims-override JSON` lets a test
issue bad tokens (wrong aud, iss, unverified email...). TESTS ONLY: never deploy this.

  python3 fake_google.py --port 8790 --client-id test-client --client-secret test-secret \
      --account idris@example.test --account viewer@example.test
"""
import argparse
import base64
import hashlib
import html
import http.server
import json
import secrets
import socketserver
import threading
import time
import urllib.parse


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class FakeGoogle:
    def __init__(self, client_id, client_secret, accounts, issuer="https://accounts.google.com"):
        self.client_id, self.client_secret, self.issuer = client_id, client_secret, issuer
        self.accounts = list(accounts)
        self.codes = {}              # code -> {email, nonce, challenge, redirect_uri, t}
        self.overrides = {}          # extra/replacement claims for the next tokens
        self.lock = threading.Lock()
        self.token_calls = 0

    def handler(self):
        fg = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def out(self, status, body=b"", ctype="text/html; charset=utf-8", headers=None):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                if u.path != "/authorize":
                    return self.out(404)
                if q.get("client_id") != fg.client_id or q.get("response_type") != "code":
                    return self.out(400, b"bad client_id or response_type")
                if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
                    return self.out(400, b"PKCE S256 required")
                if "openid" not in q.get("scope", "").split():
                    return self.out(400, b"openid scope required")
                email = q.get("as")
                if not email:
                    links = "".join(
                        f"<p><a id='acct-{i}' href='?{html.escape(urllib.parse.urlencode({**q, 'as': a}))}'>{html.escape(a)}</a></p>"
                        for i, a in enumerate(fg.accounts))
                    return self.out(200, f"<!doctype html><title>Choose an account (FAKE Google)</title>"
                                         f"<h1>Choose an account</h1><p>FAKE Google for tests</p>{links}".encode())
                code = secrets.token_urlsafe(16)
                with fg.lock:
                    fg.codes[code] = {"email": email, "nonce": q.get("nonce"), "challenge": q["code_challenge"],
                                      "redirect_uri": q["redirect_uri"], "t": time.time()}
                back = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q.get("state", "")})
                return self.out(302, headers={"Location": back})

            def do_POST(self):
                u = urllib.parse.urlsplit(self.path)
                if u.path != "/token":
                    return self.out(404)
                n = int(self.headers.get("Content-Length", 0))
                f = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
                with fg.lock:
                    fg.token_calls += 1
                    c = fg.codes.pop(f.get("code", ""), None)
                    over = dict(fg.overrides)
                err = None
                if f.get("client_id") != fg.client_id or f.get("client_secret") != fg.client_secret:
                    err = "invalid_client"
                elif not c or f.get("grant_type") != "authorization_code":
                    err = "invalid_grant"
                elif f.get("redirect_uri") != c["redirect_uri"]:
                    err = "redirect_uri_mismatch"
                elif b64u(hashlib.sha256(f.get("code_verifier", "").encode()).digest()) != c["challenge"]:
                    err = "invalid_grant (PKCE)"
                if err:
                    return self.out(400, json.dumps({"error": err}).encode(), "application/json")
                now = int(time.time())
                claims = {"iss": fg.issuer, "aud": fg.client_id, "sub": hashlib.sha1(c["email"].encode()).hexdigest(),
                          "email": c["email"], "email_verified": True, "nonce": c["nonce"], "iat": now, "exp": now + 3600,
                          "name": c["email"].split("@")[0]}
                claims.update(over)
                idt = ".".join([b64u(json.dumps({"alg": "RS256", "kid": "fake"}).encode()),
                                b64u(json.dumps(claims).encode()), b64u(b"not-a-signature")])
                body = json.dumps({"access_token": "fake", "id_token": idt, "token_type": "Bearer", "expires_in": 3600})
                return self.out(200, body.encode(), "application/json")

        return H


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # HTTPServer.server_bind does a reverse-DNS lookup (getfqdn) that can stall for many
        # seconds on hosts without a resolver entry for the bind address; skip it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def start(fg: FakeGoogle, port=0):
    srv = Server(("127.0.0.1", port), fg.handler())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--client-id", required=True)
    ap.add_argument("--client-secret", required=True)
    ap.add_argument("--account", action="append", default=[])
    a = ap.parse_args()
    fg = FakeGoogle(a.client_id, a.client_secret, a.account)
    srv = Server(("127.0.0.1", a.port), fg.handler())
    print(f"FAKE Google on http://127.0.0.1:{a.port} (tests only); accounts: {', '.join(a.account)}", flush=True)
    srv.serve_forever()
