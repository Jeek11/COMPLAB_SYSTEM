# Inventory Phase 4 — PC automatic status vs manual PC Condition

Status: **approved by the project owner on 2026-11-15** (A, B, D as proposed; C amended; import and
activity-log rules added). Written before any Phase 4 code so it survives context compaction.

## Rules carried over (still in force)
- Never use or test on the real DB `complab_db`; use a throwaway DB. No real emails/notifications.
- Never edit existing migrations. Show `sqlmigrate` + impact, then STOP until the owner writes
  "OK, back up done. Run migrate".
- Never delete or overwrite existing data; never delete files; never commit.
- Keep: Lab In-Charge locked to own lab (only Admin sees a Laboratory filter), issue assignment rules,
  issue archive/delete (Admin-only delete), Phase 1 inventory validation, one-ID-one-PC login rule,
  modal design (blue header A, single close X), smooth page transitions.

## Today (before Phase 4)
`PC.status` mixes two things in one field:
- automatic (pings / agent / sessions): `online` (shown "Available"), `offline`, `in_use`
- manual (staff): `maintenance`, `issue`

### Writers of PC.status
Automatic
- `labs/network.py:323-396` — 20 s ping sets online/offline (skips maintenance/issue PCs)
- `labs/network.py:479-545` — quiet-agent release: in_use -> online; `:591` after-hours lock reads in_use
- `labs/access_expiry.py:51-62` — timed access expiry: in_use -> online
- `labs/views.py` — in_use on agent login (`:571`), offline-unlock report (`:1015`), Override (`:1333`,
  `:1552`), Manual Unlock (`:1672`); online on session end (`:873`), logout (`:921`), force release (`:2600`)
- `cloud_sync/agents.py` — `:24 PROTECTED_STATUSES=('maintenance','issue')`; heartbeat reconcile
  `:114-147`; queued logout `:193`; reads `:243`, `:277`; stale agent -> offline `:296`
- `cloud_sync/mirror.py:50,76` — cloud copy of the live status
- `labs/management/commands/seed_pc_activity_demo.py:80` — demo data

Manual (staff)
- `labs/views.py:2495-2522 PCUpdateView` — "Update" modal, offers all 5 values, notifies on maintenance/issue
- `labs/forms.py:31-60 PCForm` — Add/Edit PC form, Status field with all 5 values
- `labs/views.py:2950-2982 PCImportView` — CSV/Excel import Status column

### Readers of PC.status
Usability (decides allocation / check-in)
- `scheduling/allocation.py:13-28 eligible_pc_ids` — excludes maintenance/issue and any PC with any unresolved Issue
- `labs/views.py:384` — check-in refused on maintenance/issue or any unresolved Issue
- `labs/views.py:445-446` — walk-in capacity
- `labs/views.py:1374,1380,1455,1529,1607,1646` — Override / Manual Unlock lists and submit checks
- `labs/occupancy.py:49,62` (one-ID rule), `accounts/not_in_session_signals.py:45` — in_use

Display / counts / exports
- Admin dashboard `labs/views.py:98-102`; In-Charge dashboard `accounts/views.py:264-333`
  (`display_status`, `has_attention_pcs`), `dashboard/incharge.html:55-65,236`
- PC Power Status `labs/views.py:1074,1090-1094,1174,1212`; `pc_status.html:384,403,411,471`;
  live refresh `static/js/dashboard.js:42-45`; API `labs/views.py:2483`
- Manage Labs `labs/views.py:2779-2821`; analytics `:2169-2171`; equipment view `:3565`, `labs/equipment.html:22`
- Reports `labs/reports.py:41-66` (health groups; issue = "Damaged"), `:651-686` PC status export,
  `analytics.html:313-317,494`
- Notifications `notifications/services.py:450-471` (pc offline/online/maintenance)
- Forms `pc_form.html:18-20`, `pc_edit_form.html:94-96`
- Sync: `cloud_sync/replica.py` — PC.status is runtime, not replicated

## Approved design
A. `PC.status` keeps only automatic values `online` / `offline` / `in_use`, shown as two badges:
   Online/Offline (connectivity) and Available/In use (usage). Pings, agent and sessions keep writing it.
   New manual fields on PC: `condition` (''/maintenance/issue), `condition_reason`, `condition_set_at`,
   `condition_set_by`, `condition_issue` (FK issues.Issue). A heartbeat/session can never clear them.
   They replicate to the cloud.
B. `Issue.blocks_pc_use` (bool). Only blocking open issues take a PC out of use.
   One shared usability rule (allocation, check-in, walk-in capacity, Override, Manual Unlock): a PC is
   unusable if condition = maintenance, or it has an open blocking issue, or its linked System unit is
   Retired / Disposed / Missing / For disposal. An offline PC that is otherwise fine stays allocatable.
