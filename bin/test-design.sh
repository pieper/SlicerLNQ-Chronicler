#!/usr/bin/env bash
# SlicerLNQ-Chronicler — smoke-test the validator against a live CouchDB.
# Creates a temp database, deploys _design/lnq into it, runs a sequence of
# accept/reject cases, and tears the database down. Prints OK on success.
#
# Reads ./chronicle.conf for DOMAIN_NAME and COUCHDB_ADMIN_PASSWORD.

set -euo pipefail

cd "$(dirname "$0")/.."

CONFIG_FILE="${CHRONICLE_CONF:-./chronicle.conf}"
[ -f "$CONFIG_FILE" ] || { echo "Missing $CONFIG_FILE" >&2; exit 1; }
# shellcheck disable=SC1090
source "$CONFIG_FILE"

: "${DOMAIN_NAME:?}" "${COUCHDB_ADMIN_PASSWORD:?}"
command -v jq >/dev/null || { echo "jq is required" >&2; exit 1; }

# COUCH_URL (optional, e.g. http://127.0.0.1:5995) points at another CouchDB, such as a local
# throwaway one for tests; otherwise https://$DOMAIN_NAME.
if [ -n "${COUCH_URL:-}" ]; then
  BASE="${COUCH_URL%%://*}://admin:${COUCHDB_ADMIN_PASSWORD}@${COUCH_URL#*://}"
else
  BASE="https://admin:${COUCHDB_ADMIN_PASSWORD}@${DOMAIN_NAME}"
fi
DB="lnq-validator-test-$$"

cleanup() {
  curl -fsS -o /dev/null -X DELETE "$BASE/$DB" 2>/dev/null || true
}
trap cleanup EXIT

echo "Creating temp database '$DB'..."
curl -fsS -X PUT "$BASE/$DB" >/dev/null

echo "Deploying _design/lnq..."
bin/deploy-design.sh "$DB" >/dev/null

# Helpers ----------------------------------------------------------------
fails=0
ok()    { printf '  \xE2\x9C\x93 %s\n' "$1"; }
fail()  { printf '  \xE2\x9C\x97 %s\n' "$1"; fails=$((fails+1)); }

# put DOC_JSON DOCID — returns the HTTP status code (no -f: we want the code on 4xx/5xx).
put_status() {
  local doc="$1" id="$2"
  curl -s -o /dev/null -w '%{http_code}' \
    -X PUT "$BASE/$DB/$id" \
    -H 'Content-Type: application/json' \
    --data-binary "$doc"
}

expect_accept() {
  local doc="$1" id="$2" desc="$3"
  local s; s=$(put_status "$doc" "$id")
  if [ "$s" = "201" ]; then ok "accept: $desc"
  else fail "accept: $desc — expected 201, got $s"
  fi
}

expect_reject() {
  local doc="$1" id="$2" desc="$3"
  local s; s=$(put_status "$doc" "$id")
  if [ "$s" = "403" ]; then ok "reject: $desc"
  else fail "reject: $desc — expected 403, got $s"
  fi
}

now() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

# Test cases -------------------------------------------------------------
echo "Running cases..."

# Valid Cohort v1
COHORT1_ID="cohort:11111111-1111-4111-a111-111111111111"
expect_accept "$(jq -n --arg id "$COHORT1_ID" --arg now "$(now)" '{
  _id: $id, type: "Cohort", name: "Test cohort",
  created_at: $now, created_by: "admin", version: 1, predecessor: null,
  sources: [{kind: "idc-query", value: "collection_id = \"nsclc_radiogenomics\""}]
}')" "$COHORT1_ID" "Cohort v1 (valid)"

# _id prefix mismatch
expect_reject "$(jq -n --arg now "$(now)" '{
  _id: "wrong:prefix", type: "Cohort", name: "X",
  created_at: $now, created_by: "admin", version: 1, predecessor: null,
  sources: [{kind: "idc-query", value: "x"}]
}')" "wrong:prefix" "Cohort with non-cohort _id"

