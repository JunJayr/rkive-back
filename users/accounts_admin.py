"""Shared validation and creation helpers for account management.

The account page supports one-at-a-time creation and CSV imports. Every row is
validated before commit, duplicate emails are detected in the file and in the
database, and successful rows are never recreated when failed rows are retried.
"""
import csv
from io import StringIO

from django.db import IntegrityError, transaction

from .models import Department, PendingRegistration, UserAccount
from .services import (
    ACCOUNT_TYPE_LABELS, ACCOUNT_TYPES, ensure_faculty_profile, is_admin,
    log_audit, normalize_account_type,
)
from .workflow_services import is_department_head

CSV_HEADERS = [
    'first_name', 'last_name', 'email', 'password', 'account_type',
    'department', 'program_scope', 'is_active', 'activation_required',
]

SUPPORTED_PROGRAMS = {
    'bsit', 'bscs', 'bsds', 'bstcm',
    'information technology', 'computer science', 'data science',
    'technology communication management', 'techcom',
}


def _clean(value):
    return str(value or '').strip()


def _as_bool(value, default=True):
    if value is None or value == '':
        return default
    return str(value).strip().lower() in {'1', 'true', 'yes', 'y', 'on'}


def _programs(value):
    return [part.strip() for part in str(value or '').replace('|', ';').split(';') if part.strip()]


def _known_programs():
    values = set(SUPPORTED_PROGRAMS)
    values.update(name.strip().casefold() for name in Department.objects.values_list('name', flat=True))
    values.update(code.strip().casefold() for code in Department.objects.exclude(code='').values_list('code', flat=True))
    return values


def csv_template():
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=CSV_HEADERS)
    writer.writeheader()
    writer.writerow({
        'first_name': 'Juan',
        'last_name': 'Dela Cruz',
        'email': 'student@example.edu',
        'password': '',
        'account_type': 'student',
        'department': 'BSIT',
        'program_scope': '',
        'is_active': 'true',
        'activation_required': 'true',
    })
    return output.getvalue()


def parse_csv(content):
    if isinstance(content, bytes):
        content = content.decode('utf-8-sig', errors='replace')
    reader = csv.DictReader(StringIO(str(content or '')))
    if not reader.fieldnames:
        return [], ['CSV file is empty.']
    missing = [header for header in ('first_name', 'last_name', 'email', 'account_type') if header not in reader.fieldnames]
    if missing:
        return [], ['CSV is missing required column(s): ' + ', '.join(missing)]
    rows = []
    for index, row in enumerate(reader, start=2):
        clean = {key: _clean(value) for key, value in row.items() if key}
        clean['_row'] = index
        rows.append(clean)
    return rows, []


