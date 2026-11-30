# CompuLab offline-first + fast LAN deployment (Windows)

## What this update changes
- No remote Google Fonts or runtime CDN fallbacks on application pages. Included local Chart.js, FullCalendar and SweetAlert2 assets are used directly. Your PC Agent remains independent of public Internet for its local endpoints.
- Admin and In-Charge dashboard PC counts require fewer database queries; four weeks of Admin usage figures are calculated from **one** schedule query rather than 11 separate schedule queries.
- Local MariaDB connections are reused for 60 seconds. SMTP calls time out after 4 seconds instead of hanging indefinitely when offline. Outbound email **still requires Internet**; this patch does not provide a durable email queue or retry.
- WhiteNoise and Waitress can serve the app and static assets without any CDN or Internet connection once installed and prepared.
- Cloud sync is independent of browser page requests and can be configured from `.env`. EDGE remains the default authority; sync requires connectivity to cloud. The startup guard now correctly starts background workers under `runserver --noreload`, while skipping threads during management commands.

## Installation on Windows Edge Server
1. **Back up** the current project, `.env`, MariaDB database and media before replacing any files. The archive intentionally excludes virtual environments, git history, `.env`, database files, logs and uploaded media for security/size. Copy the improved source into an existing project while keeping those local files.
2. Activate the existing environment in the folder containing `manage.py`:

   ```powershell
   cd "C:\Users\YourUsername\Desktop\CompuLab"
   .\.venv\Scripts\Activate.ps1
   # Install only new deployment dependencies; do not change Django yet.
   python -m pip install "whitenoise>=6.6,<7" "waitress>=3.0,<4"
   ```

3. Edit your **existing** `.env` (not `.env.example`):

   ```ini
   SITE_URL=http://your-lab-server-ip:8000
   DJANGO_DEBUG=false
   EMAIL_TIMEOUT=4
   CLOUD_SYNC_ROLE=edge
   ```

4. Build local static assets and verify Django:

   ```powershell
   python manage.py check
   python manage.py collectstatic --noinput
   ```

5. Stop any older `runserver` instance using port 8000, then start `start_compulab_fast.bat` from the same folder as `manage.py`. Or run:

   ```powershell
   python -m waitress --listen=0.0.0.0:8000 --threads=8 compulab.wsgi:application
   ```

6. On any client connected to the **same LAN**, open `http://your-lab-server-ip:8000`. Confirm Windows Firewall allows inbound TCP port 8000 on Private networks. Configure a static DHCP lease for the Edge Server so its LAN IP does not change.
7. Disconnect the router's WAN/Internet **but leave LAN/Wi-Fi running**; refresh login, dashboard, charts, calendar, inventory and local reservations. They should still load from the Edge server; when the Edge server or LAN is down, the web UI is not reachable.

## Important boundaries
- Email verification links sent by Gmail can only be sent when Internet access returns. The present code does not queue failed emails; use an explicit resend action after reconnection. `EMAIL_TIMEOUT=4` limits each SMTP request, but creating users/triggering multiple email sends can still delay an action briefly.
- A browser opening the public `https://your-domain.example` URL **cannot** access local Edge data during an Internet outage. Use the local LAN URL instead.
- This archive does **not** provide cloud-to-edge failover when the Edge server itself is powered off; that is a separate architecture concern.
- When `DJANGO_DEBUG=false`, WhiteNoise serves static assets but **not uploaded media**. Configure an authenticated/suitable media service or web server for user uploads/profile photos before relying on their availability in production.
- Do not expose port 8000 to the public Internet; it is intended for the trusted LAN only. Do not keep the development default SECRET_KEY or PC_AGENT_SHARED_SECRET in production.
- **Database/framework compatibility:** This ZIP's migration headers say **Django 6.0.1**, but its original `requirements.txt` says `Django>=4.2,<5.1`. The original Django range is retained to avoid an unexpected upgrade. Django 6.0 requires **MariaDB 10.6+**, while a MariaDB 10.4 XAMPP instance may still be in use. **Do not run `pip install -r requirements.txt` on an existing working environment or upgrade Django until you have checked your exact installed Django and database versions.** Install only `whitenoise` and `waitress` as shown. Merge and test this patch before using it with a newer Cloud Phase 2/3 branch.

## Troubleshooting
- `DisallowedHost`: check SITE_URL corresponds to the LAN host and port.
- Charts/calendar blank: run `collectstatic` again and check that `static/vendor/` files are present in project source.
- CSS/JS 404 in DEBUG=false: verify WhiteNoise installed and `staticfiles/` generated.
- Server unreachable: check Edge server power, MariaDB, LAN isolation/guest Wi-Fi and firewall, then check IP/port.
- Cloud unreachable: local bookings should still work; cloud-originated actions need reconciliation when online.