C. PC Condition form (Update modal, Edit form, import): field "PC Condition" offers only
   Under maintenance / Has issue, disabled "Select condition" placeholder, automatic status read-only.
   Server rejects online/offline/in_use there.
   - Under maintenance: reason required; the PC's System unit goes Under maintenance and a maintenance
     record is started for it.
   - Has issue: details + priority + required "Blocks PC use" choice; an Issue is created for the PC,
     linked to the System unit if there is one.
   - **System unit (owner's amendment):** if the PC has no linked System unit, the form lets staff
     (1) pick an existing unlinked System unit of that lab, (2) create one right there (asset tag
     required, lab and workstation prefilled), or (3) skip. Never create one silently, never a second
     one. If skipped: still apply the condition and create the maintenance or issue record linked to the
     PC, and show "No system unit linked in Inventory".
   - Before saving: show the PC's active session and upcoming reservations with a warning; nothing is
     ended/cancelled/reallocated automatically.
   Return to service is a separate action: confirm usable + resolution notes; completes the related issue
   and maintenance (Fixed); refused while another blocking issue / active maintenance remains; clears the
   condition; badges come from real ping/session state (never forced Online/Available).
D. Reports: "Damaged" -> "Has issue". Working / Offline stay automatic.

## PC import (owner's rule)
The Status column no longer sets online / offline / in use. Accept only an optional Condition
(maintenance or issue); any other value is a clear row error.

## Activity log (owner's rule, this phase)
Log inventory add, edit, delete and bulk delete: item name, asset tag, lab, who.

## Mapping for existing rows (data migration, reversible)
| Current PC.status | New status | New condition | Notes |
|---|---|---|---|
| online / offline / in_use | unchanged | '' | — |
| maintenance | offline (next ping, <= 20 s, sets the real value) | maintenance, reason "Set before the PC Condition update" | no asset/maintenance record created automatically |
| issue | offline (next ping) | issue | — |

- Existing open issues on a PC get `blocks_pc_use = True` (they already block it today); new issues choose explicitly.
- Reverse: condition -> status again (maintenance/issue), new fields removed.
- Real DB at planning time: 1 PC, status `maintenance`, no occupant -> condition maintenance, status offline.
  No open PC issues.

## As built (2026-11-15) — decisions made while building, for review
- Add / Edit PC no longer has a Status field. Edit PC shows the automatic status and the condition
  read-only, with a link to "Set PC Condition" / "Return to service" (the condition form itself is the
  PC Power Status "PC Condition" modal, URL `pc_update`).
- A "Has issue" condition with no issue record behind it (legacy rows from this migration, or a copy
  replicated without its local link) still blocks use, as it did before, until Return to service.
  A "Has issue" whose linked issue does NOT block use leaves the PC usable.
- A blocking open issue logged in Manage Issues on a PC with no condition flags that PC "Has issue".
  Resolving an issue in Manage Issues does not clear the PC Condition (Return to service does).
- Escalation: a PC flagged "Has issue" can be put Under maintenance (the issue stays linked to the
  maintenance). A PC Under maintenance must be returned to service before a new condition is set.
- Starting maintenance (Maintenance Logs) on a System unit that sits on a PC sets that PC Under
  maintenance. Completing it returns the PC only if "Also return <PC> to service" is ticked (Fixed only).
- Maintenance recorded against a PC with no System unit offers only Fixed / Not fixed.
- Update issue keeps the stored "Blocks PC use" answer if an older page doesn't send it; new issues on a
  PC must answer it (all roles).
- Migrations: accounts 0024 (choices, no SQL), issues 0015, labs 0025 (schema), labs 0026 (data).
  Applied to complab_db on 2026-11-16.

## Change 2026-11-16 — decision C revised: "Affected equipment" (no migration)
Replaces the "System unit in Inventory" section (link existing / create / skip). A PC is a workstation;
the record goes to the equipment that actually has the problem.
- The PC Condition form has a required **Affected equipment** choice:
  - **Choose equipment**: grouped dropdown — "On <PC>" (active items assigned to this PC, all types) and
    "Other equipment in this lab (not on a workstation)". Shown as "LAB01-MON-001 · Monitor" (the name
    when there is no tag). Retired / Disposed / Missing / For disposal are never offered. An unassigned
    item asks "Also assign it to <PC>?" (checked by default for tracked types; the server checks one of
    each tracked type per PC under the PC lock, and records an AssetMovement).
  - **Add equipment**: inline mini form for any type (type, asset tag — required for tracked types —,
    name optional = the type label when empty, brand, model); lab and workstation fixed to this PC.
    Validated by Add Equipment's own form (InventoryItemForm: unique tag, one of each tracked type per
    PC, quantity 1); logged as inventory_add. Allowed for Admin and the PC's lab In-Charge (as the old
    inline system unit). NOTE: the Add Equipment page itself is Admin-only.
  - **Whole workstation / not sure**: no item; the record is linked to the PC ("No equipment linked").
- On Save (one transaction, PC row locked first) ONLY the chosen item changes:
  - Has issue: Issue linked to the item (Issue.asset) and the PC; item condition -> Damaged, its status
    unchanged (as instructed; this can leave Damaged + In service, which the Add/Edit form itself
    would turn into Under maintenance).
  - Under maintenance: MaintenanceLog (item + PC) created and started; item -> Under maintenance.
  - The PC gets the condition (blocking rules unchanged); the item's Reports / Maintenance history show
    the record; activity log as before.
- Escalating Has issue -> Under maintenance preselects the issue's item.
- Return to service asks "Condition after repair" (Good / Fair) when the condition's open records point
  to an item (maintenance equipment and/or issue asset), completes the maintenance as Fixed / resolves the
  issue, and puts those items back In service (unless another maintenance on them is still in
  progress). Nothing else on the PC changes. Refused while another blocker remains (unchanged).
- A retry / double submit is refused under the PC lock (the PC is already flagged), so nothing is created
  twice. A tampered POST with another lab's or an inactive item is refused by the form and again by the
  service.
- Maintenance completion: a record with a `pc` link finds its PC from that link first (any item type),
  otherwise from a System unit (Maintenance Logs). Earlier records (system unit only, or PC only) keep
  working; "No system unit linked in Inventory" wording became "No equipment linked".
- Kept: usability rule (incl. "System unit Missing / For disposal / Retired / Disposed blocks the PC").