# Missing required field (sources)
expect_reject "$(jq -n --arg now "$(now)" '{
  _id: "cohort:22222222-2222-4222-a222-222222222222", type: "Cohort", name: "X",
  created_at: $now, created_by: "admin", version: 1, predecessor: null
}')" "cohort:22222222-2222-4222-a222-222222222222" "Cohort missing sources"

# v1 with non-null predecessor
expect_reject "$(jq -n --arg now "$(now)" '{
  _id: "cohort:33333333-3333-4333-a333-333333333333", type: "Cohort", name: "X",
  created_at: $now, created_by: "admin", version: 1, predecessor: "cohort:zzz",
  sources: [{kind: "idc-query", value: "x"}]
}')" "cohort:33333333-3333-4333-a333-333333333333" "Cohort v1 with predecessor"

# Mutation attempt: PUT to existing _id (no _rev → 409 conflict, with _rev → 403 immutable)
existing_rev=$(curl -fsS "$BASE/$DB/$COHORT1_ID" | jq -r '._rev')
mutate_doc=$(jq -n --arg id "$COHORT1_ID" --arg rev "$existing_rev" --arg now "$(now)" '{
  _id: $id, _rev: $rev, type: "Cohort", name: "MUTATED",
  created_at: $now, created_by: "admin", version: 1, predecessor: null,
  sources: [{kind: "idc-query", value: "x"}]
}')
expect_reject "$mutate_doc" "$COHORT1_ID" "Cohort mutation (PUT with _rev)"

# Delete attempt
delete_doc=$(jq -n --arg id "$COHORT1_ID" --arg rev "$existing_rev" '{
  _id: $id, _rev: $rev, _deleted: true, type: "Cohort"
}')
expect_reject "$delete_doc" "$COHORT1_ID" "Cohort delete via _deleted"

# v2 with valid predecessor
COHORT2_ID="cohort:44444444-4444-4444-a444-444444444444"
expect_accept "$(jq -n --arg id "$COHORT2_ID" --arg pred "$COHORT1_ID" --arg now "$(now)" '{
  _id: $id, type: "Cohort", name: "Test cohort v2",
  created_at: $now, created_by: "admin", version: 2, predecessor: $pred,
  sources: [{kind: "idc-query", value: "x"}]
}')" "$COHORT2_ID" "Cohort v2 with predecessor"

# Valid Protocol
PROTO_ID="protocol:55555555-5555-4555-a555-555555555555"
expect_accept "$(jq -n --arg id "$PROTO_ID" --arg now "$(now)" '{
  _id: $id, type: "Protocol", name: "LN seg v1",
  created_at: $now, created_by: "admin", version: 1, predecessor: null,
  color_table: [
    {label: 1, name: "Right paratracheal", color: [255, 100, 100],
     code: {scheme: "SCT", value: "59441001", meaning: "Lymph node"}}
  ]
}')" "$PROTO_ID" "Protocol v1 (valid)"

# Protocol with duplicate label
expect_reject "$(jq -n --arg now "$(now)" '{
  _id: "protocol:66666666-6666-4666-a666-666666666666", type: "Protocol", name: "X",
  created_at: $now, created_by: "admin", version: 1, predecessor: null,
  color_table: [
    {label: 1, name: "A", color: [255,0,0], code: {scheme:"SCT",value:"1",meaning:"a"}},
    {label: 1, name: "B", color: [0,255,0], code: {scheme:"SCT",value:"2",meaning:"b"}}
  ]
}')" "protocol:66666666-6666-4666-a666-666666666666" "Protocol with duplicate label"

