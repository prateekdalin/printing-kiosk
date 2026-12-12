# Printing Kiosk — setup and operation

Tested baseline: Raspberry Pi OS / Debian (64-bit), Python 3.13, CUPS and an HP USB printer. Other Debian-based Linux devices and CUPS-compatible printers should work with suitable drivers, but are not validated. Use dummy PDFs and Razorpay test keys. Commands assume `~/printing-kiosk`, a normal sudo-capable Linux user and a trusted LAN. Do not forward router ports.

## 1. Install and clone

```bash
sudo apt update
sudo apt install -y git curl python3 python3-venv python3-pip cups cups-client cups-ipp-utils nginx
sudo systemctl enable --now cups cups.socket
cd ~
git clone YOUR_ACTUAL_GITHUB_CLONE_URL printing-kiosk
cd printing-kiosk
```

Replace the clone URL. If updating an existing installation, use section 8 instead.

## 2. Configure and test your printer

Connect and power on the printer. Run:

```bash
lsusb
lpinfo -v
lpstat -p -d
sudo usermod -aG lpadmin,lp "$USER"
```

Log out and back in. If there is no working queue, open `http://localhost:631/admin` on the Linux host. For a headless Pi, use `ssh -L 8631:127.0.0.1:631 USER@PI_IP` on your computer and open `http://localhost:8631/admin`. Choose Add Printer, select the correct device and driver, configure A4/monochrome and supported duplex. Install a compatible model driver if necessary (e.g. HPLIP for supported HP models). Not all printers are supported.

```bash
lpstat -p -d
read -r -p 'Enter exact CUPS queue name: ' PRINTER_NAME
lpoptions -p "$PRINTER_NAME" -l
printf 'Printing Kiosk - CUPS test\n' > /tmp/kiosk-test.txt
lp -d "$PRINTER_NAME" /tmp/kiosk-test.txt
lpstat -o "$PRINTER_NAME"
```

Confirm a page physically prints. If plain text is unsupported, use a dummy PDF or the CUPS test page. Save the exact queue name for `.env`.

## 3. Install Python and configure the application

```bash
cd ~/printing-kiosk
python3 -m venv venv
source venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
mkdir -p database uploads logs
chmod 700 database uploads logs
cp -n .env.example .env
chmod 600 .env
python -c 'import secrets; print(secrets.token_hex(32))'
nano .env
```

Fill `FLASK_SECRET_KEY` with the generated value, set a strong unique `ADMIN_PASSWORD`, set `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` from Razorpay Test Mode, and enter the exact `PRINTER_NAME`. Leave `LAN_UPLOAD_URL=` empty for public QR generation. Never publish `.env`, databases, uploads or logs. Requirements include `setuptools<82` for the Razorpay dependency.

```bash
python -m unittest discover -s tests -v
```

Proceed only if tests pass.

## 4. Install backend automation

Stop any manually running Gunicorn first (Ctrl+C in its terminal). From the project directory:

```bash
PROJECT_DIR="$(pwd -P)"
sed -e "s|/home/YOUR_LINUX_USER/printing-kiosk|$PROJECT_DIR|g" -e "s|YOUR_LINUX_USER|$USER|g" deploy/printing-kiosk.service | sudo tee /etc/systemd/system/printing-kiosk.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now printing-kiosk
curl http://127.0.0.1:5000/health
```

Expected `{"status":"ok"}`. If starting, retry after a few seconds. Do not launch Gunicorn manually while this service is active. Keep port 5000 bound to localhost.

## 5. Enable local Wi-Fi and restricted public proxy

```bash
ip -4 route
hostname -I
nano deploy/printing-kiosk-lan.conf
```

Replace the example `192.168.29.0/24` with your trusted LAN subnet (from `ip -4 route`). Do not use `allow all`. Then:

```bash
for name in printing-kiosk-lan printing-kiosk-public; do
  sudo install -m 644 "deploy/$name.conf" "/etc/nginx/sites-available/$name"
  sudo ln -sfn "/etc/nginx/sites-available/$name" "/etc/nginx/sites-enabled/$name"
done
sudo nginx -t && sudo systemctl enable --now nginx && sudo systemctl reload nginx
```

On a device connected to the same Wi-Fi, open `http://PI_IP:8080/kiosk` and `http://PI_IP:8080/admin`. Replace PI_IP with the LAN IP. Reserve this IP in your router if possible. HTTP is for trusted local networks only.

Test the public proxy before enabling any tunnel:

```bash
for path in / /admin /kiosk /api/admin /api/kiosk /admin/logs /verify-pin; do
  printf '%s ' "$path"
  curl -s -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:8081$path"
done
```

Expect 200 for `/` (503 if maintenance is on), 403 for every other listed path. Stop if this is not true. Public port 8081 listens on localhost only and allows upload, payment verification and CSS. Never point a public tunnel at 5000 or 8080.

## 6. Public upload tunnel and automatic QR

