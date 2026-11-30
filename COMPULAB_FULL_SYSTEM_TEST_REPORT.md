# CompuLab — Full System Test Report

**Date:** 2026-11-13 (final pre-commit review) · **Branch:** `audit/stabilization-2026-11` (from `master` @ `2f15667`)
**Committed:** nothing · **Pushed:** nothing · **Production database:** unchanged (verified by checksum) · **Migration 0021 in production:** not applied · **Credentials rotated:** none yet

This report contains no secret values. Where needed, secrets are identified by SHA-256 fingerprint prefixes only.

## 1. Final results

| Check | Result |
|---|---|
| `manage.py check` (working tree) | No issues |
| `makemigrations --check --dry-run` | No changes detected (working tree and staged snapshot) |
| `check --deploy` | Expected warnings only: `compulab.W002` (exposed agent secret still active) and `security.W009` (weak active `SECRET_KEY`). Both clear once the credentials are rotated. |
| Staged snapshot without `DJANGO_SECRET_KEY` | Refuses to start: `ImproperlyConfigured: DJANGO_SECRET_KEY is not set…` (intended; no default key) |
| Staged snapshot without `PC_AGENT_SHARED_SECRET` | Starts; `compulab.W003` warns that agents will be refused (fails closed) |
| **Full suite, working tree** | **391 tests: 376 passed, 14 failed, 1 skipped** |
| **Full suite, staged snapshot** | **384 tests: 369 passed, 14 failed, 1 skipped** (7 fewer because this run came before `compulab/test_secret_key_config.py` was staged; it is staged now) |
| Failures outside `cloud_sync` | **0** in both runs |
| Security regression tests | **116/116 passed** (section 4) |
| Secret-key configuration tests | **7/7 passed** (working tree; file not staged yet) |
| Credentials in staged changes | **0** (section 6) |

- **Failed (14):** exactly the same 14 dormant `cloud_sync` tests as the pre-audit baseline. Not a regression (section 5).
- **Skipped (1):** an optional PDF text check that needs the `pypdf` package, which isn't installed.

Count history: 282 tests at the baseline, 391 now; the extra 109 are the new regression tests. Non-cloud failures went from 13 at the baseline to 0. Earlier rounds listed 17 URL-smoke and 11 rotation tests; the verified counts are 15 and 9.

## 2. Database backup and migration 0021

| Item | Result |
|---|---|
| Production | `complab_db`, XAMPP MariaDB 10.4.32, port 3307: 43 tables, 1,660 rows |
| Backup file | `db_backups\complab_db_20261113_102656.sql` in the folder that contains the project (outside the repository; holds personal data, never commit it), 322,362 bytes, SHA-256 `a4c62999…71a88fef4` |
| Restore test | `complab_restore_test`: 43/43 tables, 1,660/1,660 rows, every per-table checksum matches |
| Production since the backup | Identical (row counts plus `CHECKSUM TABLE … EXTENDED`); nothing in production was modified |
| 0021 rehearsal on the restored copy | Applied cleanly; the only difference is +1 row in `django_migrations` |
| 0021 in production | **Not applied.** Awaiting approval: take a fresh backup, then `migrate accounts 0021`. Roll back with `migrate accounts 0020`. |

## 3. Changes made during the audit (staged unless noted)

| Area | Change |
|---|---|
| Authorization | Login and role checks on previously open endpoints. Instructor roster ownership. In-Charge restricted to their assigned lab for activity logs, inventory, maintenance, equipment issues, PC unlock, override, PC edit and the status API. |
| Offline-unlock report | PC identified via the trusted agent identity, never a body IP |
| Notifications | State changes are POST-only with CSRF; GET returns 405 |
| Media | No public `/media/` folder in any mode; activity-log archives are admin-only; avatars protected |
| Imports | PC and student field lengths validated before writes; student import atomic; welcome emails queued on commit |
| Input lengths | Agent login ID refused when over-long; offline guest name clipped; audit and notification text clipped (strict-mode safe) |
| Session deletion | Atomic audit entry (actor, session, time, non-sensitive context) |
| `DEBUG` | Follows `DJANGO_DEBUG` only once `COMPULAB_DEBUG_FROM_ENV=1` is set; otherwise `True` as before |
| Static files | WhiteNoise (non-manifest), `STATIC_ROOT=staticfiles/` |
| **`DJANGO_SECRET_KEY`** | **This round:** hard-coded fallback removed. Read only from `.env`; missing or blank stops start-up with a clear error. |
| **PC agent secret** | Hard-coded fallback removed (read only from `.env`; missing fails closed with W003). `checks.py` warns on missing (W003) or weak (W004) values, and flags the exposed value by fingerprint (W002). Timing-safe comparison; rotation window via `PC_AGENT_PREVIOUS_SECRETS`. |
| Python | Launchers prefer `.venv312` (Django 5.0 does not support Python 3.14); system check `compulab.W001` |
| Git hygiene | 7,708 sensitive or generated paths removed from tracking only (all still on disk); `.gitignore` extended; `agent_config.example.json` template added |

