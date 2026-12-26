# LNQ Annotate in production: sign-in and deployment

How Tagwa (and Steve) sign in and do real reviews in the browser, and how to deploy or roll back.

**Status (2026-12-25):** LNQ Annotate v2 (the per-model review) deployed, git `6c89268`. It
includes Steve's NIH reader study (his own projects; see "Who can do what"). Both people have
passwords (pieper 2026-11-24, idris 2026-12-14).

**Status (2026-11-24):** deployed on lnq-chronicle, with username + password sign-in.
- **Done:** OS patched and rebooted; backups and health running; CouchDB proxy auth, roles and
  validator; the production projects; the app and payloads; lnq-auth; the new Caddyfile; the
  allowlist (idris, pieper).
- **Checked against production:** anonymous checks, plus a temporary read-only account that went
  through a real invite link and password sign-in, then read checks through Caddy (since removed).
- **Next:** each person sets a password from an invite link (below). Nobody has one yet.
- **Google** sign-in was dropped as too much setup for open data. The code is still there,
  switched off; see "Optional: Google" at the end.

## What runs where

```
browser ──https──> Caddy (lnq-chronicle)
                    ├─ /auth/*            -> lnq-auth (127.0.0.1:8789): sign-in page, invite links, session cookie
                    ├─ /annotate/*        ─┐ forward_auth to lnq-auth on every request:
                    ├─ /annotate-dev/*    ─┘   no session -> sign in; signed in -> X-Auth-CouchDB-* headers
                    │     ├─ couch/*      -> CouchDB lnq (or lnq-dev) as the signed-in user (proxy auth)
                    │     ├─ payloads/*   -> /media/share/LNQ-data/web-payloads
                    │     ├─ data/…/<case>_0000.nrrd -> the CT only (the NIH masks are never served)
                    │     └─ *            -> /srv/lnq-annotate/app (static build) + config/<app>/config.json
                    ├─ /dicomweb/*        -> dicomweb-server (unchanged)
                    └─ everything else    -> CouchDB as before (LNQStudio, trainers, scripts: admin)
```

**Who can do what** comes from the allowlist (`/etc/lnq-auth/users.json`) and the CouchDB
validator:
- `idris`: role `lnq-annotator`, so she writes production `lnq`. She also has
  `lnq-dev-annotator`, so she can practise in `lnq-dev`.
- `pieper`: role `lnq-annotator` since 2026-12-25, for his own **NIH reader study**
  (`docs/nih-reader-study.md`). The app's `config.readers.pieper` sends his saves to four projects
  of his own; Tagwa's round (`?round=main` on the worklist) is view only for him. That is a
  client-side rule: the validator checks the writer, not the project. With `lnq-dev-annotator` he
  can also practise in `lnq-dev`.
- Annotators can only **create** Annotations and Blobs, as themselves (`created_by` is checked).
  Nothing can be overwritten or deleted.
- Nobody else can sign in: only accounts in the allowlist can have a password.

**Passwords:**
- Each person sets their own from a **one-time invite link**; nobody else sees it. The link
  expires after 72 hours and stops working once a password has been set. Opening it changes
  nothing, so mail scanners that pre-fetch links can't use it up. If someone else used it first,
  the real person sees "already used": revoke and send a new link.
- At least 12 characters (a few words with spaces is fine), not containing the person's name.
  Stored only as PBKDF2-SHA256 hashes (600k iterations) in `/var/lib/lnq-auth/passwords.json`,
  readable only by the service.
- **Lock-outs** after failed attempts: 5 per 15 min for one account from one address, 20 per
  hour from one address, 50 per hour for one account from anywhere. A session that's already
  open is not affected. Every failure is logged (`journalctl -u lnq-auth`).
- **Forgotten password:** send a new invite link. Setting the new password ends the old sessions.
- **Revoke** (`deploy.sh revoke <user>`) deletes a password at once and ends that person's sessions.

**Apps:**
- **Production:** `https://lnq-chronicle.isomics.dev/annotate/` (worklist of the 90 MED_LYMPH
  cases, db `lnq`).
- **Practice:** `https://lnq-chronicle.isomics.dev/annotate-dev/` (same app, db `lnq-dev`, red
  DEV banner).
- `https://lnq-chronicle.isomics.dev/auth/` lists the apps an account can open.

**Sessions** last 7 days. When one expires mid-work, the app shows "Your sign-in has expired".
A popup sign-in follows, and the interrupted save then finishes by itself. Nothing in the tab is
lost.

## Steve: getting people started (~5 min)

From SlicerLNQ-Chronicler:

