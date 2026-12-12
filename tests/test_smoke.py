import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class SmokeTests(unittest.TestCase):
    def test_isolated_application(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            for name in ('app.py', 'wsgi.py', 'templates', 'static'):
                src = root / name
                if src.is_dir():
                    shutil.copytree(src, target / name)
                else:
                    shutil.copy2(src, target / name)
            env = dict(os.environ, FLASK_SECRET_KEY='x'*64,
                       ADMIN_PASSWORD='test-password', RAZORPAY_KEY_ID='rzp_test_fake',
                       RAZORPAY_KEY_SECRET='fake-secret')
            script = '''
import csv, io
from unittest.mock import patch
from app import app, init_db, get_db
init_db()
app.testing = True
with patch('app.refresh_cups_statuses'), patch('app.printer_status', return_value={'state':'IDLE','detail':'mocked'}):
    c = app.test_client()
    assert c.get('/health').json == {'status': 'ok'}
    assert c.get('/').status_code == 200
    assert c.get('/kiosk').status_code == 200
    assert c.get('/api/kiosk').json['orders'] == []
    assert c.post('/select-order', data={'order_id':'missing'}).status_code == 404
    assert c.post('/verify-pin', data={'pin':'bad'}).status_code == 400
    assert c.get('/api/admin').status_code == 401
    assert c.get('/admin/logs').status_code == 302
    assert c.get('/admin/logs/download').status_code == 302
    assert c.post('/upload', data={}).status_code == 400
    assert c.post('/admin', data={'password':'wrong'}).status_code == 401
    assert c.post('/admin', data={'password':'test-password'}).status_code == 302
    assert c.get('/api/admin').status_code == 200
    assert c.post('/admin/system', data={'enabled':'0'}).status_code == 403
    assert c.get('/admin').status_code == 200
    with c.session_transaction() as sess:
        csrf = sess['maintenance_csrf']
    assert c.post('/admin/system', data={'enabled':'0','csrf':csrf}).status_code == 302
    init_db()
    assert c.get('/').status_code == 503
    assert c.post('/upload').status_code == 503
    assert c.post('/verify-pin').status_code == 503
    assert c.get('/api/admin').json['enabled'] is False
    assert c.get('/admin').status_code == 200
    assert c.post('/admin/system', data={'enabled':'1','csrf':csrf}).status_code == 302
    assert c.get('/').status_code == 200
    with get_db() as db:
        db.execute("INSERT INTO orders (order_id,filename,status,payment_status) VALUES ('TEST-1','dummy.pdf','PAYMENT_PENDING','PENDING')")
        db.execute("UPDATE orders SET status='UPLOADED', payment_status='PAID' WHERE order_id='TEST-1'")
        db.execute("UPDATE orders SET status='PRINTING', cups_job_id='1' WHERE order_id='TEST-1'")
        db.execute("UPDATE orders SET status='COMPLETED' WHERE order_id='TEST-1'")
    assert c.post('/admin/clear').status_code == 302
    init_db()
    with get_db() as db:
        assert db.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM order_history').fetchone()[0] == 5
    assert b'dummy.pdf' in c.get('/admin/logs').data
    rows = list(csv.DictReader(io.StringIO(c.get('/admin/logs/download').data.decode())))
    assert len(rows) == 1
    assert rows[0]['Order number'] == 'TEST-1'
    assert rows[0]['Order status'] == 'COMPLETED'
    assert rows[0]['Payment status'] == 'PAID'
    assert rows[0]['Removed at (UTC)']
    assert c.get('/admin/logs').data.count(b'dummy.pdf') == 1
    with patch('app.LAN_UPLOAD_URL', 'http://192.168.29.33:8080'):
        assert c.get('/api/upload-link').json['url'] == 'http://192.168.29.33:8080/'
        assert c.get('/api/upload-qr.png').data.startswith(bytes.fromhex('89504e47'))
'''
            subprocess.run([sys.executable, '-c', script], cwd=target, env=env, check=True)


if __name__ == '__main__':
    unittest.main()
