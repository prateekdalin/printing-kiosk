import csv
import io
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import uuid
from datetime import datetime, timedelta
from functools import wraps

import pymupdf as fitz
import qrcode
import razorpay
from dotenv import load_dotenv
from flask import (
    Flask, abort, jsonify, redirect, render_template, request,
    session, url_for, Response, send_file,
)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")

if not all([app.secret_key, ADMIN_PASSWORD, RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET]):
    raise RuntimeError(
        "Missing configuration. Set FLASK_SECRET_KEY, ADMIN_PASSWORD, "
        "RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in the project .env file."
    )
if len(app.secret_key) < 32:
    raise RuntimeError("FLASK_SECRET_KEY must be at least 32 characters long.")

# Cloudflare Tunnel is the single trusted reverse proxy in this project.
# This allows Flask to recognize the original HTTPS scheme and visitor IP.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


class RequestAwareSecureCookieSessionInterface(SecureCookieSessionInterface):
    """Use Secure cookies on HTTPS, while allowing local HTTP development."""

    def get_cookie_secure(self, app):
        # ProxyFix makes request.is_secure reflect Cloudflare's original scheme.
        # Local Wi-Fi HTTP requests therefore get a non-Secure cookie, while
        # HTTPS requests through Cloudflare continue to get Secure cookies.
        return request.is_secure


app.session_interface = RequestAwareSecureCookieSessionInterface()

app.config.update(
    MAX_CONTENT_LENGTH=20 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=False,  # Actual value is selected per request above.
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=2),
    SESSION_REFRESH_EACH_REQUEST=True,
)

UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")
DATABASE = os.path.join(BASE_DIR, "database", "orders.db")
LOG_FOLDER = os.path.join(BASE_DIR, "logs")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(os.path.dirname(DATABASE), exist_ok=True)
os.makedirs(LOG_FOLDER, exist_ok=True)

PRINTER_NAME = os.getenv("PRINTER_NAME") or "YOUR_PRINTER_NAME"
LAN_UPLOAD_URL = os.getenv("LAN_UPLOAD_URL", "").strip().rstrip("/")
if LAN_UPLOAD_URL and not re.fullmatch(r"http://(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?::[0-9]{1,5})?", LAN_UPLOAD_URL):
    raise RuntimeError("LAN_UPLOAD_URL must be an HTTP IPv4 address with optional port")
PRICE_PER_PAGE_PAISE = 200  # INR 2 per PDF page per copy
MAX_PDF_PAGES = 500
UNPAID_RETENTION_HOURS = 24
EXPIRED_RETENTION_HOURS = 24
FAILED_FILE_RETENTION_DAYS = 7
PIN_LIFETIME_MINUTES = 30
MAX_PIN_ATTEMPTS = 5
PIN_LOCK_MINUTES = 5

razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

