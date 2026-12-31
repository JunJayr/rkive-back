"""Stable PythonAnywhere entry point. Loaded once per worker, never per request."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import traceback

import rkive


ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / '.deploy'
CURRENT = STORE / 'current'
os.environ['DJANGO_SETTINGS_MODULE'] = 'rkive.settings'
os.environ['RKIVE_DATA_DIR'] = str(ROOT)


def prepare(directory):
    python = ROOT / '.venv/bin/python'

    def manage(*args):
        subprocess.run([python, 'manage.py', *args], cwd=directory, check=True, timeout=60)

    manage('check')
    db = ROOT / 'db.sqlite3'
    if not db.is_file() or not (ROOT / '.env').is_file():
        raise RuntimeError('Existing production database or configuration missing')
    with sqlite3.connect(db) as source, sqlite3.connect(STORE / 'backup.tmp') as backup:
        source.backup(backup)
    (STORE / 'backup.tmp').replace(STORE / 'before-deploy.sqlite3')
    manage('collectstatic', '--noinput', '--verbosity', '0')
    manage('migrate', '--noinput')


def activate():
    pending = STORE / 'pending.json'
    if not pending.exists():
        return
    upload = STORE / 'pending.tar.gz'
    info = json.loads(pending.read_text())
    revision = info['revision']
    if not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError('Invalid revision')
    if hashlib.sha256(upload.read_bytes()).hexdigest() != info['digest']:
        raise ValueError('Incomplete release')
    if CURRENT.exists() and CURRENT.resolve().name == revision:
        pending.unlink()
        return
    release = STORE / revision
    with tempfile.TemporaryDirectory(dir=STORE) as tmp:
        stage = Path(tmp) / 'source'
        with tarfile.open(upload) as archive:
            if any(not item.isfile() for item in archive):
                raise ValueError('Only regular source files are allowed')
            archive.extractall(stage, filter='data')
        prepare(stage)
        if release.exists():
            shutil.rmtree(release)
        stage.rename(release)
        link = Path(tmp) / 'current'
        link.symlink_to(release, target_is_directory=True)
        link.replace(CURRENT)
    pending.unlink()
    upload.unlink(missing_ok=True)
    for folder in STORE.iterdir():
        if folder != release and re.fullmatch('[0-9a-f]{40}', folder.name):
            shutil.rmtree(folder)


with (STORE / 'lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        activate()
    except Exception:
        traceback.print_exc()
    active = CURRENT.resolve() if CURRENT.exists() else ROOT

sys.path.insert(0, str(active))
rkive.__path__ = [str(active / 'rkive')]
from django.core.wsgi import get_wsgi_application

django_app = get_wsgi_application()


def application(environ, start_response):
    def start(status, headers, exc_info=None):
        return start_response(status, headers + [('X-Rkive-Revision', active.name)], exc_info)

    return django_app(environ, start)
