# Printing Kiosk — Complete Setup Guide

For Raspberry Pi OS or Debian/Ubuntu Linux with systemd, Python 3.10+ and a CUPS-compatible printer. Run commands as your normal Linux user, not root unless `sudo` is shown. Use test credentials and dummy PDFs only. Windows/macOS and individual printer models have not been validated.

## 1. Prepare a clean installation

On an existing installation, stop the old kiosk service and back up the old project (including its private database, uploads and `.env`) before replacing it. Do not remove unrelated services, printer queues or packages. Inspect first:

```bash
systemctl list-unit-files | grep -Ei 'printing-kiosk|cloudflared|cups'
lpstat -t
ls -ld ~/printing-kiosk
```

If replacing an existing `~/printing-kiosk` installation, stop its service (if present), stop its dedicated tunnel process, then rename the directory:

```bash
sudo systemctl stop printing-kiosk
mv ~/printing-kiosk ~/printing-kiosk-backup-$(date +%Y%m%d-%H%M%S)
```

Skip these two commands on a fresh device. Do not stop a shared Cloudflare service. Keep backups private.

## 2. Install system dependencies and source code

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip cups cups-client cups-ipp-utils git unzip curl
sudo systemctl enable --now cups
python3 --version
```

Copy the release ZIP to the Linux user's home directory (e.g. from Windows PowerShell: `scp printing-kiosk.zip USER@PI_IP:~/`). Then:

```bash
cd ~
unzip printing-kiosk.zip
cd ~/printing-kiosk
```

Alternatively, once published, clone the GitHub repository using its actual HTTPS clone URL instead of extracting the ZIP. The remaining commands assume `~/printing-kiosk`.

## 3. Connect and configure the printer

Switch on the printer. For USB, connect it directly to the host. For network printing, connect the printer and host to the same reachable network.

```bash
lsusb
lpinfo -v
lpstat -p -d
```

For driverless network printers, `ippfind` can help discover IPP endpoints. For a USB printer, use its detected device in CUPS. If not detected or no suitable driver exists, install the printer manufacturer's Linux driver or a compatible distribution driver for your CPU architecture. Do not assume every USB printer is supported.

Allow your operator account to configure CUPS:

```bash
sudo usermod -aG lpadmin,lp "$USER"
```

Log out and back in, then open `http://localhost:631/admin` in a browser on the Linux host. For a headless Pi, run `ssh -L 8631:127.0.0.1:631 USER@PI_IP` on your laptop and visit `http://localhost:8631/admin`. Keep that SSH session open.

Choose **Add Printer**, authenticate with your Linux account, select the detected printer, and choose the driverless option (if supported) or correct model driver. Give the queue a simple name, e.g. `KioskPrinter`. Set paper size (A4 if appropriate), monochrome output and supported duplex defaults. Do not enable printer sharing unless needed. An existing working queue may be reused; to remove an obsolete queue only, use `sudo lpadmin -x OLD_QUEUE_NAME` after verifying its identity.

```bash
lpstat -t
lpoptions -p KioskPrinter -l
printf 'Printing Kiosk - CUPS test\n' > /tmp/kiosk-test.txt
lp -d KioskPrinter /tmp/kiosk-test.txt
lpstat -o KioskPrinter
```

Replace `KioskPrinter` with your actual queue name in every command. Confirm a physical page prints before proceeding. If plain text is unsupported, print a dummy PDF with `lp -d KioskPrinter /path/to/test.pdf` or use the CUPS web interface's test page. Check `sudo journalctl -u cups -n 50 --no-pager` if printing fails. Validate duplex separately if supported.

## 4. Install Python dependencies

```bash
cd ~/printing-kiosk
python3 -m venv venv
source venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
mkdir -p database uploads logs
chmod 700 database uploads logs
```

If a dependency fails on ARM or 32-bit Linux, check Python version, architecture and availability of compatible wheels. Do not bypass failed dependencies. A 64-bit OS is preferable where supported.