logging.basicConfig(
    filename=os.path.join(LOG_FOLDER, "app.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("printing_kiosk")


# ---------------------------------------------------------------------------
# Database helpers and non-destructive schema migration
# ---------------------------------------------------------------------------
def get_db():
    conn = sqlite3.connect(DATABASE, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = get_db()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                filename TEXT,
                stored_filename TEXT,
                pages INTEGER,
                print_type TEXT,
                sides TEXT,
                copies INTEGER,
                status TEXT,
                created_at TEXT
            )
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS kiosk_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT OR IGNORE INTO kiosk_settings VALUES ('enabled', '1')")
        existing = {
            row[1] for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        additions = {
            "pin_hash": "TEXT",
            "pin_attempts": "INTEGER DEFAULT 0",
            "pin_locked_until": "TEXT",
            "pin_expires_at": "TEXT",
            "authorized_at": "TEXT",
            "cups_job_id": "TEXT",
            "print_error": "TEXT",
            # Existing records are treated as legacy paid orders to avoid
            # unexpectedly blocking jobs created before payment integration.
            "payment_status": "TEXT DEFAULT 'PAID'",
            "razorpay_order_id": "TEXT",
            "amount_paise": "INTEGER",
        }
        for name, datatype in additions.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {name} {datatype}")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS security_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key TEXT NOT NULL,
                event_time TEXT NOT NULL
            )
        """)
        # Keep audit events in the same transactional SQLite file, independent
        # of live orders. Deliberately no foreign key/cascade to orders.
        conn.execute("""CREATE TABLE IF NOT EXISTS order_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_at TEXT NOT NULL, order_id TEXT NOT NULL, filename TEXT,
            event TEXT NOT NULL, status TEXT, payment_status TEXT,
            cups_job_id TEXT, print_error TEXT
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_history_order ON order_history(order_id)")
        conn.execute("""INSERT INTO order_history
            (event_at, order_id, filename, event, status, payment_status, cups_job_id, print_error)
            SELECT datetime('now'), order_id, filename, 'EXISTING_ORDER', status,
                   payment_status, cups_job_id, print_error FROM orders o
            WHERE NOT EXISTS (SELECT 1 FROM order_history h WHERE h.order_id = o.order_id)
        """)
        for name, action, row, event, condition in (
            ('history_insert', 'INSERT', 'NEW', 'ORDER_CREATED', ''),
            ('history_update', 'UPDATE', 'NEW', 'ORDER_UPDATED',
             'WHEN OLD.status IS NOT NEW.status OR OLD.payment_status IS NOT NEW.payment_status '
             'OR OLD.cups_job_id IS NOT NEW.cups_job_id OR OLD.print_error IS NOT NEW.print_error'),
            ('history_delete', 'DELETE', 'OLD', 'ORDER_REMOVED', ''),
        ):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {action} ON orders {condition}
                BEGIN INSERT INTO order_history
                (event_at, order_id, filename, event, status, payment_status, cups_job_id, print_error)
                VALUES (datetime('now'), {row}.order_id, {row}.filename, '{event}',
                        {row}.status, {row}.payment_status, {row}.cups_job_id, {row}.print_error); END
            """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_security_events_key_time ON security_events(event_key, event_time)")
        conn.commit()
    finally:
        conn.close()


def now_local():
    return datetime.now()


def safe_pdf_path(stored_filename):
    """Return a path only for a plain generated filename inside uploads/."""
    if not stored_filename:
        return None
    name = os.path.basename(stored_filename)
    if name != stored_filename or not name.lower().endswith(".pdf"):
        return None
    return os.path.join(UPLOAD_FOLDER, name)


def delete_pdf_file(stored_filename):
    path = safe_pdf_path(stored_filename)
    if path and os.path.isfile(path):
        try:
            os.remove(path)
            logger.info("Deleted uploaded PDF %s", os.path.basename(path))
            return True
        except OSError:
            logger.exception("Could not delete uploaded PDF %s", os.path.basename(path))
    return False


def record_rate_event(key, limit, window_seconds):
    """SQLite-backed rate limiter shared across requests and app restarts."""
    cutoff = (now_local() - timedelta(seconds=window_seconds)).isoformat()
    current = now_local().isoformat()
    conn = get_db()
    try:
        conn.execute("DELETE FROM security_events WHERE event_time < ?", (cutoff,))
        count = conn.execute(
            "SELECT COUNT(*) FROM security_events WHERE event_key = ? AND event_time >= ?",
            (key, cutoff),
        ).fetchone()[0]
        if count >= limit:
            conn.commit()
            return False
        conn.execute(
            "INSERT INTO security_events(event_key, event_time) VALUES (?, ?)",
            (key, current),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def client_ip():
    return request.remote_addr or "unknown"


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("admin"))
        return fn(*args, **kwargs)
    return wrapper


# ---------------------------------------------------------------------------
# Request security headers and basic same-origin POST protection
# ---------------------------------------------------------------------------
@app.before_request
def protect_post_requests():
    if request.method != "POST":
        return None

    # Reject browser cross-site form submissions. Normal same-origin forms,
    # including the Razorpay callback POST, continue to work.
    fetch_site = request.headers.get("Sec-Fetch-Site", "").lower()
    if fetch_site == "cross-site":
        abort(403)

    origin = request.headers.get("Origin")
    referer = request.headers.get("Referer")
    supplied = origin or referer
    if supplied:
        from urllib.parse import urlsplit
        parsed = urlsplit(supplied)
        if parsed.netloc and parsed.netloc.lower() != request.host.lower():
            abort(403)
    return None


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Cache-Control", "no-store")
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


# ---------------------------------------------------------------------------
# CUPS status refresh and privacy cleanup
# ---------------------------------------------------------------------------
def refresh_cups_statuses():
    """Mark confirmed completed jobs and remove their source PDFs."""
    try:
        completed = subprocess.run(
            ["lpstat", "-W", "completed", "-o", PRINTER_NAME],
            capture_output=True, text=True, timeout=10, check=False,
        )
        active = subprocess.run(
            ["lpstat", "-W", "not-completed", "-o", PRINTER_NAME],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if completed.returncode != 0 or active.returncode != 0:
            return
        completed_text = completed.stdout
    except (subprocess.TimeoutExpired, OSError):
        logger.exception("Unable to query CUPS status")
        return

    to_delete = []
    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT order_id, cups_job_id, stored_filename
            FROM orders
            WHERE status = 'PRINTING' AND cups_job_id IS NOT NULL
        """).fetchall()
        for row in rows:
            # Match the exact queue/job token, not a partial job number.
            token = f"{PRINTER_NAME}-{row['cups_job_id']}"
            if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])", completed_text):
                conn.execute("""
                    UPDATE orders
                    SET status = 'COMPLETED', print_error = NULL
                    WHERE order_id = ? AND status = 'PRINTING'
                """, (row["order_id"],))
                to_delete.append((row["order_id"], row["stored_filename"]))
        conn.commit()
    finally:
        conn.close()

    # Only delete after CUPS completion was confirmed and DB status committed.
    for order_id, stored_filename in to_delete:
        if delete_pdf_file(stored_filename):
            conn = get_db()
            try:
                conn.execute(
                    "UPDATE orders SET stored_filename = NULL WHERE order_id = ? AND status = 'COMPLETED'",
                    (order_id,),
                )
                conn.commit()
            finally:
                conn.close()