def validate_rows(rows, actor):
    """Validate import rows without writing anything to the database."""
    known = _known_programs()
    seen = {}
    db_emails = {
        email.casefold() for email in UserAccount.objects.values_list('email', flat=True)
    }
    db_emails.update(email.casefold() for email in
                     PendingRegistration.open_applications().values_list('email', flat=True))
    actor_is_root = is_admin(actor)
    actor_is_head = is_department_head(actor)
    own_department = _clean(getattr(actor, 'department', ''))
    results = []

    for row in rows:
        errors = []
        email = _clean(row.get('email')).lower()
        role = normalize_account_type(row.get('account_type'))
        programs = _programs(row.get('program_scope'))
        department = _clean(row.get('department'))

        if not _clean(row.get('first_name')):
            errors.append('first_name is required.')
        if not _clean(row.get('last_name')):
            errors.append('last_name is required.')
        if not email or '@' not in email:
            errors.append('A valid email is required.')
        if not role:
            errors.append(f'account_type must be one of: {", ".join(ACCOUNT_TYPES)}.')
        if _clean(row.get('account_type')).casefold() == 'superadmin':
            errors.append('The Superadmin role was removed and cannot be created through account creation or CSV import.')
        if role and not actor_is_root:
            if role in {'admin', 'department_head'}:
                errors.append('Only an Admin may assign elevated account roles.')
            if actor_is_head and role not in {'student', 'panel'}:
                errors.append('Department Heads may only import Students and Panel / Advisers.')
        if role == 'department_head' and not programs and not department:
            errors.append('Department Head rows require a department or program scope.')
        if any(program.casefold() not in known for program in programs):
            errors.append('program_scope contains an unrecognized program.')
        if department and department.casefold() not in known:
            errors.append('department is not a recognized CITC program or department.')
        if actor_is_head:
            if department and department.casefold() != own_department.casefold():
                errors.append('You may only import accounts in your own department.')
            if not department:
                row['department'] = own_department
        password = _clean(row.get('password'))
        activation_required = _as_bool(row.get('activation_required'), default=not password)
        if not password and not activation_required:
            errors.append('Provide a password or enable activation_required.')
        if email:
            key = email.casefold()
            if key in seen:
                errors.append(f'Duplicate email in row {seen[key]}.')
            elif key in db_emails:
                errors.append('An account or application already uses this email.')
            else:
                seen[key] = row.get('_row')

        result = dict(row)
        result.update({
            'email': email,
            'account_type': role,
            'department': _clean(row.get('department')),
            'program_scope': programs,
            'is_active': _as_bool(row.get('is_active')),
            'activation_required': activation_required,
            'password': password,
            'role_label': ACCOUNT_TYPE_LABELS.get(role, ''),
            'status': 'invalid' if errors else 'valid',
            'errors': errors,
        })
        results.append(result)
    return results


def _set_role(user, role):
    user.account_type = role
    user.is_staff = role == 'admin'
    user.is_superuser = False
    is_head = role == 'department_head'
    user.is_department_head = is_head
    user.is_headdept = is_head
    # is_faculty remains as a legacy alias for the Panel / Adviser role.
    user.is_faculty = role == 'panel'
    user.is_student = role == 'student'
    user.is_dean = False


def _send_activation(user):
    try:
        from djoser.email import ActivationEmail
        ActivationEmail(context={'user': user}).send(to=[user.email])
        return True
    except Exception:
        return False


@transaction.atomic
def create_account(row, actor, request=None):
    """Create one validated account. Caller revalidates to prevent tampering."""
    user = UserAccount(
        first_name=_clean(row.get('first_name')),
        last_name=_clean(row.get('last_name')),
        email=_clean(row.get('email')).lower(),
        department=_clean(row.get('department')),
        program_scope=list(row.get('program_scope') or []),
        is_active=bool(row.get('is_active', True)),
    )
    _set_role(user, row['account_type'])
    activation_required = bool(row.get('activation_required'))
    password = _clean(row.get('password'))
    if password:
        user.set_password(password)
    elif activation_required:
        user.set_unusable_password()
    else:
        user.set_password(UserAccount.objects.make_random_password())
    if activation_required:
        user.is_active = False
    try:
        user.save()
    except IntegrityError:
        return None, 'An account with this email already exists.'

    faculty = ensure_faculty_profile(user)
    activation_sent = _send_activation(user) if activation_required else False
    log_audit(
        actor, 'user.create', target=user,
        summary=f'Created {row["account_type"]} account {user.email}.',
        metadata={
            'account_type': row['account_type'],
            'department': user.department,
            'program_scope': user.program_scope,
            'activation_required': activation_required,
            'activation_sent': activation_sent,
            'faculty_roster_id': faculty.facultyID if faculty else None,
        },
        request=request,
    )
    return user, None


def serialize_account(user):
    role = user.account_type or 'student'
    return {
        'userID': user.userID,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'email': user.email,
        'is_active': user.is_active,
        'account_type': role,
        'role': role,
        'role_label': ACCOUNT_TYPE_LABELS.get(role, role),
        'department': user.department,
        'program_scope': user.program_scope or [],
        'role_needs_review': bool(user.role_needs_review),
        'is_faculty': user.is_faculty,
        'is_student': user.is_student,
        'is_staff': user.is_staff,
        'is_superuser': user.is_superuser,
        'is_department_head': user.is_department_head,
    }
