#!/usr/bin/env bash
# Deploy LNQ Annotate + its sign-in service (lnq-auth) to lnq-chronicle, one step at a time, from the Mac.
# Every step is idempotent and says what it changes. Order (docs/lnq-annotate-deploy.md):
#
#   ops/lnq-auth/deploy.sh preflight   read-only: conf, users file, server disk, CTs vs payloads, versions
#   ops/lnq-auth/deploy.sh backup      install ops/lnq-backup (+ timers) and take a backup NOW
#   ops/lnq-auth/deploy.sh auth        install/refresh the lnq-auth service (password sign-in; Google too if GOOGLE_* are set)
#   ops/lnq-auth/deploy.sh users       (re)install just the users file (no restart needed)
#   ops/lnq-auth/deploy.sh invite USER print a one-time link for USER to set (or reset) their password
#   ops/lnq-auth/deploy.sh revoke USER delete USER's password (their sessions end; a new invite lets them back)
#   ops/lnq-auth/deploy.sh accounts    who is on the list and who has set a password
#   ops/lnq-auth/deploy.sh couch       CouchDB: proxy auth on, _security, validator -> RESTARTS CouchDB
#   ops/lnq-auth/deploy.sh app         copy web/dist/annotate and the payloads to the server
#   ops/lnq-auth/deploy.sh payloads    copy only the payloads (meta, model codes, the CT slab files: ~9 GB the first time)
#   ops/lnq-auth/deploy.sh caddy       install ops/lnq-auth/Caddyfile (old one kept), validate, reload
#   ops/lnq-auth/deploy.sh verify      anonymous checks against production (nothing written)
#   ops/lnq-auth/deploy.sh rollback-caddy   put the previous Caddyfile back
#
# Reads ./chronicle.conf (SSH_KEY, SSH_USER, FLOATING_IP, DOMAIN_NAME, COUCHDB_ADMIN_PASSWORD, and
# optionally GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET). Secrets go over ssh straight into
# root/lnq-auth-only files; they are never echoed. An invite link is printed only to this terminal:
# send it to that person yourself (it works once, for 72 hours).
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT=$(pwd)
CONF="${CHRONICLE_CONF:-$ROOT/chronicle.conf}"
# shellcheck disable=SC1090
source "$CONF"
: "${SSH_KEY:?}" "${SSH_USER:?}" "${FLOATING_IP:?}" "${DOMAIN_NAME:?}" "${COUCHDB_ADMIN_PASSWORD:?}"
USERS_FILE="${LNQ_AUTH_USERS:-$ROOT/lnq-auth-users.json}"
WEB="${LNQ_WEB:-$ROOT/../SlicerLNQ/web}"
PAYLOADS="${LNQ_PAYLOADS:-$HOME/lnq-data/web-payloads}"
SSH=(ssh -i "$SSH_KEY" -o BatchMode=yes -o ConnectTimeout=20 "$SSH_USER@$FLOATING_IP")
RSYNC_SSH="ssh -i $SSH_KEY -o BatchMode=yes"
BASE="https://$DOMAIN_NAME"
ADMIN="admin:${COUCHDB_ADMIN_PASSWORD}"
say() { printf '\n== %s\n' "$*"; }
remote() { "${SSH[@]}" "$@"; }
# put_secret LOCAL_FILE REMOTE_PATH OWNER MODE: atomic install over ssh, nothing echoed
put_secret() {
  remote "sudo sh -c 'umask 077; cat > \"$2.new\" && chown $3 \"$2.new\" && chmod $4 \"$2.new\" && mv \"$2.new\" \"$2\"'" < "$1"
}
couch_cfg() {  # couch_cfg SECTION KEY [JSON_VALUE]  (admin, over https)
  if [ $# -eq 3 ]; then
    curl -fsS -u "$ADMIN" -X PUT "$BASE/_node/_local/_config/$1/$2" -H 'Content-Type: application/json' --data-binary "$3" >/dev/null
  else
    curl -sS -u "$ADMIN" "$BASE/_node/_local/_config/$1/$2"
  fi
}

preflight() {
  say "local files"
  for f in ops/lnq-auth/lnq_auth.py ops/lnq-auth/lnq-auth.service ops/lnq-auth/Caddyfile; do [ -f "$f" ] || { echo "missing $f"; exit 1; }; done
  [ -n "${GOOGLE_CLIENT_ID:-}" ] && [ -n "${GOOGLE_CLIENT_SECRET:-}" ] && echo "  Google client: set (offered next to password sign-in)" || echo "  Google client: not set (optional; password sign-in only)"
  if [ -f "$USERS_FILE" ]; then
    check_users "$USERS_FILE" | sed 's/^/  users file:/'
  else
    echo "  users file: NOT FOUND ($USERS_FILE; copy ops/lnq-auth/users.example.json) — nobody can sign in until it is installed ('users') and they have set a password ('invite')"
  fi
  [ -f "$WEB/dist/annotate/app/lnq-annotate.js" ] && echo "  app build: $(cat "$WEB/dist/annotate/app/version.json")" || echo "  app build: none (deno run -A --config web/deno.json web/build-annotate.ts --prod-config ...)"
  [ -f "$WEB/dist/annotate/config/annotate/config.json" ] && echo "  production config: present" || echo "  production config: MISSING (bin/setup-annotate-projects.py --prod ... --out, then rebuild with --prod-config)"
  say "server (read-only)"
  remote 'df -h / /media/share/LNQ-data | sed 1d; python3 --version; caddy version | cut -d" " -f1; curl -s http://127.0.0.1:5984/_up; echo; apt list --upgradable 2>/dev/null | grep -c upgradable | sed "s/^/  pending updates: /"; [ -f /var/run/reboot-required ] && echo "  REBOOT REQUIRED" || true; systemctl is-active lnq-auth 2>/dev/null | sed "s/^/  lnq-auth: /" || true'
  say "CTs on the server vs the payloads (size per case)"
  local sizes; sizes=$(mktemp)
  python3 - "$PAYLOADS/ct_lymph_nodes/v1" > "$sizes" <<'PY'
import json, os, sys
d = sys.argv[1]
for c in json.load(open(f"{d}/index.json"))["cases"]:
    m = json.load(open(f"{d}/{c['case_id']}/meta.json"))
    print(m["ct"]["size"], os.path.basename(m["ct"]["url"]))
PY
  remote 'cd /media/share/LNQ-data/idc/ct_lymph_nodes/nrrd && while read s f; do t=$(stat -c %s "$f" 2>/dev/null || echo missing); [ "$t" = "$s" ] || echo "  MISMATCH $f: payload says $s, server has $t"; done; echo "  checked"' < "$sizes"
  rm -f "$sizes"
}

backup() {
  [ -d ops/lnq-backup ] || { echo "ops/lnq-backup is not there yet"; exit 1; }
  say "install ops/lnq-backup"
  COPYFILE_DISABLE=1 tar -C ops/lnq-backup --exclude __pycache__ --exclude '._*' -cf - . | remote 'sudo mkdir -p /opt/lnq-backup && sudo tar -C /opt/lnq-backup -xf - && sudo chown -R root:root /opt/lnq-backup'
  local tmp; tmp=$(mktemp); chmod 600 "$tmp"
  printf 'COUCH_URL=http://127.0.0.1:5984\nCOUCHDB_ADMIN_PASSWORD=%s\n' "$COUCHDB_ADMIN_PASSWORD" > "$tmp"
  remote 'sudo mkdir -p /etc/lnq-ops && sudo chmod 700 /etc/lnq-ops'
  put_secret "$tmp" /etc/lnq-ops/couch-admin.conf root:root 600
  rm -f "$tmp"
  remote 'sudo sh -s' < ops/lnq-backup/install-remote.sh
}

# check_users FILE: the users file is valid (user names, no template placeholders); prints a summary
check_users() {
  python3 - "$1" <<'PY'
import json, re, sys
u = json.load(open(sys.argv[1]))["users"]
bad = [x.get("user") for x in u if not re.match(r"^[a-z][a-z0-9_.-]{0,63}$", str(x.get("user", "")))
       or (x.get("email") and ("@" not in x["email"] or "_EMAIL" in x["email"]))]
if bad:
    sys.exit(f"  REFUSING: {sys.argv[1]}: bad user name or placeholder email for {bad}")
print(f" {len(u)} account(s): " + ", ".join(f"{x['user']} {x.get('roles')}" for x in u))
PY
}

# on_server_cli ARGS...: run lnq_auth.py's command line on the server as the service user
on_server_cli() {
  remote "sudo -u lnq-auth env LNQ_AUTH_CONF=/etc/lnq-auth/lnq-auth.json /usr/bin/python3 -I /opt/lnq-auth/lnq_auth.py $*"
}

auth() {
  # Password sign-in works as soon as this has run, the users file is installed and a person has
  # used their invite link. Google is optional: set GOOGLE_* in chronicle.conf and re-run 'auth'.
  if [ -z "${GOOGLE_CLIENT_ID:-}" ] || [ -z "${GOOGLE_CLIENT_SECRET:-}" ]; then
    echo "  Google client not in chronicle.conf: password sign-in only"
  fi
  say "CouchDB proxy secret"
  local secret; secret=$(couch_cfg chttpd_auth secret | python3 -c 'import sys,json; v=json.load(sys.stdin); print(v if isinstance(v,str) else "")' 2>/dev/null || true)
  if [ ${#secret} -lt 16 ]; then
    secret=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
    couch_cfg chttpd_auth secret "\"$secret\""
    echo "  generated a new [chttpd_auth] secret (existing CouchDB cookie sessions, e.g. Fauxton, sign out)"
  else
    echo "  using CouchDB's existing [chttpd_auth] secret"
  fi
  say "lnq-auth service"
  remote 'id lnq-auth >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin lnq-auth; sudo mkdir -p /opt/lnq-auth /etc/lnq-auth; sudo chown root:lnq-auth /etc/lnq-auth; sudo chmod 750 /etc/lnq-auth'
  remote 'sudo tee /opt/lnq-auth/lnq_auth.py >/dev/null && sudo chmod 644 /opt/lnq-auth/lnq_auth.py' < ops/lnq-auth/lnq_auth.py
  remote 'sudo tee /etc/systemd/system/lnq-auth.service >/dev/null' < ops/lnq-auth/lnq-auth.service
  # Keep the session-signing secret across redeploys, so updating the service neither signs anyone
  # out nor voids invite links already sent. ROTATE_COOKIE_SECRET=1 makes a new one (everyone signs in again).
  local cookie=""
  if [ "${ROTATE_COOKIE_SECRET:-0}" != 1 ]; then
    cookie=$(remote 'sudo python3 -c "import json; print(json.load(open(\"/etc/lnq-auth/lnq-auth.json\")).get(\"cookie_secret\", \"\"))" 2>/dev/null' || true)
  fi
  if [ ${#cookie} -ge 32 ]; then echo "  keeping the existing session secret (sessions and invite links stay valid)"; else cookie=""; echo "  new session secret: everyone signs in again"; fi
  local tmp; tmp=$(mktemp); chmod 600 "$tmp"
  SECRET="$secret" COOKIE="$cookie" GID_="${GOOGLE_CLIENT_ID:-}" GSEC="${GOOGLE_CLIENT_SECRET:-}" DOMAIN="$DOMAIN_NAME" python3 - "$tmp" <<'PY'
import json, os, secrets, sys
c = json.load(open("ops/lnq-auth/lnq-auth.example.json"))
c.pop("$comment", None)
c["public_url"] = "https://" + os.environ["DOMAIN"]
c["google"] = {"client_id": os.environ["GID_"], "client_secret": os.environ["GSEC"]} if os.environ["GID_"] and os.environ["GSEC"] else {}
c["couch_proxy_secret"] = os.environ["SECRET"]
c["cookie_secret"] = os.environ["COOKIE"] or secrets.token_urlsafe(48)
json.dump(c, open(sys.argv[1], "w"), indent=1)
PY
  put_secret "$tmp" /etc/lnq-auth/lnq-auth.json lnq-auth:lnq-auth 600
  rm -f "$tmp"
  if [ -f "$USERS_FILE" ]; then
    users
  elif remote 'sudo test -f /etc/lnq-auth/users.json'; then
    echo "  no local $USERS_FILE: keeping the users file already on the server"
  else
    say "users file: none yet ($USERS_FILE), installing an empty allowlist (nobody can sign in)"
    local empty; empty=$(mktemp); echo '{"users": []}' > "$empty"
    put_secret "$empty" /etc/lnq-auth/users.json root:lnq-auth 640
    rm -f "$empty"
  fi
  remote 'sudo systemctl daemon-reload && sudo systemctl enable lnq-auth >/dev/null 2>&1 && sudo systemctl restart lnq-auth && sleep 1 && curl -fsS http://127.0.0.1:8789/auth/healthz && echo " lnq-auth up" && sudo journalctl -u lnq-auth -n 3 --no-pager'
  accounts
}

users() {
  [ -f "$USERS_FILE" ] || { echo "missing $USERS_FILE (copy ops/lnq-auth/users.example.json)"; exit 1; }
  check_users "$USERS_FILE" | sed 's/^/ /'
  [ "${PIPESTATUS[0]}" = 0 ] || exit 1
  say "users file -> /etc/lnq-auth/users.json"
  put_secret "$USERS_FILE" /etc/lnq-auth/users.json root:lnq-auth 640
}

valid_user() {
  [[ "${1:-}" =~ ^[a-z][a-z0-9_.-]{0,63}$ ]] || { echo "usage: $0 ${2:-invite} USER   (a user name from the users file, e.g. idris)"; exit 2; }
}

invite() {
  valid_user "${1:-}" invite
  say "invite link for $1 (send it to them yourself; it works once, for 72 hours)"
  on_server_cli invite "$1"
}

revoke() {
  valid_user "${1:-}" revoke
  say "revoke $1's password"
  on_server_cli revoke "$1"
}

accounts() {
  say "accounts on the server"
  on_server_cli list
}

couch() {
  say "CouchDB: proxy authentication"
  couch_cfg chttpd_auth proxy_use_secret '"true"'
  couch_cfg chttpd authentication_handlers '"{chttpd_auth, cookie_authentication_handler}, {chttpd_auth, proxy_authentication_handler}, {chttpd_auth, default_authentication_handler}"'
  say "_security: who may read each database (admins always can)"
  for pair in "lnq lnq-annotator lnq-viewer" "lnq-dev lnq-dev-annotator lnq-dev-viewer"; do
    set -- $pair
    curl -fsS -u "$ADMIN" -X PUT "$BASE/$1/_security" -H 'Content-Type: application/json' \
      --data-binary "{\"admins\":{\"roles\":[\"_admin\"]},\"members\":{\"roles\":[\"_admin\",\"$2\",\"$3\"]}}" >/dev/null
    echo "  $1: members _admin (as before) + $2, $3"
  done
  say "validator (writer-role gate) -> lnq-dev, then lnq"
  bin/deploy-design.sh lnq-dev >/dev/null && echo "  lnq-dev ok"
  bin/deploy-design.sh lnq >/dev/null && echo "  lnq ok"
  say "restart CouchDB (auth handlers are read at start; a few seconds of downtime)"
  remote 'sudo systemctl restart couchdb; for i in $(seq 1 60); do curl -fsS http://127.0.0.1:5984/_up >/dev/null 2>&1 && break; sleep 1; done; curl -s http://127.0.0.1:5984/_up; echo'
  curl -fsS -u "$ADMIN" "$BASE/lnq" >/dev/null && echo "  admin access over https: ok"
  remote 'systemctl is-active lnq-dicomweb | sed "s/^/  lnq-dicomweb: /"'
}

app() {
  [ -f "$WEB/dist/annotate/app/lnq-annotate.js" ] || { echo "build first: deno run -A --config web/deno.json web/build-annotate.ts --prod-config ..."; exit 1; }
  [ -f "$WEB/dist/annotate/config/annotate/config.json" ] || echo "  note: no production config in the build; only /annotate-dev/ will work"
  say "configs name projects that exist in their databases"
  local cfg db
  for pair in "annotate lnq" "annotate-dev lnq-dev"; do
    set -- $pair
    cfg="$WEB/dist/annotate/config/$1/config.json"
    [ -f "$cfg" ] || continue
    python3 - "$cfg" "$2" "$BASE" "$ADMIN" <<'PY' || exit 1
import base64, json, sys, urllib.parse, urllib.request
cfg, db, base, admin = sys.argv[1:5]
c = json.load(open(cfg))
if c["db"] != db:
    sys.exit(f"  {cfg}: db is {c['db']}, expected {db}")
h = {"Authorization": "Basic " + base64.b64encode(admin.encode()).decode()}
# the main round's projects, then every reader study's (config.readers[user].projects)
checks = list(c["projects"].items()) + [(a, p) for r in (c.get("readers") or {}).values() for a, p in r["projects"].items()]
for a, p in checks:
    try:
        d = json.load(urllib.request.urlopen(urllib.request.Request(f"{base}/{db}/{urllib.parse.quote(p['project_id'], safe='')}", headers=h)))
    except Exception as e:
        sys.exit(f"  REFUSING: {a} project {p['project_id']} is not in {db} ({e}); was this config built against a test CouchDB?")
    if d.get("type") != "Project" or d.get("anatomy", a) != a:
        sys.exit(f"  REFUSING: {p['project_id']} in {db} is not the {a} project")
print(f"  {db}: {len(checks)} projects found ({len(c.get('readers') or {})} reader studies), {len(c['cases'])} cases")
PY
  done
  say "app -> /srv/lnq-annotate"
  remote 'sudo mkdir -p /srv/lnq-annotate && sudo chown -R '"$SSH_USER"' /srv/lnq-annotate'
  rsync -a --delete -e "$RSYNC_SSH" "$WEB/dist/annotate/" "$SSH_USER@$FLOATING_IP:/srv/lnq-annotate/"
  remote 'sudo chown -R root:root /srv/lnq-annotate && sudo chmod -R a+rX,go-w /srv/lnq-annotate && cat /srv/lnq-annotate/app/version.json'
  payloads
}

payloads() {
  say "payloads -> /media/share/LNQ-data/web-payloads (only the built per-case files)"
  remote 'sudo mkdir -p /media/share/LNQ-data/web-payloads && sudo chown -R '"$SSH_USER"' /media/share/LNQ-data/web-payloads'
  # *.bin: the CT as slabs (SlicerLNQ web/worker/ct_slabs.py); the app falls back to the CT NRRD without them.
  # Never the anatomy (anatomy.json, anat-*.nrrd, anatomy-index.json): ops/segmentator/ts_runner.py publishes it
  # on the share itself, and the Mac's copies (pull-anatomy) can be older than the share's.
  rsync -a --info=stats1 -e "$RSYNC_SSH" --exclude='anatomy.json' --exclude='anat-*.nrrd' --exclude='anatomy-index.json' \
    --include='*/' --include='*.nrrd' --include='*.json' --include='*.bin' --exclude='*' \
    "$PAYLOADS/ct_lymph_nodes" "$SSH_USER@$FLOATING_IP:/media/share/LNQ-data/web-payloads/"
  remote 'sudo chown -R root:root /media/share/LNQ-data/web-payloads && sudo chmod -R a+rX,go-w /media/share/LNQ-data/web-payloads && du -sh /media/share/LNQ-data/web-payloads'
}

caddy() {
  say "Caddyfile"
  local ts; ts=$(date -u +%Y%m%dT%H%M%SZ)
  remote "sudo cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.bak-$ts && echo '  kept /etc/caddy/Caddyfile.bak-$ts'"
  remote 'sudo tee /etc/caddy/Caddyfile.new >/dev/null' < ops/lnq-auth/Caddyfile
  if remote 'sudo caddy validate --config /etc/caddy/Caddyfile.new --adapter caddyfile >/tmp/caddy-validate.log 2>&1'; then
    remote 'sudo mv /etc/caddy/Caddyfile.new /etc/caddy/Caddyfile && sudo systemctl reload caddy && echo "  reloaded"'
  else
    remote 'tail -5 /tmp/caddy-validate.log; sudo rm -f /etc/caddy/Caddyfile.new'
    echo "  validation failed; the running Caddyfile is unchanged"; exit 1
  fi
}

rollback_caddy() {
  remote 'b=$(ls -1t /etc/caddy/Caddyfile.bak-* | head -1); sudo cp "$b" /etc/caddy/Caddyfile && sudo systemctl reload caddy && echo "restored $b"'
}

verify() {
  say "production checks (anonymous only; nothing is written)"
  python3 ops/lnq-auth/e2e/test_stack.py --base "$BASE" --anonymous-only
  printf '  dicomweb: %s\n' "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/dicomweb/studies")"
  printf '  admin CouchDB route: %s\n' "$(curl -s -o /dev/null -w '%{http_code}' -u "$ADMIN" "$BASE/lnq")"
  echo "  sign in at $BASE/auth/ (first time: $0 invite <user> prints that person's set-a-password link)"
}

case "${1:-}" in
  preflight) preflight ;;
  backup) backup ;;
  auth) auth ;;
  users) users ;;
  couch) couch ;;
  app) app ;;
  payloads) payloads ;;
  caddy) caddy ;;
  verify) verify ;;
  invite) invite "${2:-}" ;;
  revoke) revoke "${2:-}" ;;
  accounts) accounts ;;
  rollback-caddy) rollback_caddy ;;
  *) sed -n '2,21p' "$0"; exit 2 ;;
esac
