# CompuLab | Time-Limited Override & Manual Unlock

COMPATIBILITY: Apply this patch ONLY to the same CompuLab project snapshot as
CompuLab_Offline_Reservation_Combined.zip (uploaded compulab (8).zip).
If other changes were made since, compare before replacing the files.

Includes duration choice for Admin/In-Charge Override and Guest Manual Unlock:
15 min, 30 min, 1 h, 2 h, 3 h, 4 h, 6 h, 8 h (default 1 h).

Core behavior:
- POST requires a selected, whitelisted duration; cannot request unlimited time.
- Edge sends dedicated signed /unlock-timed HTTP request to PC Agent.
- The Agent locally counts down and locks its overlay after time runs out,
  even with the public Internet down (no ongoing Edge connection required).
- Edge DB records manual_access_expires_at; background PC status checker
  retries a /lock signal at expiry when the Agent has not reported relock.
- Old Agents return 404 for /unlock-timed; grant is rejected rather than
  allowing a potentially unbounded unlock. Occupied-PC overrides preflight
  Agent support BEFORE sending the outgoing user a warning.
- The Agent needs to be running for the timed unlock to work.

INSTALLATION INSTRUCTIONS (Windows, with your project stopped):
1) BACK UP your CompuLab project folder AND export the MariaDB database.
2) Open the ZIP, enter its compulab/ directory, and copy the contents
   to C:\Users\YourUsername\Desktop\CompuLab, replacing matching source
   files. Do NOT copy a nested compulab/compulab folder. No .env or DB inside.
3) PowerShell in that same project root:
     .\.venv\Scripts\Activate.ps1
     python manage.py check
     python manage.py migrate --plan
     python manage.py migrate
     python manage.py runserver 0.0.0.0:8000 --noreload
4) CRITICAL: UPDATE THE PC AGENT ON EVERY LAB PC.
   If running agent.py from Python: Copy updated
       lab_pc_agent\agent.py (from project)
   to the workstation's Python Agent location, e.g.
       C:\CompuLabAgent\agent.py
   while preserving each PC's own agent_config.json, assets and secrets.
   Stop and restart the Agent on that PC.
   If running a packaged CompuLabAgent.exe, copying agent.py does NOT update
   the executable: rebuild and redeploy the executable with this updated code.
5) On the Edge laptop, open http://your-lab-server-ip:8000 (only while that is
   still the laptop's actual IPv4 address).
   PC Status -> Override Check-in or Manual Unlock -> choose access duration.
6) Test on one PC using 15 minutes, with a visible clock/countdown in the
   PC Agent's mini panel; confirm it re-locks at expiry. Then test with
   Internet disabled but LAN/Wi-Fi still connected.

IMPORTANT:
* "Offline" means no public Internet. LAN+Edge DB must run to START an
  unlock. Once granted, the current Python Agent counts down locally.
* This PC lock is an application overlay, not a Windows OS account lock.
  Additional Windows kiosk restrictions are needed to resist intentional
  Agent termination.
* The standalone emergency lab_pc_agent/manual_unlock.html, which can unlock
  while the Edge server itself is down, is not changed by this patch.
* On this snapshot, the migration is labs.0020_manual_access_expiry; do not
  apply blindly to branches with a separate existing labs.0020 migration.
* If you have local edits to labs/views.py or network.py, MERGE rather than
  overwrite so newer fixes are not lost.

QA (local disposable SQLite, Django 5.0.14):
- 28/28 targeted Django tests passed (timed access + prior reservation suite)
- Django check and makemigrations --check passed
- PC Agent HTTP duration validation and local GUI timer scheduling smoke passed
- Live Windows Agent process/EXE and MariaDB not available for end-to-end QA.