def cleanup_old_uploads():
    """Expire abandoned orders and delete old files without touching active jobs."""
    current = now_local()
    unpaid_cutoff = (current - timedelta(hours=UNPAID_RETENTION_HOURS)).isoformat()
    expired_cutoff = (current - timedelta(hours=EXPIRED_RETENTION_HOURS)).isoformat()
    failed_cutoff = (current - timedelta(days=FAILED_FILE_RETENTION_DAYS)).isoformat()
    conn = get_db()
    files = []
    try:
        rows = conn.execute("""
            SELECT order_id, stored_filename, status, payment_status, created_at, pin_expires_at
            FROM orders
            WHERE stored_filename IS NOT NULL
              AND status NOT IN ('PRINTING')
        """).fetchall()
        for row in rows:
            created = row["created_at"] or ""
            status = row["status"] or ""
            payment_status = row["payment_status"] or ""
            should_delete = False

            if payment_status != "PAID" and created < unpaid_cutoff:
                conn.execute("UPDATE orders SET status = 'PAYMENT_EXPIRED' WHERE order_id = ? AND status = 'PAYMENT_PENDING'", (row["order_id"],))
                should_delete = True
            elif status == "EXPIRED" and created < expired_cutoff:
                should_delete = True
            elif status in ("FAILED", "PAYMENT_FAILED", "PAYMENT_EXPIRED") and created < failed_cutoff:
                should_delete = True
            elif status == "UPLOADED" and row["pin_expires_at"]:
                try:
                    if current >= datetime.fromisoformat(row["pin_expires_at"]):
                        conn.execute("UPDATE orders SET status = 'EXPIRED', pin_hash = NULL WHERE order_id = ? AND status = 'UPLOADED'", (row["order_id"],))
                        should_delete = True
                except ValueError:
                    logger.warning("Invalid PIN expiry timestamp for order %s", row["order_id"])

            if should_delete:
                files.append((row["order_id"], row["stored_filename"]))
        conn.commit()
    finally:
        conn.close()

    for order_id, stored_filename in files:
        if delete_pdf_file(stored_filename):
            conn = get_db()
            try:
                conn.execute("UPDATE orders SET stored_filename = NULL WHERE order_id = ?", (order_id,))
                conn.commit()
            finally:
                conn.close()


@app.before_request
def periodic_housekeeping():
    # These routines are deliberately lightweight and safe to repeat.
    # CUPS is polled only on kiosk/admin/status endpoints below.
    if request.endpoint in {"home", "upload", "verify_payment", "kiosk", "kiosk_api", "admin", "admin_api"}:
        cleanup_old_uploads()


# ---------------------------------------------------------------------------
# Customer upload and Razorpay payment
# ---------------------------------------------------------------------------
def kiosk_enabled(conn=None):
    if conn is not None:
        row = conn.execute("SELECT value FROM kiosk_settings WHERE key='enabled'").fetchone()
        return bool(row and row[0] == '1')
    db = get_db()
    try:
        return kiosk_enabled(db)
    finally:
        db.close()


def printer_status():
    """Report CUPS queue state, not unverified physical connectivity."""
    try:
        env = dict(os.environ, LC_ALL='C')
        p = subprocess.run(['lpstat', '-p', PRINTER_NAME, '-l'], capture_output=True, text=True, timeout=3, env=env)
        a = subprocess.run(['lpstat', '-a', PRINTER_NAME], capture_output=True, text=True, timeout=3, env=env)
        detail = (p.stdout or p.stderr or 'No response from CUPS').strip()[:600]
        if p.returncode or a.returncode:
            state = 'UNAVAILABLE'
        elif 'disabled' in detail.lower() or 'not accepting' in a.stdout.lower():
            state = 'STOPPED / NOT ACCEPTING'
        elif 'now printing' in detail.lower():
            state = 'PRINTING'
        elif 'is idle' in detail.lower():
            state = 'IDLE'
        else:
            state = 'CHECK PRINTER'
        return {'state': state, 'detail': detail + '\n' + a.stdout.strip()[:300]}
    except (OSError, subprocess.TimeoutExpired):
        return {'state': 'UNAVAILABLE', 'detail': 'Unable to query CUPS.'}


