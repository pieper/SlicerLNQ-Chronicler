#!/usr/bin/env python3
"""Run the production sign-in stack on this machine, for end-to-end tests:

  password sign-in, and fake Google (fake_google.py)  ->  lnq-auth (lnq_auth.py)
  ->  Caddy with ops/lnq-auth/Caddyfile  ->  a LOCAL CouchDB with proxy authentication (never lnq-chronicle)

  python3 ops/lnq-auth/e2e/local_stack.py --couch-conf LOCAL.conf --caddy /path/to/caddy \
      --app-root SlicerLNQ/web/dist/annotate --work DIR [--port 8443]

LOCAL.conf needs COUCH_URL (http://127.0.0.1:...), COUCHDB_ADMIN_PASSWORD and COUCH_PROXY_SECRET
(that CouchDB's [chttpd_auth] secret; proxy_use_secret = true). The app root is what
SlicerLNQ/web/build-annotate.ts writes (app/ + config/<app>/config.json). Test accounts
(Google = the fake chooser; idris also has a password, TEST_PASSWORD below):

  idris   password, or Google idris@example.test     lnq-annotator, lnq-dev-annotator
  pieper  Google viewer@example.test                 lnq-viewer, lnq-dev-annotator
  devonly Google devonly@example.test                lnq-dev-annotator
          Google stranger@example.test               (not on the list)

Ctrl-C stops everything.
"""
import argparse
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
AUTH_DIR = os.path.dirname(HERE)
TEST_PASSWORD = "local stack test password"     # idris, LOCAL stack only


def conf_of(path):
    out = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--couch-conf", required=True)
    ap.add_argument("--caddy", required=True)
    ap.add_argument("--app-root", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--payloads", default=os.path.expanduser("~/lnq-data/web-payloads"))
    ap.add_argument("--ct-root", default=os.path.expanduser("~/lnq-data/idc"))
    ap.add_argument("--port", type=int, default=8443)
    ap.add_argument("--auth-port", type=int, default=8789)
    ap.add_argument("--google-port", type=int, default=8790)
    a = ap.parse_args()
    cc = conf_of(a.couch_conf)
    couch = cc["COUCH_URL"]
    if not couch.startswith("http://127.0.0.1:") and not couch.startswith("http://localhost:"):
        sys.exit(f"refusing: {couch} is not a local CouchDB")
    os.makedirs(a.work, exist_ok=True)
    site = f"http://localhost:{a.port}"
    client_id, client_secret = "local-test.apps.example", secrets.token_urlsafe(16)
    users = {"users": [
        {"email": "idris@example.test", "user": "idris", "name": "Tagwa Idris (test)", "roles": ["lnq-annotator", "lnq-dev-annotator"]},
        {"email": "viewer@example.test", "user": "pieper", "name": "Steve Pieper (test)", "roles": ["lnq-viewer", "lnq-dev-annotator"]},
        {"email": "devonly@example.test", "user": "devonly", "name": "Dev Only (test)", "roles": ["lnq-dev-annotator"]},
    ]}
    with open(f"{a.work}/users.json", "w") as f:
        json.dump(users, f, indent=1)
    auth_conf = {
        "listen": f"127.0.0.1:{a.auth_port}", "public_url": site, "cookie_secure": True,
        "google": {"client_id": client_id, "client_secret": client_secret,
                   "authorization_endpoint": f"http://localhost:{a.google_port}/authorize",
                   "token_endpoint": f"http://127.0.0.1:{a.google_port}/token"},
        "cookie_secret": secrets.token_urlsafe(48), "couch_proxy_secret": cc["COUCH_PROXY_SECRET"],
        "users_file": f"{a.work}/users.json", "session_days": 7, "password_file": f"{a.work}/state/passwords.json",
        "apps": json.load(open(f"{AUTH_DIR}/lnq-auth.example.json"))["apps"],
    }
    with open(f"{a.work}/lnq-auth.json", "w") as f:
        json.dump(auth_conf, f, indent=1)
    os.chmod(f"{a.work}/lnq-auth.json", 0o600)
    sys.path.insert(0, AUTH_DIR)
    import lnq_auth
    lnq_auth.Passwords(auth_conf["password_file"], lnq_auth.PBKDF2_ITERATIONS).set("idris", TEST_PASSWORD)
    env = dict(os.environ, LNQ_SITE=site, LNQ_AUTH=f"127.0.0.1:{a.auth_port}", LNQ_COUCH=couch.split("://", 1)[1].rstrip("/"),
               LNQ_APP_ROOT=os.path.abspath(a.app_root), LNQ_PAYLOADS=a.payloads, LNQ_CT_ROOT=a.ct_root,
               LNQ_ACCESS_LOG=f"{a.work}/access.log", LNQ_DICOMWEB="127.0.0.1:9", LNQ_AUTH_CONF=f"{a.work}/lnq-auth.json",
               XDG_DATA_HOME=f"{a.work}/caddy-data", XDG_CONFIG_HOME=f"{a.work}/caddy-config")
    procs = []

    def start(name, cmd):
        log = open(f"{a.work}/{name}.log", "w")
        procs.append((name, subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)))

    # '=' forms: a random secret may start with '-', which argparse would take for an option
    start("fake-google", [sys.executable, f"{AUTH_DIR}/fake_google.py", "--port", str(a.google_port), f"--client-id={client_id}",
                          f"--client-secret={client_secret}", "--account", "idris@example.test", "--account", "viewer@example.test",
                          "--account", "devonly@example.test", "--account", "stranger@example.test"])
    start("lnq-auth", [sys.executable, f"{AUTH_DIR}/lnq_auth.py"])
    start("caddy", [a.caddy, "run", "--config", f"{AUTH_DIR}/Caddyfile", "--adapter", "caddyfile"])
    for _ in range(60):
        try:
            urllib.request.urlopen(f"{site}/health", timeout=1).read()
            urllib.request.urlopen(f"http://127.0.0.1:{a.auth_port}/auth/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.25)
    else:
        for n, p in procs:
            print(n, "exit", p.poll())
        sys.exit(f"stack did not come up; logs in {a.work}")
    print(f"LOCAL STACK UP  {site}/auth/  ->  {site}/annotate/  and  {site}/annotate-dev/   (couch {couch}; logs {a.work})", flush=True)

    def stop(*_):
        for _, p in procs:
            p.terminate()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while True:
        for n, p in procs:
            if p.poll() is not None:
                print(f"{n} exited ({p.returncode}); see {a.work}/{n}.log", flush=True)
                stop()
        time.sleep(1)


if __name__ == "__main__":
    main()