# Valid Project referencing the Cohort + Protocol
PROJ_ID="project:77777777-7777-4777-a777-777777777777"
expect_accept "$(jq -n --arg id "$PROJ_ID" --arg cid "$COHORT1_ID" --arg pid "$PROTO_ID" --arg now "$(now)" '{
  _id: $id, type: "Project", name: "Test project",
  created_at: $now, created_by: "admin", version: 1, predecessor: null,
  cohort_id: $cid, protocol_id: $pid,
  members: [{user: "admin", role: "admin"}]
}')" "$PROJ_ID" "Project v1 (valid)"

# Project with no admin member
expect_reject "$(jq -n --arg cid "$COHORT1_ID" --arg pid "$PROTO_ID" --arg now "$(now)" '{
  _id: "project:88888888-8888-4888-a888-888888888888", type: "Project", name: "X",
  created_at: $now, created_by: "admin", version: 1, predecessor: null,
  cohort_id: $cid, protocol_id: $pid,
  members: [{user: "bob", role: "annotator"}]
}')" "project:88888888-8888-4888-a888-888888888888" "Project without admin"

# Project with bad role
expect_reject "$(jq -n --arg cid "$COHORT1_ID" --arg pid "$PROTO_ID" --arg now "$(now)" '{
  _id: "project:99999999-9999-4999-a999-999999999999", type: "Project", name: "X",
  created_at: $now, created_by: "admin", version: 1, predecessor: null,
  cohort_id: $cid, protocol_id: $pid,
  members: [{user: "bob", role: "bystander"}]
}')" "project:99999999-9999-4999-a999-999999999999" "Project with bad role"

# Unknown type
expect_reject "$(jq -n --arg now "$(now)" '{
  _id: "weird:1", type: "Weird", name: "X",
  created_at: $now, created_by: "admin", version: 1, predecessor: null
}')" "weird:1" "Unknown type"