### Local `.env` (gitignored, never staged)

| Variable | What happened | Fingerprint check |
|---|---|---|
| `PC_AGENT_SHARED_SECRET` | Appended with the **same** value the agents use today, so deployed agents keep working | `2bfc915a…` (unchanged) |
| `DJANGO_SECRET_KEY_NEXT` | **Prepared, not active.** 86 characters, passes Django's strength rule. Nothing reads this name. | `3693b949…` |
| `DJANGO_SECRET_KEY` | **Unchanged.** Still the current active key. | `d37cfabd…` |

## 4. Security regression tests (116, all passing)

| Module | Tests |
|---|---|
| `compulab/test_url_smoke.py` (every URL × 4 roles, roster ownership, avatars, startup threads) | 15 |
| `labs/test_pc_control_scope.py` (cross-lab PC control, offline-unlock identity) | 15 |
| `labs/test_incharge_lab_scope.py` | 12 |
| `compulab/test_agent_secret_config.py` (agent secret: missing, invalid, valid, fail closed, never printed) | 11 |
| `compulab/test_debug_false.py` (real Waitress server, CSRF, error pages, hosts, media) | 10 |
| `labs/test_agent_secret_rotation.py` | 9 |
| `labs/test_input_lengths.py` (MariaDB strict mode on) | 8 |
| `accounts/test_import_validation.py` | 8 |
| `compulab/test_secret_key_config.py` (**not staged yet**; key missing, blank, valid, prepared key ignored, never printed, strength check) | 7 |
| `notifications/test_notification_actions_security.py` | 6 |
| `scheduling/test_session_delete_audit.py` | 5 |
| `compulab/test_static_files.py` | 4 |
| `compulab/test_media_access.py` | 3 |
| `compulab/test_settings_switches.py` | 3 |

## 5. The 14 cloud-sync failures: dormant, not regressions

Same 14 test IDs in the baseline (before any audit change), the working tree and the staged snapshot. The baseline had 15; the audit fixed one (anonymous approve/decline). **No missing dependencies:** cloud sync uses only the standard library and Django, and `pip check` is clean.

| Cause | Tests |
|---|---|
| Not wired: `cloud_sync.urls` not in `compulab/urls.py` (`/api/sync/*` returns 404) | 9 |
| Not wired: cloud context processor not registered (banner variables never set) | 1 |
| Not wired: `@defer_until_confirmed` not applied in `notifications/services.py` | 1 |
| Incomplete code: `MirrorAccountLog` and `account_log_snapshot` don't exist (needs a schema change) | 1 |
| Test written Oct 21; reservation emails moved to the offline outbox on Nov 11 | 1, plus 1 that's a mix of deferral and outbox |

Activating or changing cloud sync needs separate approval.

## 6. Staged changes (final review state)

**Latest pre-commit verification**, run on an export of exactly the staged files:
- `check`: no issues (only W003, expected because the export has no `.env`).
- `makemigrations --check`: no changes.
- Imports: every module imports except the 4 known dormant cloud-sync modules.
- Security suites: 116/116 passed.
- `cloud_sync` + `scheduling`: 160 tests. The only failures are the same 14 known dormant cloud-sync tests (identical names); 39/39 scheduling tests pass.

**Installation notes:** the 8 documents that contained the local Windows username and absolute folder paths now use generic examples (`C:\Users\YourUsername\Desktop\CompuLab`, parent `C:\Users\YourUsername\Desktop`). That's 12 replacements; line counts and line endings are unchanged.