## 5. Configure the environment

```bash
cp .env.example .env
chmod 600 .env
python -c 'import secrets; print(secrets.token_hex(32))'
lpstat -p -d
nano .env
```

Fill all five fields (replace every example value):

```dotenv
FLASK_SECRET_KEY=YOUR_GENERATED_SECRET
ADMIN_PASSWORD=YOUR_STRONG_PASSWORD
RAZORPAY_KEY_ID=rzp_test_YOUR_KEY_ID
RAZORPAY_KEY_SECRET=YOUR_TEST_KEY_SECRET
PRINTER_NAME=YOUR_PRINTER_NAME
```

Generate Razorpay test API keys from the Razorpay dashboard in Test Mode. Use the exact CUPS queue name, not necessarily the printer's advertised model. The current backend has a legacy HP fallback if the variable is absent, so always set `PRINTER_NAME`. Never commit `.env`, runtime files or keys. Save nano with Ctrl+O, Enter, Ctrl+X.

## 6. Test and start manually

```bash
python -m unittest discover -s tests -v
gunicorn --workers 1 --threads 4 --timeout 120 --bind 127.0.0.1:5000 wsgi:app
```

Leave Gunicorn running. In a second terminal on the host:

```bash
curl http://127.0.0.1:5000/health
```

Expected: `{"status":"ok"}`. Open these URLs in the host browser:

- `http://127.0.0.1:5000/` — upload
- `http://127.0.0.1:5000/kiosk` — kiosk display
- `http://127.0.0.1:5000/admin` — operator login

For headless access, run `ssh -L 5000:127.0.0.1:5000 USER@PI_IP` from your laptop, then use the same URLs there. Keep the connection open. Do not bind Gunicorn to the public network: this application trusts a reverse proxy.

## 7. Enable phone uploads and QR (optional development test)

Install `cloudflared` using the official Linux instructions for your architecture: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/ . Check `uname -m` and `cloudflared --version`. Then, while Gunicorn is running, in a separate terminal:

```bash
cd ~/printing-kiosk
source venv/bin/activate
python run_quick_tunnel.py
```

Open or refresh `/kiosk`. The helper writes the generated upload URL and QR into `static/`; the kiosk polls every 10 seconds. Scan from your phone. The public URL changes when the tunnel restarts. Stop the helper with Ctrl+C when finished. Quick Tunnels expose the application routes; use only synthetic PDFs and test payments. Do not share the URL publicly.

## 8. Complete a physical end-to-end test

1. Upload a one-page dummy PDF from the phone (or local upload page).
2. Choose one copy and single-sided printing; check the price (default ₹2/page/copy).
3. Complete a Razorpay Test Mode payment using its test payment details; obtain the PIN.
4. Select the document on `/kiosk`, enter the PIN and submit once.
5. Check the physical page and order status, then check `lpstat -t` and `logs/app.log`.
6. Try a wrong PIN, duplicate release and printer offline scenario with dummy orders. Test double-sided output only if supported. Never blindly retry a job after a timeout; reconcile with CUPS first.

Smoke tests do not perform real payments or print. A successful CUPS submission is not proof of physical output.

## 9. Automatic backend startup (systemd)

Stop the manual Gunicorn process with Ctrl+C before installing the service. From the project directory, as your normal user:

```bash
cd ~/printing-kiosk
mkdir -p database uploads logs
chmod 700 database uploads logs
chmod 600 .env
sudo usermod -aG lp "$USER"
PROJECT_DIR="$(pwd -P)"
sed -e "s|/home/YOUR_LINUX_USER/printing-kiosk|$PROJECT_DIR|g" \
    -e "s|YOUR_LINUX_USER|$USER|g" \
    deploy/printing-kiosk.service > /tmp/printing-kiosk.service
sudo install -m 644 /tmp/printing-kiosk.service /etc/systemd/system/printing-kiosk.service
sudo systemctl daemon-reload
sudo systemctl enable --now printing-kiosk
systemctl status printing-kiosk --no-pager
curl http://127.0.0.1:5000/health
```