Install cloudflared from the official Debian package repository (or follow https://pkg.cloudflare.com/ for other supported distributions):

```bash
sudo mkdir -p --mode=0755 /usr/share/keyrings
curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" | sudo tee /etc/apt/sources.list.d/cloudflared.list
sudo apt update
sudo apt install -y cloudflared
cloudflared --version
```

Ensure cloudflared is available to systemd (normally `/usr/bin/cloudflared`).

```bash
cd ~/printing-kiosk
PROJECT_DIR="$(pwd -P)"
sed -e "s|/home/YOUR_LINUX_USER/printing-kiosk|$PROJECT_DIR|g" -e "s|YOUR_LINUX_USER|$USER|g" deploy/printing-kiosk-tunnel.service | sudo tee /etc/systemd/system/printing-kiosk-tunnel.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now printing-kiosk-tunnel
journalctl -u printing-kiosk-tunnel -n 40 --no-pager
```

Stop any old manual/legacy kiosk tunnel first. Do not disable unrelated shared tunnels. Open local `/kiosk` and scan the QR using mobile data. Confirm upload opens and public `/admin`, `/kiosk`, `/api/admin`, `/api/kiosk`, `/admin/logs` and `/verify-pin` are forbidden. Test PDF upload, Razorpay test payment, PIN, physical printing and history. Quick Tunnel URLs change on restart; QR updates automatically. Quick Tunnels are for development, not production.

## 7. Optional private remote admin (Tailscale)

Use Tailscale Serve, not Funnel or router port forwarding. Install Tailscale from https://tailscale.com/download on the Pi and your admin phone/laptop, sign in to the same tailnet, restrict access to trusted operator devices in tailnet policy, and enable HTTPS certificates when prompted. If already installed, check existing Serve configuration first and use an unused HTTPS port (8443 here).

```bash
cd ~/printing-kiosk
sudo install -m 644 deploy/printing-kiosk-remote-admin.conf /etc/nginx/sites-available/printing-kiosk-remote-admin
sudo ln -sfn /etc/nginx/sites-available/printing-kiosk-remote-admin /etc/nginx/sites-enabled/printing-kiosk-remote-admin
sudo nginx -t && sudo systemctl reload nginx
sudo tailscale serve status
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8082
```

Open the HTTPS URL printed by Serve, with `/admin` appended. Verify from mobile data with Tailscale connected; the same URL should be inaccessible without tailnet access. The app still requires its admin password. Serve persists across reboots. To stop this specific listener: `sudo tailscale serve --https=8443 off`. Do not use Funnel. Do not overwrite an existing listener. Public Cloudflare admin routes remain blocked.

## 8. Updating an existing installation

Back up privately before updating. Stop the kiosk tunnel and backend (do not stop unrelated services). Copy `.env`, `database/`, `uploads/`, `logs/` outside the Git directory with restricted permissions, including any SQLite WAL files. Resolve local source changes before pulling; do not reset or delete runtime files.

```bash
cd ~/printing-kiosk
git status
git pull --ff-only origin main
source venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Reinstall updated Nginx and systemd configuration using sections 4–6 (and 7 if wanted), preserving your actual LAN subnet. If updating from the previously tested Pi configuration, the existing service name is `printing-kiosk-tunnel`. An older guide used `printing-kiosk-quick-tunnel`; stop/disable that unit if it exists and belongs to this kiosk, so there is only one tunnel. Check `.env` has empty LAN_UPLOAD_URL. Restart the backend and tunnel, then repeat access and print tests. Do not start the public tunnel if the proxy restriction test fails.

## 9. Admin controls and printer status

Log in to `/admin`. **Turn system OFF** pauses new uploads and PIN print releases; **Turn system ON** resumes them. The setting survives restarts and Clear All Orders. Admin remains reachable, payment callbacks for existing orders remain allowed, and already submitted CUPS jobs are not cancelled. Pending orders/PINs can still expire normally; contact affected customers and reconcile payments. This is not a physical power switch, emergency stop or refund function.

Printer state comes from CUPS (`lpstat -p QUEUE -l` and `lpstat -a QUEUE`), refreshed with the dashboard. IDLE does not guarantee physical connectivity, paper or toner. Check printer hardware and CUPS if needed. Order logs retain one summary row per order; clearing live orders does not erase history.

## 10. Start, stop and manage automation

```bash
# Enable auto-start AND start now
sudo systemctl enable --now cups cups.socket nginx printing-kiosk
sudo systemctl enable --now printing-kiosk-tunnel

# Disable automatic public access AND stop now
sudo systemctl disable --now printing-kiosk-tunnel

# Disable backend auto-start AND stop now (also stop tunnel first)
sudo systemctl disable --now printing-kiosk

# Start backend/tunnel now without changing boot enablement
sudo systemctl start printing-kiosk
sudo systemctl start printing-kiosk-tunnel

# Stop only temporarily (boot settings unchanged)
sudo systemctl stop printing-kiosk-tunnel
sudo systemctl stop printing-kiosk

# Restart after source or .env updates
sudo systemctl restart printing-kiosk
sudo systemctl restart printing-kiosk-tunnel

# Inspect boot settings, running status and logs
systemctl is-enabled cups cups.socket printing-kiosk nginx printing-kiosk-tunnel
systemctl is-active cups cups.socket printing-kiosk nginx printing-kiosk-tunnel
journalctl -u printing-kiosk -n 50 --no-pager
journalctl -u printing-kiosk-tunnel -n 50 --no-pager
```

For a dedicated kiosk only, if you also want to stop/disable shared infrastructure: `sudo systemctl disable --now nginx cups.path cups.socket cups.service`. This affects other sites/printers on the machine. Re-enable with `sudo systemctl enable --now cups.path cups.socket cups.service nginx`. CUPS can be socket-activated and may be inactive while idle. If stopping a tunnel leaves a stale QR, remove `static/kiosk-url.txt` and `static/kiosk-qr.png` after the tunnel stops.

## 11. Final cold boot test

Use `sudo poweroff`, wait for shutdown, disconnect and reconnect power. Without SSH, open local kiosk/admin, scan the new QR on mobile data, check public forbidden routes, perform a dummy test payment and print, verify order history and maintenance mode persistence. Then check the services and `/health` using the commands above. Remote admin is optional and should be tested independently. A systemd backend does not automatically launch a graphical browser.

This is a prototype. Review SECURITY.md before real payments or documents. Real-world printer compatibility, payment reconciliation, privacy, network access and reliable recovery need separate validation.
