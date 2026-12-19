# RKIVE API

Django REST API for RKIVE, a research defense management system. It handles applicant registration, panel nominations, concept/proposal/final defense workflows, e-signature consent and snapshots, defense scheduling, audit records, and signed document generation.

## Tech Stack

- Django 5.1 and Django REST Framework
- SimpleJWT and Djoser authentication (email login)
- SQLite by default
- python-docx, docxtpl, PyMuPDF, and Pillow for documents and signatures
- PDF export through LibreOffice (`soffice`) or Microsoft Word via COM

## Prerequisites

- Python 3.12
- LibreOffice on `PATH` or Microsoft Word on Windows (only for signed PDF export)
- Windows for full dependency support: `pywin32` is Windows-only. On Linux/macOS, omit it from `requirements.txt` and install LibreOffice for PDF export.

## Setup

```bash
python -m venv venv
```

Activate the virtual environment:

```powershell
# Windows PowerShell
.\venv\Scripts\Activate.ps1
```

```bash
# macOS / Linux
source venv/bin/activate
```

Install dependencies and create the local environment file:

```bash
pip install -r requirements.txt
```

Create `.env` in this directory (it is gitignored):

```env
DJANGO_DEBUG=True
DJANGO_SECRET_KEY=replace-with-a-local-secret
ALLOWED_HOSTS=127.0.0.1,localhost
CORS_ALLOWED_ORIGINS=http://localhost:3000
CSRF_TRUSTED_ORIGINS=http://localhost:3000
RKIVE_FRONTEND_DOMAIN=localhost:3000
DB_NAME=db.sqlite3
EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend
DEFAULT_FROM_EMAIL=no-reply@localhost
```

Run migrations and create the first administrator. `UserAccount` uses email as its login field.

```bash
python manage.py migrate
python manage.py createsuperuser
```

## Running Locally

```bash
python manage.py runserver
```

- API base URL: `http://localhost:8000/api/`
- Admin site: `http://localhost:8000/admin/`

The frontend expects `NEXT_PUBLIC_HOST=http://localhost:8000` in `rkive_front/.env.local`.

## Environment Variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | Production | Django signing key. Debug mode falls back to an insecure key. |
| `DJANGO_DEBUG` | No | Enables debug mode. Defaults to `False`. |
| `ALLOWED_HOSTS` | Production | Comma-separated hostnames. Defaults to `127.0.0.1,localhost` in debug mode. |
| `CORS_ALLOWED_ORIGINS` | No | Allowed frontend origins. Defaults to localhost in debug mode and `https://<RKIVE_FRONTEND_DOMAIN>` otherwise. |
| `CSRF_TRUSTED_ORIGINS` | No | Trusted origins for unsafe requests. Defaults to the CORS list. |
| `RKIVE_FRONTEND_DOMAIN` | No | Frontend host used in email links. Defaults to `localhost:3000`. |
| `DB_NAME` | No | SQLite database path. Defaults to `db.sqlite3`. |
| `EMAIL_BACKEND` | No | Django email backend. Defaults to SMTP. |
| `DEFAULT_FROM_EMAIL` | No | Sender address. |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS` | No | SMTP connection settings. |
| `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` | Production | SMTP credentials required when using the SMTP backend outside debug mode. |
| `DEAN_DEPARTMENTS` | No | JSON map restricting Deans to listed departments, e.g. `{"dean@example.edu": ["BSIT"]}`. |
| `CORS_ALLOW_CREDENTIALS` | No | Allows credentialed cross-origin requests. Defaults to `True`. |

With `DJANGO_DEBUG=True`, use the console email backend so activation and password-reset links print to the terminal.

## Tests

```bash
python manage.py test users --noinput
```

Run specific modules:

```bash
python manage.py test users.test_workflow users.test_rbac_multi_role --noinput
```

The suite covers workflow services and API views, RBAC, review queues, panel rosters, defense scheduling, reassignments, profile signatures, and integration flows.

## Management Commands

Reconcile legacy admin-created Panel accounts with Panel registrations:

```bash
python manage.py reconcile_panel_registrations          # dry run
python manage.py reconcile_panel_registrations --apply  # provision
```

Other commands are available under `python manage.py help`.

## Project Structure

```text
rkive_api/
├── manage.py
├── requirements.txt
├── rkive/
│   ├── settings.py
│   ├── urls.py
│   └── templates/word_templates/   # built-in Word templates
├── users/
│   ├── models.py                   # accounts, workflows, schedules, signatures
│   ├── workflow_services.py        # workflow rules and signed document generation
│   ├── workflow_views.py           # primary workflow API endpoints
│   ├── views.py                    # supporting API endpoints
│   ├── academic_admin_views.py     # academic admin and endorsement endpoints
│   ├── pending_registration_views.py
│   ├── authentication.py           # cookie JWT authentication
│   ├── rbac.py, permissions.py
│   ├── management/commands/
│   └── test_*.py
├── media/                          # runtime uploads; only official templates are tracked
└── static/
```

Active templates uploaded through the admin override the built-in files in `rkive/templates/word_templates/`.

## Additional Documentation

- [Defense scheduling](DEFENSE_SCHEDULING.md)
- [Security notes](SECURITY_NOTES.md)
