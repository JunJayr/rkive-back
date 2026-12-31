"""First-time setup in a PythonAnywhere Bash console, after unzipping."""
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
os.chdir(root)
os.umask(0o077)


def hostname(label, suffix):
    host = input(label).strip().lower().removeprefix('https://').rstrip('/')
    if not re.fullmatch(r'[a-z0-9-]+\.' + suffix, host):
        sys.exit('Invalid hostname. Rerun setup with the hostname only.')
    return host


if not Path('.env').exists():
    if Path('db.sqlite3').exists():
        sys.exit('Existing database found. Restore its configuration before proceeding.')
    api = hostname('PythonAnywhere hostname: ', r'(eu\.)?pythonanywhere\.com')
    front = hostname('Vercel production hostname: ', r'vercel\.app')
    with open('.env', 'x', encoding='utf-8') as config:
        config.write(f"""DJANGO_DEBUG=False
PYTHONANYWHERE=1
DJANGO_SECRET_KEY={secrets.token_urlsafe(64)}
ALLOWED_HOSTS={api}
RKIVE_FRONTEND_DOMAIN={front}
EMAIL_BACKEND=django.core.mail.backends.dummy.EmailBackend
""")
else:
    print('Keeping existing .env. Edit it manually if either hostname changed.')

python = root / '.venv/bin/python'
if not python.exists():
    subprocess.run([sys.executable, '-m', 'venv', '.venv'], check=True)


def run(*args):
    subprocess.run([str(python), *args], check=True)


run('-m', 'pip', 'install', '--no-cache-dir', '-r', 'requirements-hosted.txt')
run('manage.py', 'check', '--deploy')
run('manage.py', 'migrate', '--noinput')
run('manage.py', 'collectstatic', '--noinput')
if input('Create an administrator now? [Y/n] ').strip().lower() in ('', 'y', 'yes'):
    run('manage.py', 'createsuperuser')
print('Email delivery is disabled until you configure an email provider.')
print('Built-in signed forms use the portable PDF renderer on PythonAnywhere.')
print(f"""Web tab:
Virtualenv: {root}/.venv
Static files: /static/ -> {root}/static
Do not map /media/. Replace the WSGI file contents with:

import os
import sys
sys.path.insert(0, {str(root)!r})
os.environ['DJANGO_SETTINGS_MODULE'] = 'rkive.settings'
from rkive.wsgi import application
""")