Use a conventional project path without spaces for these unit templates. The provided service uses the project's virtual environment and runs under your own Linux account. Inspect failures with `sudo journalctl -u printing-kiosk -n 100 --no-pager`.

## 10. Automatic QR tunnel (optional, temporary testing only)

This additional service starts the existing Quick Tunnel helper on boot. It is not needed for local printing. Stop the manually running helper first; do not run multiple tunnels for the same test. Skip this section if you do not want public access after reboot.

```bash
cd ~/printing-kiosk
PROJECT_DIR="$(pwd -P)"
CLOUDFLARED_DIR="$(dirname "$(command -v cloudflared)")"
```

Confirm `cloudflared` is installed before continuing. Create the unit:

```bash
sudo tee /etc/systemd/system/printing-kiosk-quick-tunnel.service >/dev/null <<UNIT
[Unit]
Description=Printing Kiosk temporary QR tunnel
After=network-online.target printing-kiosk.service
Wants=network-online.target
Requires=printing-kiosk.service

[Service]
Type=simple
User=$USER
WorkingDirectory=$PROJECT_DIR
Environment=PATH=$CLOUDFLARED_DIR:/usr/local/bin:/usr/bin:/bin
ExecStart=$PROJECT_DIR/venv/bin/python $PROJECT_DIR/run_quick_tunnel.py
KillSignal=SIGINT
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now printing-kiosk-quick-tunnel
sudo journalctl -u printing-kiosk-quick-tunnel -n 50 --no-pager
```

To disable public access: `sudo systemctl disable --now printing-kiosk-quick-tunnel`. If the helper was killed abruptly, remove stale `static/kiosk-url.txt` and `static/kiosk-qr.png` after stopping it. The included named-tunnel template is a separate option requiring a Cloudflare domain and credentials; the current kiosk QR validation only accepts Quick Tunnel hostnames, so a named tunnel does not provide automatic QR functionality without code changes.

## 11. Reboot and verify

```bash
sudo reboot
```

Reconnect after reboot, then:

```bash
systemctl is-active cups printing-kiosk
systemctl is-enabled printing-kiosk
curl http://127.0.0.1:5000/health
lpstat -t
```

If using the optional QR service, check `systemctl status printing-kiosk-quick-tunnel --no-pager` and scan the new QR. Repeat a dummy physical print. Backend startup does not automatically launch a desktop browser; on a graphical Linux device open `/kiosk` and use browser fullscreen, or configure desktop-specific autostart separately.

## 12. Routine operation and troubleshooting

| Problem | Check |
|---|---|
| App will not start | `.env`, virtual environment, `sudo journalctl -u printing-kiosk -n 100` |
| Printer missing | USB/network connection, `lpinfo -v`, model driver |
| Wrong queue / print fails | `lpstat -t`, exact `PRINTER_NAME`, CUPS logs |
| Payment fails | Razorpay Test Mode credentials and internet connection |
| QR missing | Helper/service logs, internet access, generated static files |
| Port 5000 busy | `sudo ss -ltnp` and identify the old process before stopping it |

After editing `.env` or application code, run `sudo systemctl restart printing-kiosk`. For updates, back up `.env`, database, uploads and logs privately; preserve them unless intentionally conducting a clean test. Reinstall changed requirements and rerun smoke tests.

## 13. Before real customer use

This release is a development prototype. The public tunnel exposes kiosk/order metadata and PIN endpoints; restrict operator-only routes and review access control, CSRF, payment reconciliation, duplicate-print recovery, privacy, dependency security and retention. Confirm monochrome and duplex settings on each printer. Do not use real payments or customer documents until these issues are resolved. See `SECURITY.md` for details.
