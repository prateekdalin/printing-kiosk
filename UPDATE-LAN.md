# Upgrade the existing kiosk (LAN mode)

Keep existing `.env`, database, uploads, logs and venv. Stop the manually running Gunicorn and Quick Tunnel with Ctrl+C in their respective terminals. Do not run the public Quick Tunnel in LAN-only mode. If its service exists, disable it first. The history tracks committed order creation, status/payment/job/error changes and deletion, from this upgrade onward. Existing live orders are imported as snapshots; previously deleted orders cannot be recovered. `database/orders.db` is the persistent file; `/admin/logs/download` exports all events to CSV. No uploaded PDF contents or PINs are included in the history. Filenames and error messages may be personal information: restrict access and set a retention policy before production. CUPS completion is not independent proof of physical output.

Copy the files in this update into the existing repository (do not replace the whole directory). Activate the venv, install requirements and test:

```bash
cd ~/printing-kiosk
source venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Confirm your LAN address/subnet using `ip -4 addr` and `ip -4 route`. Reserve the Pi's LAN IP in the router. The example config assumes 192.168.29.33 and 192.168.29.0/24; change these if different. Edit `.env` and append `LAN_UPLOAD_URL=http://192.168.29.33:8080` once. Keep your actual PRINTER_NAME and other secrets. Do not add real `.env` to Git. On a trusted test LAN only (HTTP is not encrypted; use HTTPS for real payments or customer documents).

```bash
sudo apt install -y nginx
sudo install -m 644 deploy/printing-kiosk-lan.conf /etc/nginx/sites-available/printing-kiosk-lan
sudo ln -sfn /etc/nginx/sites-available/printing-kiosk-lan /etc/nginx/sites-enabled/printing-kiosk-lan
sudo nginx -t
sudo systemctl enable --now nginx
sudo systemctl reload nginx
```

Follow Section 9 of DEPLOYMENT.md to install the Gunicorn systemd unit. Keep its loopback bind. Skip Section 10 for LAN-only mode. Test from a second device on the same Wi-Fi: `http://192.168.29.33:8080/`, `/kiosk`, `/admin`. Verify QR and dummy order, then clear orders and confirm history and CSV still show the order. Reboot and verify `systemctl is-active cups printing-kiosk nginx`. Router client isolation may block device access; do not forward port 8080 to the internet. Nginx config is IPv4 only. Existing unrelated nginx sites are not modified. Automatic service startup is not desktop browser autostart.
