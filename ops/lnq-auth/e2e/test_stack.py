#!/usr/bin/env python3
"""HTTP checks of the whole sign-in stack (Caddy + lnq-auth + CouchDB proxy auth).

Local, everything (start ops/lnq-auth/e2e/local_stack.py first):
  python3 ops/lnq-auth/e2e/test_stack.py --base http://localhost:8443 --couch-conf LOCAL.conf

Production after a deploy (anonymous checks only: nobody signs in, nothing is written; one
deliberately wrong password for a user name that does not exist):
  python3 ops/lnq-auth/e2e/test_stack.py --base https://lnq-chronicle.isomics.dev --anonymous-only

Signed-in checks use local_stack's test password and fake_google's ?as= shortcut, so they only run
against local_stack. They write a few test documents to the LOCAL CouchDB only.
"""
import argparse
import hashlib
import hmac
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

FAILS = []


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def http(url, headers=None, method="GET", body=None):
    req = urllib.request.Request(url, headers=headers or {}, method=method, data=body)
    try:
        with OPENER.open(req, timeout=30) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def expect(desc, want, got, extra=""):
    ok = got in want if isinstance(want, (list, tuple, set)) else got == want
    print(f"  {'PASS' if ok else 'FAIL'} {desc} — {got}{(' ' + extra) if extra else ''}")
    if not ok:
        FAILS.append(desc)


def anonymous(base):
    print("anonymous:")
    s, h, _ = http(f"{base}/annotate/lnq-annotate-worklist.html", {"Sec-Fetch-Mode": "navigate", "Accept": "text/html"})
    expect("a page sends you to sign in", 302, s, h.get("Location", ""))
    expect("…with the page as next", True, "/auth/login?next=%2Fannotate%2Flnq-annotate-worklist.html" in h.get("Location", ""))
    for path in ["/annotate/couch/_all_docs", "/annotate/config.json", "/annotate/payloads/ct_lymph_nodes/v1/index.json",
                 "/annotate/data/ct_lymph_nodes/nrrd/MED_LYMPH_001_0000.nrrd", "/annotate-dev/couch/_all_docs",
                 "/annotate/lnq-annotate.js"]:
        expect(f"{path} needs sign-in", 401, http(base + path, {"Sec-Fetch-Mode": "cors"})[0])
    expect("/auth/check is not reachable from outside", 404, http(f"{base}/auth/check")[0])
    expect("/auth/me without a session", 401, http(f"{base}/auth/me")[0])
    s, h, body = http(f"{base}/auth/login?next=/annotate/")
    expect("/auth/login shows the sign-in form", 200, s)
    expect("…with a password field and the page to return to", True, b"name=password" in body and b"value='/annotate/'" in body)
    expect("…and cannot be framed", "DENY", h.get("X-Frame-Options"))
    form = {"Content-Type": "application/x-www-form-urlencoded", "Origin": base, "Sec-Fetch-Site": "same-origin"}
    bad = urllib.parse.urlencode({"user": "e2e-nobody", "password": "not a real password", "next": "/annotate/"}).encode()
    s, h, body = http(f"{base}/auth/login", form, "POST", bad)
    expect("a wrong password is refused", 401, s)
    expect("…with no session", True, "Set-Cookie" not in h and b"Wrong username or password" in body)
    s, h, _ = http(f"{base}/auth/login", dict(form, Origin="https://evil.example", **{"Sec-Fetch-Site": "cross-site"}), "POST", bad)
    expect("a sign-in form posted from another site is refused", 403, s)
    expect("a made-up invite link is refused", 400, http(f"{base}/auth/invite?t=bogus.bogus")[0])
    s, h, body = http(f"{base}/auth/login/google?next=/annotate/")
    if s == 404:
        print("  NOTE Google sign-in is not switched on (optional); its checks are skipped")
    else:
        expect("/auth/login/google starts the Google flow", 302, s)
        loc = h.get("Location", "")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).query))
        expect("…with PKCE S256, nonce and state", True, q.get("code_challenge_method") == "S256" and bool(q.get("nonce")) and bool(q.get("state")))
        expect("…and the registered callback", True, q.get("redirect_uri", "").endswith("/auth/callback/google"))
    # spoofed identity headers on the raw CouchDB route must not authenticate anyone
    s, _, body = http(f"{base}/_session", {"X-Auth-CouchDB-UserName": "admin", "X-Auth-CouchDB-Roles": "_admin",
                                           "X-Auth-CouchDB-Token": "0" * 64})
    who = json.loads(body or b"{}").get("userCtx", {}) if s == 200 else {}
    expect("spoofed proxy headers on the CouchDB route are ignored", True, not who.get("name") and "_admin" not in who.get("roles", []), f"(HTTP {s})")
    expect("existing routes: /health", 200, http(f"{base}/health")[0])