1. **Yourself:** `ops/lnq-auth/deploy.sh invite pieper`. Open the printed link, choose a
   password, and you land on `/auth/` signed in (username `pieper`).
2. **Tagwa:** `ops/lnq-auth/deploy.sh invite idris`. Send her the link yourself (email or
   chat), with her username `idris` and the site `https://lnq-chronicle.isomics.dev/auth/`.
   She starts in `/annotate-dev/` (practice), then moves to `/annotate/`.
3. **Check:** `ops/lnq-auth/deploy.sh accounts` shows who has set a password, and when.

The allowlist is `lnq-auth-users.json` (gitignored; a copy of `ops/lnq-auth/users.example.json`,
already installed). Sign-in is at `/auth/login`; "Sign in again" in the app opens it in a popup.

**Where the invite command runs:** on whatever machine has this repo, `chronicle.conf` and the
SSH key (Steve's Mac). It ssh-es to the box and runs `lnq_auth.py invite` there as the
`lnq-auth` user, because the link is signed with the session secret, which never leaves the server.

## User guide and cheat sheet

Served with the app, behind the same sign-in: `/annotate/help/guide.html` (workflows, with annotated
screenshots) and `/annotate/help/cheatsheet.html` (2 printable pages). The app header links to both
(each opens in its own tab) and `?` opens the cheat sheet; the worklist header links to both too.
- **Source:** `SlicerLNQ/web/help/` (`guide.html`, `cheatsheet.html`, `help.css`, `callouts.js`,
  `shots/`). `build-annotate.ts` copies it into the build; `deploy.sh app` ships it.
- **Screenshots** are captured from the real app on the local test stack by
  `web/help/capture-shots.ts`, which also records where each control is (`shots/targets.json`).
  The arrows and callouts are drawn from that file, so after a UI change re-run the capture
  (local stack + a Chrome with `--remote-debugging-port=9333`) and the arrows follow:
  ```sh
  deno run -A web/help/capture-shots.ts http://localhost:8443 --auth-conf <stack>/lnq-auth.json
  ```
  Callout labels are placed by hand in `guide.html` (`data-at`), so check them after a big layout change.

## Deploy (from the Mac, in this order)

Each step is idempotent and prints what it changed. Run `preflight` any time: it only reads.
Every step below was run on 2026-11-24; `auth` was re-run the same day for password sign-in.
- Re-running `auth` (e.g. after a code change) keeps the session secret, so nobody is signed out
  and invite links already sent keep working. `ROTATE_COOKIE_SECRET=1 deploy.sh auth` makes a new
  one, which signs everyone out and voids unused invite links (passwords are unaffected).

| step | changes | downtime |
|---|---|---|
| `ops/lnq-auth/deploy.sh preflight` | nothing. Checks the users file, build, disk, and that all 90 server CTs match the payloads. | none |
| (recommended) apply the 70 pending OS updates and reboot | the OS. Do this first, with a backup. | ~5 min |
| `ops/lnq-auth/deploy.sh backup` | installs ops/lnq-backup (nightly CouchDB dump to the CephFS share + 15-min health doc shown in LNQ Studio) and takes a backup now | none |
| `ops/lnq-auth/deploy.sh auth` | creates the `lnq-auth` user and service, `/etc/lnq-auth/` (secrets 0600) and `/var/lib/lnq-auth/` (passwords, 0700); installs the users file | a second (lnq-auth restart) |
| `ops/lnq-auth/deploy.sh couch` | proxy auth on, `_security` on `lnq` / `lnq-dev`, validator with the writer-role gate on both. **Restarts CouchDB.** | a few seconds |
| production projects (below) | 12 new docs in `lnq` | none |
| `ops/lnq-auth/deploy.sh app` | `/srv/lnq-annotate` (the build) and the payloads to `/media/share/LNQ-data/web-payloads`. Refuses a config whose project ids are not in its database. | none |
| `ops/lnq-auth/deploy.sh payloads` | only the payloads: per case `meta.json`, the model codes and, since 2026-12-26, the CT as slabs (`ct-slabs.bin`, SlicerLNQ `web/worker/ct_slabs.py`; 9 GB for the 90 NIH CTs, then only what changed). The app reads the slabs by range requests and shows the CT as it arrives. | none |
| `ops/lnq-auth/deploy.sh caddy` | new `/etc/caddy/Caddyfile` (the old one is kept as `.bak-<time>`). Validated before a graceful reload. | none |
| `ops/lnq-auth/deploy.sh verify` | nothing written. Anonymous checks against production, plus dicomweb and the admin route. One deliberately wrong password for a made-up user name (logged as a failure). | none |

Then invite each person (above).

**Backups and health** are covered in `ops/lnq-backup/README.md`.
- **What runs:**
  - a nightly dump of `lnq`, `lnq-dev` and `chronicle` to
    `/media/share/LNQ-data/backups/couchdb/` (14 daily + 12 monthly);
  - every 15 minutes, a health doc `lnq-ops/health:chronicle` that LNQ Studio's dashboard
    shows as a "Chronicle" badge beside Js2.
- **The badge warns on:** low disk, a backup older than 36 h, a pending reboot, or more than 30
  pending updates.
- **Current state:** since the 2026-11-24 patch and reboot, the health doc reports no warnings.
- **Restore:** `lnq_couch_backup.py --restore`. A dump doesn't include `_security`; re-run
  `deploy.sh couch` after restoring.

**Production projects** (once per round). Run a dry run first; it only reads:

```sh
bin/setup-annotate-projects.py --prod --cases-from ~/lnq-data/web-payloads/ct_lymph_nodes/v1/index.json
bin/setup-annotate-projects.py --prod --cases-from ~/lnq-data/web-payloads/ct_lymph_nodes/v1/index.json \
    --yes-write-production --out ../SlicerLNQ/web/annotate-config.prod.json
cd ../SlicerLNQ && deno run -A --config web/deno.json web/build-annotate.ts --prod-config web/annotate-config.prod.json
```

For each anatomy this creates a new Project version (predecessor = the current head), with
idris as annotator and pieper as reviewer. It also creates a new Cohort version (the head's
sources plus ct_lymph_nodes) and a CohortResolution: the head's latest resolved cases carried
forward, plus the 90 new ones. Training on the new head then sees both rounds.

**Written to production on 2026-11-24:**

| anatomy | new project | version | cases carried + new |
|---|---|---|---|
| axillary | `project:744947ae-de48-445c-a386-9022a94805bf` | v3 | 20 + 90 |
| mediastinal | `project:52e79c93-4e0b-47cf-a2b0-52d0eecff534` | v3 | 120 + 90 |
| abdominopelvic | `project:7429502d-b6d3-4a69-893e-fbbd3b12dde9` | v3 | 69 + 90 |
| inguinal | `project:d5d66b65-78aa-4848-b178-e7906963d15c` | v2 | 69 + 90 |

The config is in `SlicerLNQ/web/annotate-config.prod.json`.

**Abdominopelvic:**
- **Where its cases live:** its 69 earlier cases are the retro6 set,
  `/media/share/LNQ-data/LNQ-retro/retro6/` (the abdominopelvic-v1 model was trained on
  `nnUNet_raw/Dataset000_LNQretro`).
- **Why the first dry run found 0:** they are resolved on the predecessor cohort ("LNQ retro
  mediastinal cohort" v1). Its v2 was a rename with no resolution of its own, so the script now
  walks back along the cohort chain.
- **Mac-mount paths:** their CT paths were stored with the Mac mount prefix
  (`/private/tmp/media/share/...`). The new resolution stores them canonically, and
  `export-nnunet-dataset.py` now also resolves the old prefix, as the annotations' label paths
  still use it.
- **Their labels are `submitted_for_review`, not `approved`.**
  - A default (`--status approved`) export of abdominopelvic v3 includes none of them.
  - With `--status submitted_for_review` it includes 68. The 69th, case_0178, has a newer
    review annotation with no label file attached.
  - Decide whether these count as approved before the next abdominopelvic training run.

**Adding or removing a person:** edit `lnq-auth-users.json`, then run `deploy.sh users`. It takes
effect on their next request; no restart is needed. Then `deploy.sh invite <user>` for a new
person. Removing someone also ends their existing session.

**Rollback:**
- `deploy.sh rollback-caddy` restores the previous Caddyfile, which removes the new routes; the
  admin route is unaffected throughout.
- `sudo systemctl disable --now lnq-auth` stops the sign-in service (the apps then fail closed).
- The CouchDB changes are additive. To undo them, set `chttpd/authentication_handlers` back to
  `{chttpd_auth, cookie_authentication_handler}, {chttpd_auth, default_authentication_handler}`
  and `PUT {}` to `_security`.

## Network: BBR (2026-12-26)

The server's TCP congestion control is **BBR** (`/etc/sysctl.d/90-lnq-bbr.conf`,
`/etc/modules-load.d/lnq-bbr.conf`; also in `ops/cloud-init/chronicle.yml.tmpl`). With Linux's
default, CUBIC, one download to Steve's home (Comcast, ~48 ms away, 3–6% loss past his gateway)
ran at 3–6 Mbit/s: a CT took 7 minutes. Measured back to back on the same path, CUBIC 3 Mbit/s
and BBR ~60 Mbit/s (95 on a longer transfer). BBR only changes how the server sends; clients need
nothing. To undo: delete those two files and `sudo sysctl -w net.ipv4.tcp_congestion_control=cubic`.

## Local test stack (no server)

A throwaway CouchDB (proxy auth on), lnq-auth (password sign-in, plus a fake Google), and Caddy
with the production Caddyfile. The local stack gives `idris` a fixed test password
(`local_stack.TEST_PASSWORD`).

```sh
python3 ops/lnq-auth/test_lnq_auth.py                                    # sign-in service, 26 tests
CHRONICLE_CONF=LOCAL.conf bin/test-design.sh                             # validator incl. signed-in writers
python3 ops/lnq-auth/e2e/local_stack.py --couch-conf LOCAL.conf --caddy CADDY --app-root BUILD --work DIR
python3 ops/lnq-auth/e2e/test_stack.py --base http://localhost:8443 --couch-conf LOCAL.conf   # 58 HTTP checks
deno run -A --no-check ../SlicerLNQ/web/test/annotate-auth-e2e.ts http://localhost:8443 --couch-conf LOCAL.conf  # browser
```

`LOCAL.conf` holds `COUCH_URL`, `COUCHDB_ADMIN_PASSWORD` and `COUCH_PROXY_SECRET` for the local
CouchDB. The unit tests cover invite links (single use, expiry, tampering), password rules,
lock-outs (including an IPv6 /64 as one address), password changes and revokes ending sessions,
cross-site forms, and the command line. The browser test covers:
- password sign-in on the form (a wrong password first);
- the 90-case worklist;
- a save attributed to idris;
- **the session expiring mid-save**: the prompt appears, the popup password sign-in works, and
  the same save completes with no edit lost and no duplicate;
- viewer view-only (signing in through the fake Google button);
- practice on `lnq-dev`;
- sign out.

## Known gaps / follow-ups

- **cloud-init (updated 2026-11-24):**
  - `bin/chronicle.sh create` embeds this Caddyfile, with the conf's domain and email, so the box
    and the repo can't drift.
  - The CouchDB overlay now goes to `/opt/couchdb/etc/local.d`. The old `/etc/couchdb/local.d`
    was never read.
  - No CORS, as on the running box.
  - lnq-auth, proxy auth, backups and the app still come from `deploy.sh` after provisioning
    (listed at the top of the template).
- **Packages held on the box:** `nvidia-linux-grid-535` (535 → 580 from Jetstream's
  `/software` repo) and `firefox` (a snap-to-deb downgrade). Both are unused on this CPU VM, and
  the NVIDIA upgrade rebuilds a kernel module for every installed kernel. `apt-mark unhold` them
  if Jetstream asks.
- **apt-daily had hung since 2026-11-12**, holding the apt lock. It was stopped on 2026-11-24
  and ran normally afterwards. If `pending updates` in the health badge climbs again, check
  `systemctl status apt-daily`.
- **Abdominopelvic labels' status:** see "Production projects" above.
- **Admin deletes still work:** an HTTP `DELETE` by admin bypasses the validator's no-delete rule
  (design/README.md). Non-admins can't delete.
- **CouchDB restart:** proxy-auth handlers take effect only after a restart (tested: a live
  config change is not picked up), hence the restart in `couch`.
- **Browser cache:** while a case is open, the next one in the worklist is downloaded and
  prepared in the background (a Web Worker: CT as half floats, model codes as sparse arrays) into
  Cache Storage, so "Save & next" opens it in ~2 s instead of downloading and decoding (~13 s on
  a fast link, minutes on a slow one). Only the current and next case are kept (~0.4 GB each);
  the prefetch is skipped when the browser has less than ~1.2 GB of storage quota free.
- **WebGPU required:** current Chrome or Edge, or Safari 26.
- **No two-factor:** a password alone signs in. Fine for open data with two accounts and lock-outs;
  TOTP or passkeys could be added to lnq-auth later.
- **ORCID:** not wired in. It would be another optional provider next to Google in the same
  service (one registration form at orcid.org).

## Optional: Google

The Google sign-in code is still in lnq-auth, switched off. To turn it on later: create a Web
application OAuth client (redirect URI `https://lnq-chronicle.isomics.dev/auth/callback/google`,
scopes `openid email profile`), put `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` in chronicle.conf,
add each person's Google `"email"` to `lnq-auth-users.json`, then `deploy.sh users && deploy.sh auth`.
The sign-in page then also shows "Sign in with Google"; `verify` runs its three Google checks.
