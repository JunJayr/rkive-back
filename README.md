# RKIVE API

Django REST API for RKIVE, a research defense management and repository system for academic institutions. It powers the Next.js client with role-based workflows for applicants, students, advisers, panelists, Department Heads, Deans, and administrators.

## Key capabilities

- Student and panel applicant registration with adviser and Department Head review
- Panel nomination, assignment, and invitation responses
- Concept, proposal, and final defense workflows with review decisions, revisions, and scheduling
- E-signature capture, consent, and signed document generation
- Research repository submissions, review, search, bookmarks, and downloads
- Notifications and audit logging

## Tech stack

- Django 5.1, Django REST Framework, SimpleJWT, and Djoser (email sign-in)
- SQLite
- python-docx, docxtpl, PyMuPDF, and Pillow for documents and signatures
- PyMuPDF for built-in signed forms; optional LibreOffice or Microsoft Word for custom layouts

## Requirements

- Python 3.12
- For custom Word layouts, install LibreOffice on `PATH` or Microsoft Word on Windows.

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

Install dependencies:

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

## Run

```bash
python manage.py runserver
```

- API: `http://localhost:8000/api/`
- Admin: `http://localhost:8000/admin/`
- The frontend expects `NEXT_PUBLIC_HOST=http://localhost:8000` in its `.env.local`.

## Configuration

The sample `.env` enables debug mode and prints activation and password-reset emails to the terminal.

For production, set `DJANGO_DEBUG=False`, a unique `DJANGO_SECRET_KEY`, `ALLOWED_HOSTS`, the frontend origin variables, and SMTP credentials (`EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`). Optional settings and their defaults are defined in `rkive/settings.py`.

## Signed documents

Built-in Word templates live in `rkive/templates/word_templates/`. Active templates uploaded through the admin override them. PDF export uses `soffice` when available, then Microsoft Word on Windows, then a local PyMuPDF renderer for the built-in forms. Set `PORTABLE_PDF=1` to select that renderer directly (the default on PythonAnywhere). It uses `letterhead.png` derived from the shared EMF header and reflows the signed table onto one A4 page. Review the output before institutional use. Custom layouts may require an office installation.

## Checks

```bash
python manage.py test users --noinput
```

Run a single module by appending its dotted path, for example:

```bash
python manage.py test users.test_workflow --noinput
```

## Documentation

- [Frontend repository](https://github.com/JunJayr/rkive-front)
- [Defense scheduling](DEFENSE_SCHEDULING.md)
- [Security notes](SECURITY_NOTES.md)