def paused_response():
    return render_template('maintenance.html'), 503


@app.route('/admin/system', methods=['POST'])
@admin_required
def admin_system():
    token = session.get('maintenance_csrf', '')
    if not token or not hmac.compare_digest(token, request.form.get('csrf', '')):
        abort(403)
    value = request.form.get('enabled')
    if value not in ('0', '1'):
        abort(400)
    db = get_db()
    try:
        with db:
            db.execute("UPDATE kiosk_settings SET value=? WHERE key='enabled'", (value,))
    finally:
        db.close()
    logger.info('Operator changed kiosk enabled=%s', value)
    return redirect(url_for('admin'))


@app.route("/")
def home():
    if not kiosk_enabled():
        return paused_response()
    return render_template("index.html")


@app.route("/upload", methods=["POST"])
def upload():
    if not kiosk_enabled():
        return paused_response()
    ip_key = "upload:" + hashlib.sha256(client_ip().encode()).hexdigest()
    if not record_rate_event(ip_key, limit=10, window_seconds=3600):
        return "Too many uploads from this connection. Please try again later.", 429

    uploaded_file = request.files.get("file")
    if not uploaded_file or not uploaded_file.filename:
        return render_template("upload_result.html", success=False, message="Please select a PDF file."), 400

    original_name = secure_filename(uploaded_file.filename)
    if not original_name or not original_name.lower().endswith(".pdf"):
        return render_template("upload_result.html", success=False, message="Only PDF files are allowed."), 400

    pdf_bytes = uploaded_file.read(20 * 1024 * 1024 + 1)
    if len(pdf_bytes) > 20 * 1024 * 1024:
        return "File exceeds the 20 MB upload limit.", 413
    if not pdf_bytes.startswith(b"%PDF-"):
        return render_template("upload_result.html", success=False, message="Invalid PDF file."), 400

    try:
        with fitz.open(stream=pdf_bytes, filetype="pdf") as pdf:
            page_count = pdf.page_count
        if page_count < 1 or page_count > MAX_PDF_PAGES:
            raise ValueError("PDF page count outside allowed range")
    except Exception:
        return render_template("upload_result.html", success=False, message=f"Unable to read this PDF. Maximum allowed pages: {MAX_PDF_PAGES}."), 400

    print_type = request.form.get("print_type")
    sides = request.form.get("sides")
    if print_type != "bw":
        return "This kiosk currently supports black-and-white printing only.", 400
    if sides not in ("single", "double"):
        return "Invalid page layout.", 400
    try:
        copies = int(request.form.get("copies", 1))
        if not 1 <= copies <= 20:
            raise ValueError
    except (TypeError, ValueError):
        return "Invalid number of copies.", 400

    order_id = "PK" + current_order_stamp() + uuid.uuid4().hex[:4].upper()
    amount_paise = page_count * copies * PRICE_PER_PAGE_PAISE
    stored_filename = uuid.uuid4().hex + ".pdf"
    file_path = safe_pdf_path(stored_filename)

    try:
        with open(file_path, "xb") as file_obj:
            file_obj.write(pdf_bytes)
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if not kiosk_enabled(conn):
                conn.rollback()
                delete_pdf_file(stored_filename)
                return paused_response()
            conn.execute("""
                INSERT INTO orders (
                    order_id, filename, stored_filename, pages, print_type, sides,
                    copies, status, created_at, pin_hash, pin_attempts,
                    pin_expires_at, payment_status, amount_paise
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PAYMENT_PENDING', ?, NULL, 0, NULL, 'PENDING', ?)
            """, (order_id, original_name, stored_filename, page_count, print_type,
                  sides, copies, now_local().isoformat(), amount_paise))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        delete_pdf_file(stored_filename)
        logger.exception("Could not create uploaded order")
        return "Unable to save your order. Please try again.", 500

    try:
        payment_order = razorpay_client.order.create({
            "amount": amount_paise,
            "currency": "INR",
            "receipt": order_id,
            "notes": {"print_order_id": order_id},
        })
        conn = get_db()
        try:
            conn.execute("UPDATE orders SET razorpay_order_id = ? WHERE order_id = ?", (payment_order["id"], order_id))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("Razorpay order creation failed for %s", order_id)
        conn = get_db()
        try:
            conn.execute("UPDATE orders SET status = 'PAYMENT_FAILED', payment_status = 'FAILED' WHERE order_id = ?", (order_id,))
            conn.commit()
        finally:
            conn.close()
        delete_pdf_file(stored_filename)
        return render_template("upload_result.html", success=False, message="Payment setup failed. Please try uploading again."), 502

    return render_template(
        "payment.html", key_id=RAZORPAY_KEY_ID,
        razorpay_order_id=payment_order["id"], amount=amount_paise,
        amount_rupees=f"{amount_paise / 100:.2f}", order_id=order_id,
        filename=original_name, pages=page_count, copies=copies,
    )


