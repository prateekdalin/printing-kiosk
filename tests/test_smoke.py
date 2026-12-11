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
from unittest.mock import patch
from app import app, init_db, get_db
init_db()
app.testing = True
with patch('app.refresh_cups_statuses'):
    c = app.test_client()
    assert c.get('/health').json == {'status': 'ok'}
    assert c.get('/').status_code == 200
    assert c.get('/kiosk').status_code == 200
    assert c.get('/api/kiosk').json['orders'] == []
    assert c.post('/select-order', data={'order_id':'missing'}).status_code == 404
    assert c.post('/verify-pin', data={'pin':'bad'}).status_code == 400
    assert c.get('/api/admin').status_code == 401
    assert c.post('/upload', data={}).status_code == 400
    assert c.post('/admin', data={'password':'wrong'}).status_code == 401
    assert c.post('/admin', data={'password':'test-password'}).status_code == 302
    assert c.get('/api/admin').status_code == 200
'''
            subprocess.run([sys.executable, '-c', script], cwd=target, env=env, check=True)


if __name__ == '__main__':
    unittest.main()
