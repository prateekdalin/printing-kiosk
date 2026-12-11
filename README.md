# Printing Kiosk

A Raspberry Pi–hosted self-service PDF printing system. Customers upload a PDF using their phones, pay through Razorpay and receive a four-digit PIN. At the physical kiosk they select their document and enter the PIN to release the job to a CUPS printer.

## Features

- Mobile PDF upload with page counting, copy count and single/double-sided selection
- Server-side payment signature and captured-payment validation
- PIN-authorized printing with expiry and attempt limits
- Light-mode kiosk with a stationary QR sidebar, live clock and automatic order updates
- Password-protected administration and order management
- SQLite persistence and request-driven file cleanup
- Cloudflare Quick Tunnel integration with automatically generated upload QR
- Gunicorn and systemd deployment templates

## Architecture

```mermaid
flowchart LR
    Phone[Customer phone] --> Tunnel[Cloudflare Tunnel]
    Tunnel --> Flask[Flask application on Raspberry Pi]
    Kiosk[Kiosk browser] --> Flask
    Admin[Admin browser] --> Flask
    Flask --> SQLite[(SQLite orders)]
    Flask --> Files[Temporary PDF storage]
    Flask <--> Pay[Razorpay]
    Flask --> CUPS[CUPS print queue]
    CUPS --> Printer[Printer]
    QR[Quick Tunnel manager] --> Kiosk
```

## Setup (Linux / Raspberry Pi)

Requires Python 3.10+ (3.11 recommended), CUPS, an installed printer queue, and Razorpay test credentials. Install `cloudflared` separately if remote access is needed.

```bash
sudo apt update
sudo apt install python3-venv cups cups-client
python3 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
python -c 'import secrets; print(secrets.token_hex(32))'
lpstat -p -d
nano .env
```

Paste the generated secret into `FLASK_SECRET_KEY`, choose a strong admin password, enter your Razorpay **test** keys, and set `PRINTER_NAME` to your CUPS queue. Configure the printer in CUPS before proceeding. Never commit `.env`.

Start locally:

```bash
gunicorn --workers 1 --threads 4 --timeout 120 --bind 127.0.0.1:5000 wsgi:app
```

Open `http://127.0.0.1:5000/kiosk` on the Pi. From another terminal, activate the same virtual environment and run `python run_quick_tunnel.py` to generate a temporary public upload URL and QR. The QR is removed on normal tunnel exit. Quick Tunnels are intended for testing, not production. See [deployment instructions](DEPLOYMENT.md) before exposing the app publicly.

| Route | Purpose |
|---|---|
| `/` | Customer upload |
| `/kiosk` | Document selection and PIN release |
| `/admin` | Operator login and dashboard |
| `/health` | Basic application health |
| `/api/kiosk` | Live kiosk data |

## Workflow

Upload PDF → select print options → pay → receive PIN → select order at kiosk → verify PIN → submit CUPS job → poll status.

Default rate: INR 2 per PDF page per copy. PDF limit: 20 MiB request limit, up to 500 pages; 1–20 copies. PIN lifetime: 30 minutes. Printer support for duplex depends on the configured queue. The app accepts only black-and-white orders; configure the CUPS queue to enforce monochrome output.

## Project layout

```text
app.py                  Flask application and business logic
wsgi.py                 Gunicorn entry point
run_quick_tunnel.py     Temporary tunnel and QR generation
templates/              Customer, kiosk, payment and admin pages
static/css/             Shared styling
deploy/                 systemd and named tunnel examples
tests/                  Offline smoke tests
```

Runtime folders (`database/`, `uploads/`, `logs/`) are created automatically and excluded from Git.

## Tests and limitations

```bash
python -m unittest discover -s tests -v
```

Tests use an isolated copy, fake credentials and mocked external services; they do not charge or print. Real payment, printer, browser and reboot testing must be performed on the target Pi. This is a development project, not a production-certified payment or printing service. See [security notes](SECURITY.md) for known risks, especially publicly accessible filenames and unresolved payment/print recovery.

## License

No license has been selected yet. The repository owner should choose a license before inviting redistribution or contributions.
