"""Publish only tracked runtime files. No checkout history or server data."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import time

import requests


API = 'https://www.pythonanywhere.com/api/v0/user/jayr'
FILES = API + '/files/path/home/jayr/rkive_api/'
DOMAIN = 'jayr.pythonanywhere.com'
ORIGINAL = '626ebe521a3525b0f7170011f3521a4c3263cce85a5a4ab11c00f04ae240c1ca'


def bundle():
    names = subprocess.check_output(
        ['git', 'ls-files', '-z', 'manage.py', 'requirements-hosted.txt', 'rkive', 'users']
    ).decode().split('\0')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        for name in filter(None, names):
            path = Path(name)
            if path.is_symlink() or not path.is_file():
                raise ValueError(f'Invalid source file: {name}')
            if path.suffix in ('.py', '.docx', '.png', '.html') or name == 'requirements-hosted.txt':
                tar.add(path, arcname=name, recursive=False)
    return buf.getvalue()


def main():
    token = os.environ.get('PA_TOKEN')
    if not token:
        raise SystemExit('Set PYTHONANYWHERE_API_TOKEN in GitHub Actions secrets.')
    revision = os.environ['GITHUB_SHA']
    auth = {'Authorization': f'Token {token}'}

    def upload(name, content):
        r = requests.post(FILES + name, headers=auth, files={'content': ('file', content)},
                          timeout=60, allow_redirects=False)
        if r.status_code not in (200, 201):
            raise SystemExit(f'::error::Upload of {name} failed: HTTP {r.status_code}')

    # Leave the Web tab configuration and any custom WSGI entry point alone.
    entry = 'rkive/wsgi.py'
    old = requests.get(FILES + entry, headers=auth, timeout=30)
    if old.status_code != 200:
        raise SystemExit(f'::error::Reading WSGI file failed: HTTP {old.status_code}')
    original = hashlib.sha256(old.content.decode().strip().replace('\r\n', '\n').encode()).hexdigest()
    loader = Path('deploy/pythonanywhere_wsgi.py').read_bytes()
    if old.content != loader and original != ORIGINAL:
        raise SystemExit('::error::Unexpected server WSGI file. Review it before updating the loader.')
    data = bundle()
    upload('.deploy/pending.tar.gz', data)
    if original == ORIGINAL:
        upload('.deploy/original_wsgi.py', old.content)
        upload(entry, loader)
    upload('.deploy/pending.json', json.dumps({
        'revision': revision, 'digest': hashlib.sha256(data).hexdigest(),
    }))
    reload = requests.post(f'{API}/webapps/{DOMAIN}/reload/', headers=auth, timeout=90)
    if reload.status_code != 200:
        raise SystemExit(f'::error::Web app reload failed: HTTP {reload.status_code}')
    # Use a separate unauthenticated request so the token never goes to the app.
    for _ in range(8):
        try:
            response = requests.get(f'https://{DOMAIN}/api/registration/public/departments/',
                                    timeout=20, allow_redirects=False)
            if response.status_code == 200 and response.headers.get('X-Rkive-Revision') == revision:
                print(f'Live: {revision}')
                return
        except requests.RequestException:
            pass
        time.sleep(5)
    raise SystemExit('::error::New revision not confirmed. Check the PythonAnywhere error log.')


if __name__ == '__main__':
    main()
