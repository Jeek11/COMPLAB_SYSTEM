# Vendored third-party assets (offline support)

This folder holds local copies of the third-party JS libraries the
system uses:

- `sweetalert2/` — confirmation dialogs used across the app
  (`compulabConfirmSubmit()` in `base.html`)
- `fullcalendar/` — the calendar on the "View Schedule" page
- `chartjs/` — the charts on the Admin/Instructor dashboards, Reporting &
  Analytics, Inventory, PC Power Status, and PC Activity Log pages

## One-time setup

Run this once, from any machine with internet access:

```bash
bash static/vendor/fetch_assets.sh
```

That downloads the missing `.js` files into the three folders above.
After that, the whole system works fully offline — no CDN calls at
runtime for these three libraries.

## Why this exists

These libraries used to be loaded straight from a CDN
(`cdn.jsdelivr.net`, `cdnjs.cloudflare.com`). That's fine when the lab PC
has internet, but breaks the confirmation dialogs, the schedule
calendar, and all the charts entirely when it doesn't.

Application templates reference **only** the bundled local files. If an asset is missing,
restore it before deploying. A missing asset is never fetched from a public CDN.
This avoids stalls on an Internet outage.

## What's still online-only

Google Fonts links have been removed from the web templates. Local system
font fallbacks are used without making Internet requests.
If pixel-identical font styling is required, self-host properly licensed font files.

## Updating versions later

Re-run `fetch_assets.sh` any time to refresh all three libraries to the
pinned versions in that script.
