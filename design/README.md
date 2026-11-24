# CouchDB design documents

Server-side enforcement of the Chronicle document discipline. The validator runs inside CouchDB on every write; rejected writes return HTTP 403 with the validator's message.

## Files

- [`validate_doc_update.js`](validate_doc_update.js) — the validator function as readable JavaScript. Hand-rolled to mirror the rules in [`../schemas/`](../schemas/). Edit this when the schemas change.
- The `_design/lnq` document itself is *generated* by [`../bin/deploy-design.sh`](../bin/deploy-design.sh) at deploy time — it inlines `validate_doc_update.js` as a string under `validate_doc_update`. There's no committed JSON for the design doc; the JS file is the source of truth.

## What the validator enforces

1. **Type-prefix discipline.** `Cohort` → `cohort:…`, `Protocol` → `protocol:…`, `Project` → `project:…`. Mismatch → 403.
2. **Immutability.** Once a typed doc exists, all subsequent `PUT`s against the same `_id` are rejected (whether or not `_rev` matches). `_deleted: true` is also rejected. New versions go in *new documents* with `predecessor` pointing at the old `_id`.
3. **Required common fields:** `type`, `name`, `created_at`, `created_by`, `version`, `predecessor`. `version: 1` requires `predecessor: null`; `version > 1` requires `predecessor` matching the type prefix.
4. **Anti-forgery.** `created_by` must equal `userCtx.name` for non-admins.
5. **Per-type structural rules** that mirror the JSON Schemas: required arrays non-empty, enum values, project membership includes at least one admin, etc.
6. **Signed-in writers** (2026-11-23). People signed in through lnq-auth (Google, then CouchDB proxy authentication) are non-admins.
   - They may only **create** `Annotation` and `Blob` documents.
   - They need the role `<db>-annotator`: `lnq-annotator` for `lnq`, `lnq-dev-annotator` for `lnq-dev`.
   - They can't update, delete, or write any other type, untyped docs or design docs.
   - A viewer role reads (via `_security`) but never writes.
   - These refusals are 403s, never 401s: the web app treats a 401 as an expired sign-in.
   - Admin tools are unaffected.

## What it does NOT enforce

- **Cross-document referential integrity.** A Project's `cohort_id` is required to match the `cohort:` prefix, but the validator does not look up whether that Cohort exists — `validate_doc_update` runs against the writing database only and cannot do queries. Clients (Slicer extension) and agents are responsible for not writing dangling references; the changes feed lets us detect them post-hoc if we care.
- **Project membership.** A signed-in annotator with the writer role can write an Annotation for any project in that database. The validator can't look up the Project; `members` is descriptive.
- **Admin `DELETE`s.** An HTTP `DELETE` sends `{_id, _rev, _deleted}` with no `type`, so it passes the "untyped documents pass through" rule before the no-delete check. `bin/import-inguinal.py` uses this as admin to clean up re-imports. Non-admins cannot delete (rule 6). Closing this for admins too is a decision for later: a `_purge` stays available either way.
- **Full JSON Schema conformance.** The schemas allow more nuance than the validator checks (e.g., `format: date-time` on `created_at`). The validator covers the rules that matter for write-time invariants; the schemas cover everything for client-side validation.

## Deploying

```sh
bin/deploy-design.sh           # deploys to the default 'lnq' database
bin/deploy-design.sh somedb    # deploys to a specific database
```

Reads `chronicle.conf` for `DOMAIN_NAME` and `COUCHDB_ADMIN_PASSWORD`. Creates the database if it doesn't exist. Idempotent — re-running deploys the current `validate_doc_update.js`.

## Smoke testing

```sh
bin/test-design.sh
```

Creates a temporary database, deploys the design doc, exercises a handful of accept/reject cases, and tears down. Should print `OK` and exit 0 if everything passes.

Two variables in the conf file control where and what it tests:
- `COUCH_URL` (e.g. `http://127.0.0.1:5995`) points this script, `deploy-design.sh` and `setup-annotate-projects.py` at another CouchDB, such as a local throwaway one.
- `COUCH_PROXY_SECRET` (that server's `[chttpd_auth] secret`, with the proxy authentication handler on) also runs the signed-in writer cases (rule 6).

```sh
CHRONICLE_CONF=/path/to/local.conf bin/test-design.sh
```