# Signed-in (non-admin) writers ------------------------------------------
# Runs when COUCH_PROXY_SECRET is set (the CouchDB [chttpd_auth] secret) and the server has the
# proxy authentication handler enabled, as lnq-auth needs. Identities are made the way lnq-auth
# makes them: X-Auth-CouchDB-UserName / -Roles plus an HMAC-SHA256 token of the name.
if [ -n "${COUCH_PROXY_SECRET:-}" ]; then
  echo "Running signed-in writer cases..."
  RAW="${BASE%%://*}://${BASE#*@}"            # same server, no admin credentials
  WRITER="$DB-annotator"; VIEWER="$DB-viewer"
  curl -fsS -o /dev/null -X PUT "$BASE/$DB/_security" -H 'Content-Type: application/json' \
    --data-binary "$(jq -n --arg w "$WRITER" --arg v "$VIEWER" '{admins:{names:[],roles:[]},members:{names:[],roles:[$w,$v]}}')"
  token() { printf %s "$1" | openssl dgst -sha256 -hmac "$COUCH_PROXY_SECRET" | awk '{print $NF}'; }
  # as USER ROLES METHOD PATH [BODY] -> HTTP status
  as() {
    local u="$1" roles="$2" method="$3" path="$4" body="${5:-}"
    local args=(-s -o /dev/null -w '%{http_code}' -X "$method" "$RAW/$DB/$path"
      -H "X-Auth-CouchDB-UserName: $u" -H "X-Auth-CouchDB-Roles: $roles" -H "X-Auth-CouchDB-Token: $(token "$u")")
    [ -n "$body" ] && args+=(-H 'Content-Type: application/json' --data-binary "$body")
    curl "${args[@]}"
  }
  expect() {  # expect STATUS DESC STATUS_GOT
    if [ "$3" = "$1" ]; then ok "$2"; else fail "$2 — expected $1, got $3"; fi
  }
  ann() {  # ann ID CREATED_BY
    jq -n --arg id "$1" --arg by "$2" --arg now "$(now)" '{
      _id: $id, type: "Annotation", name: "web save", created_at: $now, created_by: $by,
      version: 1, predecessor: null, project_id: "project:00000000-0000-4000-a000-000000000001",
      case_id: "MED_LYMPH_001", status: "in_progress", producer: {kind: "manual", label: "test"},
      seg_ref: {blob_id: "blob:0000000000000000000000000000000000000000000000000000000000000000"}}'
  }
  SHA=$(printf 'hello' | shasum -a 256 | awk '{print $1}')
  BLOB=$(jq -n --arg id "blob:$SHA" --arg sha "$SHA" --arg now "$(now)" '{
    _id: $id, type: "Blob", name: "x.txt", created_at: $now, created_by: "anna", version: 1, predecessor: null,
    sha256: $sha, size: 5, mime_type: "text/plain", locations: [],
    _attachments: {"x.txt": {content_type: "text/plain", data: "aGVsbG8="}}}')

  expect 201 "annotator creates own Annotation" "$(as anna "$WRITER" PUT annotation:w1 "$(ann annotation:w1 anna)")"
  expect 403 "annotator cannot forge created_by" "$(as anna "$WRITER" PUT annotation:w2 "$(ann annotation:w2 bob)")"
  expect 201 "annotator creates a Blob with its attachment inline" "$(as anna "$WRITER" PUT "blob:$SHA" "$BLOB")"
  REV=$(curl -fsS "$BASE/$DB/blob:$SHA" | jq -r ._rev)
  expect 403 "annotator cannot update a Blob" "$(as anna "$WRITER" PUT "blob:$SHA/y.txt?rev=$REV" "x")"
  REV=$(curl -fsS "$BASE/$DB/annotation:w1" | jq -r ._rev)
  expect 403 "annotator cannot update an Annotation" "$(as anna "$WRITER" PUT annotation:w1 "$(ann annotation:w1 anna | jq --arg r "$REV" '. + {_rev: $r}')")"
  expect 403 "annotator cannot DELETE" "$(as anna "$WRITER" DELETE "annotation:w1?rev=$REV")"
  expect 403 "annotator cannot write a Cohort" "$(as anna "$WRITER" PUT cohort:x "$(jq -n --arg now "$(now)" '{_id:"cohort:x",type:"Cohort",name:"x",created_at:$now,created_by:"anna",version:1,predecessor:null,sources:[{kind:"local-uri",value:"x"}]}')")"
  expect 403 "annotator cannot write an untyped doc" "$(as anna "$WRITER" PUT junk '{"a":1}')"
  expect 403 "annotator cannot write the design doc" "$(as anna "$WRITER" PUT _design/evil '{"validate_doc_update":"function(){}"}')"
  expect 200 "viewer reads" "$(as vera "$VIEWER" GET annotation:w1)"
  expect 403 "viewer cannot write" "$(as vera "$VIEWER" PUT annotation:w3 "$(ann annotation:w3 vera)")"
  expect 403 "another database's annotator cannot write here" "$(as otto "lnq-dev-annotator" PUT annotation:w4 "$(ann annotation:w4 otto)")"
  expect 403 "a user with no role cannot read" "$(as nemo "" GET annotation:w1)"
  BADTOK=$(curl -s -o /dev/null -w '%{http_code}' -X PUT "$RAW/$DB/annotation:w5" -H 'Content-Type: application/json' \
    -H "X-Auth-CouchDB-UserName: anna" -H "X-Auth-CouchDB-Roles: $WRITER" -H "X-Auth-CouchDB-Token: 00" --data-binary "$(ann annotation:w5 anna)")
  case "$BADTOK" in 401|403) ok "a wrong proxy token is not trusted ($BADTOK)";; *) fail "a wrong proxy token was trusted — got $BADTOK";; esac
else
  echo "(skipping signed-in writer cases: set COUCH_PROXY_SECRET to run them)"
fi

# Result -----------------------------------------------------------------
if [ "$fails" -eq 0 ]; then
  echo "OK ($((0)) failures)"
  exit 0
else
  echo "FAILED: $fails case(s)"
  exit 1
fi
