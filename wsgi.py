"""WSGI entry point for Gunicorn.

Initializes/migrates the SQLite schema before the web server accepts requests.
"""
from app import app, init_db, cleanup_old_uploads

init_db()
cleanup_old_uploads()