def current_order_stamp():
    return now_local().strftime("%y%m%d%H%M%S")


@app.route("/payment/verify", methods=["POST"])
def verify_payment():
    order_id = request.form.get("order_id", "").strip()
    razorpay_order_id = request.form.get("razorpay_order_id", "").strip()
    payment_id = request.form.get("razorpay_payment_id", "").strip()
    signature = request.form.get("razorpay_signature", "").strip()
    if not all([order_id, razorpay_order_id, payment_id, signature]):
        return "Payment verification details are incomplete.", 400

    verify_key = "payment-verify:" + hashlib.sha256((order_id + payment_id).encode()).hexdigest()
    if not record_rate_event(verify_key, limit=5, window_seconds=600):
        return "Too many payment verification attempts. Please contact the operator.", 429

    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order or order["razorpay_order_id"] != razorpay_order_id:
            conn.rollback()
            return "Payment order does not match this print order.", 400
        if order["payment_status"] == "PAID":
            conn.rollback()
            return "This order has already been paid and verified.", 409
        if order["payment_status"] != "PENDING" or order["status"] != "PAYMENT_PENDING":
            conn.rollback()
            return "This order is not awaiting payment.", 409

        try:
            razorpay_client.utility.verify_payment_signature({
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": signature,
            })
            payment = razorpay_client.payment.fetch(payment_id)
        except Exception:
            conn.rollback()
            logger.warning("Payment signature/API verification failed for order %s", order_id)
            return "Payment could not be verified. No print PIN has been issued.", 400

        # Do not issue a PIN unless the fetched payment matches this order,
        # amount and currency, and Razorpay reports it as captured.
        if (str(payment.get("order_id")) != razorpay_order_id
                or int(payment.get("amount", -1)) != int(order["amount_paise"] or 0)
                or payment.get("currency") != "INR"
                or payment.get("status") != "captured"):
            conn.rollback()
            return "Payment is not captured or its details do not match. Please contact the operator.", 409

        pin = f"{secrets.randbelow(10000):04d}"
        pin_hash = generate_password_hash(pin)
        expiry = (now_local() + timedelta(minutes=PIN_LIFETIME_MINUTES)).isoformat()
        changed = conn.execute("""
            UPDATE orders
            SET payment_status = 'PAID', status = 'UPLOADED',
                pin_hash = ?, pin_attempts = 0, pin_locked_until = NULL,
                pin_expires_at = ?
            WHERE order_id = ? AND payment_status = 'PENDING' AND status = 'PAYMENT_PENDING'
        """, (pin_hash, expiry, order_id)).rowcount
        if changed != 1:
            conn.rollback()
            return "Payment was received but the order could not be updated. Contact the operator.", 409
        conn.commit()
        return render_template(
            "upload_result.html", success=True, order_id=order_id, pin=pin,
            filename=order["filename"], pages=order["pages"], copies=order["copies"],
            amount_rupees=f"{int(order['amount_paise']) / 100:.2f}",
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Kiosk and PIN-authorized printing
# ---------------------------------------------------------------------------
def get_kiosk_data():
    refresh_cups_statuses()
    cleanup_old_uploads()
    conn = get_db()
    try:
        orders = conn.execute("""
            SELECT order_id, filename, pages, copies, created_at
            FROM orders
            WHERE status = 'UPLOADED' AND payment_status = 'PAID'
            ORDER BY created_at DESC
        """).fetchall()
        rows = conn.execute("SELECT status, COUNT(*) AS count FROM orders GROUP BY status").fetchall()
    finally:
        conn.close()
    counts = {row["status"]: row["count"] for row in rows}
    return {
        "orders": [dict(row) for row in orders],
        "stats": {
            "waiting": counts.get("UPLOADED", 0),
            "printing": counts.get("PRINTING", 0),
            "completed": counts.get("COMPLETED", 0),
        },
    }


def configured_upload_url():
    if LAN_UPLOAD_URL:
        return LAN_UPLOAD_URL + "/"
    try:
        with open(os.path.join(BASE_DIR, "static", "kiosk-url.txt"), encoding="utf-8") as f:
            url = f.read(256).strip().rstrip("/")
        if re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com", url, re.I):
            return url + "/"
    except OSError:
        pass
    return None


@app.route("/api/upload-link")
def upload_link():
    return jsonify({"url": configured_upload_url()})


@app.route("/api/upload-qr.png")
def upload_qr():
    url = configured_upload_url()
    if not url:
        abort(404)
    data = io.BytesIO()
    qrcode.make(url).save(data, format="PNG")
    data.seek(0)
    return send_file(data, mimetype="image/png")


@app.route("/kiosk")
def kiosk():
    if not kiosk_enabled():
        return paused_response()
    data = get_kiosk_data()
    return render_template("kiosk.html", orders=data["orders"], stats=data["stats"])


@app.route("/api/kiosk")
def kiosk_api():
    if not kiosk_enabled():
        return jsonify({"orders": [], "stats": {"waiting": 0, "printing": 0, "completed": 0}, "maintenance": True})
    response = jsonify(get_kiosk_data())
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/select-order", methods=["POST"])
def select_order():
    if not kiosk_enabled():
        return paused_response()
    order_id = request.form.get("order_id", "").strip()
    conn = get_db()
    try:
        order = conn.execute("""
            SELECT order_id, filename, pages, copies
            FROM orders
            WHERE order_id = ? AND status = 'UPLOADED' AND payment_status = 'PAID'
        """, (order_id,)).fetchone()
    finally:
        conn.close()
    if not order:
        return render_template("kiosk.html", orders=[], stats={"waiting": 0, "printing": 0, "completed": 0}, message="This order is no longer available."), 404
    return render_template("kiosk_pin.html", order=order)


@app.route("/verify-pin", methods=["POST"])
def verify_pin():
    if not kiosk_enabled():
        return paused_response()
    order_id = request.form.get("order_id", "").strip()
    pin = request.form.get("pin", "").strip()
    if not order_id or len(pin) != 4 or not pin.isdigit():
        return render_template("kiosk.html", orders=[], stats={"waiting": 0, "printing": 0, "completed": 0}, message="Select an order and enter its four-digit PIN."), 400

    pin_key = "pin:" + hashlib.sha256((client_ip() + ":" + order_id).encode()).hexdigest()
    if not record_rate_event(pin_key, limit=15, window_seconds=600):
        return "Too many PIN attempts from this device. Please wait and try again.", 429

    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not kiosk_enabled(conn):
            conn.rollback()
            return paused_response()
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order or order["status"] != "UPLOADED" or order["payment_status"] != "PAID":
            conn.rollback()
            return render_template("kiosk.html", orders=[], stats={"waiting": 0, "printing": 0, "completed": 0}, message="This order is no longer available."), 404
        if not order["pin_hash"] or not order["pin_expires_at"]:
            conn.rollback()
            return render_template("kiosk_pin.html", order=order, message="This order cannot be verified. Contact the operator."), 400

        now = now_local()
        if order["pin_locked_until"]:
            locked_until = datetime.fromisoformat(order["pin_locked_until"])
            if now < locked_until:
                conn.rollback()
                return render_template("kiosk_pin.html", order=order, message="Too many attempts. Try again in five minutes."), 429
            conn.execute("UPDATE orders SET pin_attempts = 0, pin_locked_until = NULL WHERE order_id = ?", (order_id,))

        if now >= datetime.fromisoformat(order["pin_expires_at"]):
            conn.execute("UPDATE orders SET status = 'EXPIRED', pin_hash = NULL WHERE order_id = ?", (order_id,))
            conn.commit()
            delete_pdf_file(order["stored_filename"])
            return render_template("kiosk.html", orders=[], stats={"waiting": 0, "printing": 0, "completed": 0}, message="PIN expired. Please upload your PDF again."), 410

        if not check_password_hash(order["pin_hash"], pin):
            attempts = int(order["pin_attempts"] or 0) + 1
            lock_until = (now + timedelta(minutes=PIN_LOCK_MINUTES)).isoformat() if attempts >= MAX_PIN_ATTEMPTS else None
            conn.execute("UPDATE orders SET pin_attempts = ?, pin_locked_until = ? WHERE order_id = ?", (attempts, lock_until, order_id))
            conn.commit()
            msg = "Too many incorrect attempts. Try again in five minutes." if lock_until else "Incorrect PIN. Please try again."
            return render_template("kiosk_pin.html", order=order, message=msg), 429 if lock_until else 400

        file_path = safe_pdf_path(order["stored_filename"])
        if not file_path or not os.path.isfile(file_path):
            conn.rollback()
            return render_template("kiosk_pin.html", order=order, message="The uploaded PDF is unavailable. Contact the operator."), 410

        sides_option = "two-sided-long-edge" if order["sides"] == "double" else "one-sided"
        command = ["lp", "-d", PRINTER_NAME, "-n", str(order["copies"]), "-o", f"sides={sides_option}", file_path]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
        except subprocess.TimeoutExpired:
            conn.rollback()
            return render_template("kiosk_pin.html", order=order, message="Printer response timed out. Ask the operator before retrying."), 504

        if result.returncode != 0:
            err = (result.stderr or result.stdout or "Unknown CUPS error").strip()[:1000]
            conn.execute("UPDATE orders SET print_error = ? WHERE order_id = ?", (err, order_id))
            conn.commit()
            return render_template("kiosk_pin.html", order=order, message="Printer could not accept this job. Contact the operator."), 502

        match = re.search(r"request id is \S+-(\d+)", result.stdout or "")
        if not match:
            # CUPS may have accepted the job. Do not retry automatically.
            conn.execute("""
                UPDATE orders SET status = 'PRINTING', authorized_at = ?,
                    pin_hash = NULL, pin_attempts = 0, pin_locked_until = NULL,
                    print_error = ?
                WHERE order_id = ? AND status = 'UPLOADED'
            """, (now.isoformat(), "CUPS accepted the job but the job ID could not be parsed; verify in CUPS before retrying.", order_id))
            conn.commit()
            return render_template("kiosk_success.html", order_id=order_id, filename=order["filename"], pages=order["pages"], copies=order["copies"], status="PRINTING")

        job_id = match.group(1)
        updated = conn.execute("""
            UPDATE orders SET status = 'PRINTING', authorized_at = ?,
                pin_hash = NULL, pin_attempts = 0, pin_locked_until = NULL,
                cups_job_id = ?, print_error = NULL
            WHERE order_id = ? AND status = 'UPLOADED' AND payment_status = 'PAID'
        """, (now.isoformat(), job_id, order_id)).rowcount
        if updated != 1:
            conn.rollback()
            logger.error("CUPS accepted job %s but DB transition failed for %s", job_id, order_id)
            return "Print job was accepted; ask the operator to verify its status before retrying.", 500
        conn.commit()
        return render_template("kiosk_success.html", order_id=order_id, filename=order["filename"], pages=order["pages"], copies=order["copies"], status="PRINTING")
    except Exception:
        conn.rollback()
        logger.exception("PIN verification/print submission failed for order %s", order_id)
        return "An unexpected error occurred. Please ask the operator for help.", 500
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Status endpoints
# ---------------------------------------------------------------------------
@app.route("/health")
def health():
    response = jsonify({"status": "ok"})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/dashboard")
def dashboard():
    return redirect(url_for("admin"))


@app.route("/print-status")
def print_status():
    refresh_cups_statuses()
    cleanup_old_uploads()
    conn = get_db()
    try:
        rows = conn.execute("SELECT status, COUNT(*) FROM orders GROUP BY status").fetchall()
    finally:
        conn.close()
    response = jsonify({status: count for status, count in rows})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(413)
def file_too_large(error):
    return "File exceeds the 20 MB upload limit.", 413


# ---------------------------------------------------------------------------
# Admin area
# ---------------------------------------------------------------------------
@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        key = "admin-login:" + hashlib.sha256(client_ip().encode()).hexdigest()
        if not record_rate_event(key, limit=5, window_seconds=900):
            return render_template("admin_login.html", message="Too many login attempts. Wait 15 minutes."), 429
        password = request.form.get("password", "")
        if hmac.compare_digest(password, ADMIN_PASSWORD):
            session.clear()
            session.permanent = True
            session["is_admin"] = True
            session["admin_authenticated_at"] = now_local().isoformat()
            return redirect(url_for("admin"))
        return render_template("admin_login.html", message="Incorrect admin password."), 401

    if not session.get("is_admin"):
        return render_template("admin_login.html")

    refresh_cups_statuses()
    cleanup_old_uploads()
    conn = get_db()
    try:
        orders = conn.execute("SELECT * FROM orders ORDER BY created_at DESC").fetchall()
        stats = conn.execute("""
            SELECT COUNT(*) AS total,
              SUM(CASE WHEN status = 'UPLOADED' THEN 1 ELSE 0 END) AS uploaded,
              SUM(CASE WHEN status = 'PRINTING' THEN 1 ELSE 0 END) AS printing,
              SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed,
              SUM(CASE WHEN status IN ('FAILED', 'EXPIRED', 'PAYMENT_FAILED', 'PAYMENT_EXPIRED') THEN 1 ELSE 0 END) AS attention
            FROM orders
        """).fetchone()
    finally:
        conn.close()
    session.setdefault("maintenance_csrf", secrets.token_urlsafe(32))
    return render_template("admin.html", orders=orders, stats=stats, printer_name=PRINTER_NAME, enabled=kiosk_enabled(), printer=printer_status(), csrf=session["maintenance_csrf"])


@app.route("/api/admin")
@admin_required
def admin_api():
    refresh_cups_statuses()
    cleanup_old_uploads()
    conn = get_db()
    try:
        orders = conn.execute("""
            SELECT order_id, filename, pages, copies, status, created_at,
                   cups_job_id, print_error, payment_status, amount_paise
            FROM orders ORDER BY created_at DESC
        """).fetchall()
        stats = conn.execute("""
            SELECT COUNT(*) AS total,
              SUM(CASE WHEN status = 'UPLOADED' THEN 1 ELSE 0 END) AS uploaded,
              SUM(CASE WHEN status = 'PRINTING' THEN 1 ELSE 0 END) AS printing,
              SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed,
              SUM(CASE WHEN status IN ('FAILED', 'EXPIRED', 'PAYMENT_FAILED', 'PAYMENT_EXPIRED') THEN 1 ELSE 0 END) AS attention
            FROM orders
        """).fetchone()
    finally:
        conn.close()
    response = jsonify({"orders": [dict(row) for row in orders], "stats": dict(stats), "enabled": kiosk_enabled(), "printer": printer_status()})
    response.headers["Cache-Control"] = "no-store"
    return response


# One visible row per order; retain the underlying audit trail.
ORDER_SUMMARY_SQL = """
    WITH summary AS (
        SELECT order_id, MIN(event_at) AS created_at,
               MAX(id) AS latest_id,
               MAX(CASE WHEN event = 'ORDER_REMOVED' THEN event_at END) AS removed_at
        FROM order_history GROUP BY order_id
    )
    SELECT s.created_at, h.event_at AS updated_at, h.order_id, h.filename,
           h.status, h.payment_status, h.cups_job_id, h.print_error, s.removed_at
    FROM summary s JOIN order_history h ON h.id = s.latest_id
    ORDER BY h.id DESC
"""


@app.route("/admin/logs")
@admin_required
def admin_logs():
    conn = get_db()
    try:
        page = max(1, min(request.args.get("page", 1, type=int), 1000000))
        rows = conn.execute(ORDER_SUMMARY_SQL + " LIMIT 101 OFFSET ?", ((page - 1) * 100,)).fetchall()
    finally:
        conn.close()
    return render_template("admin_logs.html", events=rows[:100], page=page, has_next=len(rows)>100)


@app.route("/admin/logs/download")
@admin_required
def download_order_logs():
    conn = get_db()
    try:
        rows = conn.execute(ORDER_SUMMARY_SQL).fetchall()
    finally:
        conn.close()
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["First recorded (UTC)", "Last updated (UTC)", "Order number", "PDF name", "Order status", "Payment status", "CUPS job", "Print error", "Removed at (UTC)"])
    def safe_cell(value):
        value = "" if value is None else str(value)
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value
    writer.writerows([safe_cell(value) for value in row] for row in rows)
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=order-history.csv"})


