# CompuLab Offline-First Reservations + Fast LAN Patch (2026-11-06)

## Scope

Applies to the user's uploaded `compulab (8).zip` (SCLMS/compulab project).
This is NOT the separate DTC-Smart-Computer-Lab Phase 2/3 branch.

The **Combined** ZIP contains the earlier offline fast-loading patch plus
this new reservation patch. The **Reservation Only** ZIP assumes the earlier
Offline Fast Patch is already applied.

New local-edge reservation features:
- Registered PCs are eligible while physically OFF / Agent offline.
- PCs marked maintenance/issue, or with unresolved Issues, are excluded.
- Approved bookings reserve exact PC records (`SessionPCAllocation`).
- Requests above capacity can be partially granted; request keeps ORIGINAL
  `pcs_requested`, Session stores the granted count and audit original.
- If no available PCs, approval is rejected.
- Time overlap and legacy bookings are accounted for; approvals, session
  edits, auto roster-generation, and cloud proposals lock the Lab row.
- The Cloud response includes granted PC count so cloud provisional sessions
  can reflect partial approvals (still needs end-to-end cloud testing).
- PC login requires the assigned PC for new reservations.
- Request details show original/granted counts and assigned PC IDs.
- The approve endpoint now checks authenticated Admin/Lab In-Charge roles.
- `Issue.hidden_by_reporter` restored to model to match existing migration.

## VERY IMPORTANT BEFORE INSTALLING

1. STOP Django/Waitress first.
2. Back up the ENTIRE existing project and your MariaDB database. Never
   apply patches to the Phase-2/3 `DTC-Smart-Computer-Lab` repo.
3. Verify intended project contains `manage.py`, `scheduling/`, `labs/`.
4. Combined ZIP will REPLACE existing files with the same names. If your
   local code changed since the uploaded archive, review the files before
   replacing to avoid losing your edits. `.env` is NOT included.

## Windows PowerShell (Combined ZIP)

# Change these if your project path or download location differs.
$project = 'C:\Users\YourUsername\Desktop\CompuLab'
$zip = "$env:USERPROFILE\Downloads\CompuLab_Offline_Reservation_Combined.zip"

# Back up project first. Back up MariaDB separately (phpMyAdmin Export).
Copy-Item -LiteralPath $project -Destination "${project}_backup_$(Get-Date -Format 'yyyyMMdd_HHmmss')" -Recurse

# Extract to SCLMS parent, where the ZIP's 'compulab/' directory matches.
Expand-Archive -LiteralPath $zip -DestinationPath (Split-Path $project -Parent) -Force
Set-Location $project

# Use your project venv; don't upgrade Django blindly.
.\.venv\Scripts\python.exe -m pip install 'whitenoise>=6.6,<7' 'waitress>=3.0,<4'
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py migrate --plan
# When the plan shows the expected scheduling.0022 migration:
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py collectstatic --noinput

# Start the local LAN Edge Server, using the known server IP:
.\.venv\Scripts\python.exe manage.py runserver 0.0.0.0:8000 --noreload

# Browse from another PC on the same LAN (with WAN Internet disconnected):
# http://your-lab-server-ip:8000

## Testing

- Start with a non-production/disposable database or back up and test after
  hours. `manage.py test` will CREATE a temporary test DB; the configured
  DB user must have permission to create/drop *test* databases.
- `.\.venv\Scripts\python.exe manage.py test scheduling.test_offline_reservations`
- Manually test all 3 dashboards, charts, session approval and PC Agent.
- Scenario: 10 PCs registered, 3 unusable/committed, 7 eligible but OFF:
  request 8 PCs -> approve with 7, show 8 requested/7 granted.
- At check-in, assigned PC must be powered on and able to contact Edge.

## Limits / NOT yet verified

- 17 targeted automated Django tests passed on a disposable SQLite DB in this review,
  including new migration, partial approval, and roster generation.
- MariaDB concurrency/race, actual Windows Agent behavior, and no-WAN browser
  testing MUST be validated on your LAN. SQLite cannot prove MySQL locks.
- Existing Cloud Sync paths are not overhauled by this patch. Cloud provisional booking acceptance at the Edge Server now also uses
  the same partial allocation and PC records. However, the wider uploaded
  Cloud Sync suite has unrelated pre-existing failures, so do NOT assume
  the complete cloud/agent-failover pipeline is certified.
- Existing historical approved sessions may have no PC assignment records;
  they remain compatible and their legacy capacity is respected.
- Offline email delivery is not deferred reliably: in-app notification
  works locally, but SMTP may timeout/fail without Internet. The earlier
  Fast Loading Patch limits SMTP connection timeout to 4 sec.
- The first version of the user's cloud/edge project's reservation rules
  may differ; this release is ONLY for the uploaded SCLMS/compulab code.