- **Index:** 143 added, 80 modified, and 7,708 removed from tracking only.
  - 223 files carry content into the commit.
  - The personal-path scan of staged content finds 0 matches.
  - All 7,708 removed paths are still on disk.
  - No staged file has unstaged edits.
- **Credential check of staged content** (by actual value, nothing printed): 0 occurrences of each:
  - active `DJANGO_SECRET_KEY`, prepared key, `PC_AGENT_SHARED_SECRET`
  - Gmail password and user, cloud-sync API key
  - any `django-insecure-` key, Gmail-password-shaped strings
- **Forbidden file types staged:** 0 (`.env`, databases, SQL, media, logs, backups, `staticfiles/`, `staging_data/`, venvs, `.pyc`, data dumps, `agent_config.json`, edge snippets, `apply_*` scripts).
- **Self-contained:** the staged snapshot, exported on its own, passes `check` and `makemigrations --check` and runs 384 tests. No staged code depends on an unstaged file.
- **Staged since the previous review:** `compulab/test_secret_key_config.py` (7 tests) and this report.
- **Not staged (excluded on purpose):**
  - `edge_server/settings_cloud_snippet.py` and `edge_server/settings_edge_snippet.py` (both hold the real cloud API key)
  - the `apply_*.py` patch scripts, `.diff` and `.patch` files, and the unused root `templates/` folder

## 7. Credentials: rotation status

| Credential | Exposed in | Status |
|---|---|---|
| Gmail app password | git history (`83b605b`, `02ae6d3`) | **Rotate now** in the Google Account, then update `.env` |
| `DJANGO_SECRET_KEY` | git history (4 commits); it's also the old public default | Replacement prepared in `.env`. **Activate after approval:** copy `DJANGO_SECRET_KEY_NEXT` into `DJANGO_SECRET_KEY` and restart. Everyone is signed out once (15 active sessions now). No pending reset or verification links; no stored data depends on the key; CSRF and PC agents are unaffected. Do **not** keep the old key as a fallback; it's public. |
| PC agent secret | git history (4 commits) | Moved to `.env`, no code fallback. Rotate with the window procedure: new value in `PC_AGENT_SHARED_SECRET`, old in `PC_AGENT_PREVIOUS_SECRETS`, update each agent, then close the window. |
| Cloud-sync API key | git history (1 commit) and both untracked edge snippets | Change on both servers if a cloud server exists; put placeholders in the snippets |
| 3 password hashes and emails | `data.json`, `data_backup.json`, `db.sqlite3.backup` in history | Those accounts should change their passwords |

**History cleanup** (`git filter-repo` and a force-push) is a separate, optional step after rotation. It needs approval and coordination; the plan is unchanged from the previous report.

## 8. Remaining blockers before deployment

1. **Rotate the Gmail app password** (still exposed and still active).
2. **Approve activating the prepared `DJANGO_SECRET_KEY`** (expected effect: everyone re-logs in).
3. **Rotate the PC agent secret** with the transition window (W002 stays until done).
4. **Approve migration 0021**: a fresh backup first, then apply.
5. **`DEBUG=False` cut-over:** `collectstatic`, check `ALLOWED_HOSTS`, set `COMPULAB_DEBUG_FROM_ENV=1`, restart, smoke test.
6. **Approve the commit:** staging of `compulab/test_secret_key_config.py` (and optionally this report), then commit. Push only after review.
7. **Not verified anywhere yet:** real lab PC agents (a stub agent was used), real Gmail delivery, other browsers and mobile, load.

## 9. Remaining risks (accepted or pending)

| Severity | Item |
|---|---|
| Critical until rotated | Exposed credentials (section 7) |
| High until cut-over | `DEBUG=True` active (media exposure already fixed) |
| Medium | Session deletion also removes its check-ins and attendance marks (by design; audited) |
| Medium | MariaDB strict mode still off (all known write paths validated) |
| Low | PC power actions deny an In-Charge with no assigned lab (inconsistent but safe) |
| Low | No custom 404/500 pages |
| Info | `.venv` (Python 3.14) remains; re-run `install_auto_email_task.ps1` if the scheduled task is installed |
| Info | `compulab_staging`, `complab_restore_test` and the old unused `compulab_db` remain on the database server (not deleted, as instructed) |