@app.route("/admin/delete/<order_id>", methods=["POST"])
@admin_required
def delete_order(order_id):
    conn = get_db()
    try:
        order = conn.execute("SELECT stored_filename, status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if order:
            if order["status"] == "PRINTING":
                return "Cannot delete an order while its print job is active or unresolved.", 409
            conn.execute("DELETE FROM orders WHERE order_id = ?", (order_id,))
            conn.commit()
            delete_pdf_file(order["stored_filename"])
    finally:
        conn.close()
    return redirect(url_for("admin"))


@app.route("/admin/clear", methods=["POST"])
@admin_required
def clear_orders():
    conn = get_db()
    try:
        active = conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'PRINTING'").fetchone()[0]
        if active:
            return "Cannot clear orders while print jobs are active or unresolved.", 409
        files = conn.execute("SELECT stored_filename FROM orders WHERE stored_filename IS NOT NULL").fetchall()
        conn.execute("DELETE FROM orders")
        conn.commit()
        for row in files:
            delete_pdf_file(row["stored_filename"])
    finally:
        conn.close()
    return redirect(url_for("admin"))


@app.route("/admin/logout", methods=["GET", "POST"])
def admin_logout():
    """Always clear the browser session, even if it is already expired."""
    session.clear()
    response = redirect(url_for("admin"))
    response.headers["Cache-Control"] = "no-store"
    return response


if __name__ == "__main__":
    init_db()
    cleanup_old_uploads()
    # Never enable Flask's interactive debugger on a network-facing kiosk.
    app.run(host="0.0.0.0", port=5000, debug=False)