def signed_in(base, couch_conf):
    cc = {}
    for line in open(couch_conf):
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.strip().split("=", 1)
            cc[k] = v
    couch, admin_pw, secret = cc["COUCH_URL"], cc["COUCHDB_ADMIN_PASSWORD"], cc["COUCH_PROXY_SECRET"]

    def admin_get(db, docid):
        import base64
        r = urllib.request.Request(f"{couch}/{db}/{urllib.parse.quote(docid, safe='')}",
                                   headers={"Authorization": "Basic " + base64.b64encode(f"admin:{admin_pw}".encode()).decode()})
        try:
            return json.load(urllib.request.urlopen(r))
        except urllib.error.HTTPError:
            return None

    def login(email):
        s, h, _ = http(f"{base}/auth/login/google?next=/annotate/")
        s, h, _ = http(h["Location"] + "&" + urllib.parse.urlencode({"as": email}))
        s, h, body = http(h["Location"])
        return s, h.get("Set-Cookie", "").split(";")[0], h

    def pw_login(user, pw):
        f = urllib.parse.urlencode({"user": user, "password": pw, "next": "/annotate/"}).encode()
        s, h, _ = http(f"{base}/auth/login", {"Content-Type": "application/x-www-form-urlencoded", "Origin": base,
                                              "Sec-Fetch-Site": "same-origin"}, "POST", f)
        return s, h.get("Set-Cookie", "").split(";")[0], h

    from local_stack import TEST_PASSWORD
    print("signed in:")
    s, c_ann, h = pw_login("idris", TEST_PASSWORD)
    expect("annotator signs in with her password", 303, s, h.get("Location", ""))
    expect("…session cookie is __Host-, Secure, HttpOnly, SameSite=Lax", True,
           all(x in h.get("Set-Cookie", "") for x in ["__Host-lnq_session=", "Secure", "HttpOnly", "SameSite=Lax"]))
    s, c_g, h = login("idris@example.test")
    expect("…or with Google", 302, s, h.get("Location", ""))
    expect("…and both sessions are idris", True, all(
        json.loads(http(f"{base}/auth/me", {"Cookie": c, "Sec-Fetch-Mode": "cors"})[2] or b"{}").get("user") == "idris" for c in (c_ann, c_g)))
    s, c_view, _ = login("viewer@example.test")
    s, c_dev, _ = login("devonly@example.test")
    s, c_none, h = login("stranger@example.test")
    expect("an account not on the list is refused", 403, s)
    expect("…and gets no session", "", c_none)

    A = {"Cookie": c_ann, "Sec-Fetch-Mode": "cors"}
    expect("the worklist page loads", 200, http(f"{base}/annotate/lnq-annotate-worklist.html", {"Cookie": c_ann})[0])
    s, _, body = http(f"{base}/annotate/config.json", A)
    cfg = json.loads(body)
    expect("config.json is production's (lnq, not dev, no user)", True, cfg.get("db") == "lnq" and not cfg.get("dev") and "user" not in cfg)
    s, _, body = http(f"{base}/auth/me?for=/annotate/", A)
    me = json.loads(body)
    expect("/auth/me says idris can write lnq", True, me.get("user") == "idris" and me["app"]["can_write"])
    expect("payload index", 200, http(f"{base}/annotate/payloads/ct_lymph_nodes/v1/index.json", A)[0])
    s, h, _ = http(f"{base}/annotate/data/ct_lymph_nodes/nrrd/MED_LYMPH_001_0000.nrrd", dict(A, Range="bytes=0-99"))
    expect("the CT is served", [200, 206], s)
    expect("…not gzip-recompressed", True, h.get("Content-Encoding") in (None, "", "identity"))
    expect("the NIH mask next to it is NOT", 404, http(f"{base}/annotate/data/ct_lymph_nodes/nrrd/MED_LYMPH_001.nrrd", A)[0])
    expect("nor anything else in the data tree", 404, http(f"{base}/annotate/data/ct_lymph_nodes/qc/", A)[0])
    expect("path traversal out of payloads", [400, 404], http(f"{base}/annotate/payloads/..%2f..%2fidc/ct_lymph_nodes/nrrd/MED_LYMPH_001.nrrd", A)[0])
    s, _, body = http(f"{base}/annotate/couch/_all_docs?limit=1", A)
    expect("_all_docs through the app route", 200, s)

    # a real write as idris: the doc id has a ':' (encoded), created_by must be enforced
    tag = str(int(time.time() * 1000))
    doc_id = f"annotation:e2e.{tag}.v001"
    doc = {"_id": doc_id, "type": "Annotation", "name": "e2e", "created_at": "2026-11-23T00:00:00Z", "created_by": "idris",
           "version": 1, "predecessor": None, "project_id": "project:00000000-0000-4000-a000-000000000001",
           "case_id": "MED_LYMPH_001", "status": "in_progress", "producer": {"kind": "manual", "label": "e2e"}, "seg_ref": None}
    W = dict(A, **{"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
    url = f"{base}/annotate/couch/{urllib.parse.quote(doc_id, safe='')}"
    s, _, body = http(url, W, "PUT", json.dumps(doc).encode())
    expect("annotator saves an Annotation", 201, s, body[:120].decode())
    stored = admin_get("lnq", doc_id)
    expect("…stored under the right id in lnq (not lnq-dev)", True, bool(stored) and stored["created_by"] == "idris")
    expect("…and not in lnq-dev", None, admin_get("lnq-dev", doc_id))
    forged = dict(doc, _id=doc_id.replace("v001", "v002"), created_by="pieper")
    s, _, body = http(url.replace("v001", "v002"), W, "PUT", json.dumps(forged).encode())
    expect("annotator cannot save as someone else", 403, s, body[:100].decode())
    s, _, _ = http(url, W, "PUT", json.dumps(dict(doc, _rev=stored["_rev"])).encode())
    expect("annotator cannot overwrite a saved Annotation", 403, s)
    s, _, _ = http(f"{url}?rev={stored['_rev']}", W, "DELETE")
    expect("annotator cannot delete", 403, s)
    coh = {"_id": f"cohort:e2e-{tag}", "type": "Cohort", "name": "x", "created_at": "2026-11-23T00:00:00Z", "created_by": "idris",
           "version": 1, "predecessor": None, "sources": [{"kind": "local-uri", "value": "x"}]}
    s, _, _ = http(f"{base}/annotate/couch/{urllib.parse.quote(coh['_id'], safe='')}", W, "PUT", json.dumps(coh).encode())
    expect("annotator cannot write a Cohort", 403, s)
    # spoofing: a signed-in annotator adds _admin to the roles header
    spoof = dict(W, **{"X-Auth-CouchDB-Roles": "_admin", "X-Auth-CouchDB-UserName": "admin",
                       "X-Auth-CouchDB-Token": hmac.new(secret.encode(), b"admin", hashlib.sha256).hexdigest()})
    s, _, _ = http(f"{base}/annotate/couch/{urllib.parse.quote(coh['_id'], safe='')}", spoof, "PUT", json.dumps(coh).encode())
    expect("spoofed _admin headers (even with a valid token) do not make an admin", 403, s)
    s, _, body = http(f"{base}/_session", {"X-Auth-CouchDB-UserName": "admin", "X-Auth-CouchDB-Roles": "_admin",
                                           "X-Auth-CouchDB-Token": hmac.new(secret.encode(), b"admin", hashlib.sha256).hexdigest()})
    who = json.loads(body or b"{}").get("userCtx", {}) if s == 200 else {}
    expect("…nor on the raw CouchDB route", True, "_admin" not in who.get("roles", []), f"(HTTP {s}, {who})")
    expect("CouchDB endpoints other than docs/_all_docs are refused", 403, http(f"{base}/annotate/couch/_changes", A)[0])
    expect("…including the design doc", 403, http(f"{base}/annotate/couch/_design/lnq", A)[0])
    expect("cross-site writes are refused", 403,
           http(url.replace("v001", "v003"), dict(W, **{"Sec-Fetch-Site": "cross-site"}), "PUT", json.dumps(dict(doc, _id=doc_id.replace("v001", "v003"))).encode())[0])

    V = {"Cookie": c_view, "Sec-Fetch-Mode": "cors"}
    expect("viewer reads production", 200, http(f"{base}/annotate/couch/{urllib.parse.quote(doc_id, safe='')}", V)[0])
    s, _, body = http(f"{base}/auth/me?for=/annotate/", V)
    expect("/auth/me says the viewer cannot write", False, json.loads(body)["app"]["can_write"])
    vd = dict(doc, _id=f"annotation:e2e.{tag}.viewer", created_by="pieper")
    s, _, _ = http(f"{base}/annotate/couch/{urllib.parse.quote(vd['_id'], safe='')}", dict(V, **{"Content-Type": "application/json"}), "PUT", json.dumps(vd).encode())
    expect("viewer cannot write production", 403, s)
    dd = dict(doc, _id=f"annotation:e2e.{tag}.dev", created_by="pieper")
    s, _, _ = http(f"{base}/annotate-dev/couch/{urllib.parse.quote(dd['_id'], safe='')}", dict(V, **{"Content-Type": "application/json"}), "PUT", json.dumps(dd).encode())
    expect("…but practises in lnq-dev", 201, s)
    expect("…which landed in lnq-dev", True, bool(admin_get("lnq-dev", dd["_id"])))

    D = {"Cookie": c_dev, "Sec-Fetch-Mode": "cors"}
    expect("a dev-only account cannot open production", 403, http(f"{base}/annotate/config.json", D)[0])
    expect("…but can open practice", 200, http(f"{base}/annotate-dev/config.json", D)[0])
    s, h, _ = http(f"{base}/auth/logout?next=/auth/", A)
    expect("sign out clears the cookie", True, "Max-Age=0" in h.get("Set-Cookie", ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--couch-conf")
    ap.add_argument("--anonymous-only", action="store_true")
    a = ap.parse_args()
    base = a.base.rstrip("/")
    anonymous(base)
    if not a.anonymous_only:
        if not a.couch_conf:
            sys.exit("--couch-conf (the LOCAL CouchDB) is needed for the signed-in checks")
        signed_in(base, a.couch_conf)
    print("all passed" if not FAILS else f"FAILED: {len(FAILS)}: {FAILS}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
