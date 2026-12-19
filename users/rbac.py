"""Centralized multi-role RBAC for RKIVE.

Student and Admin remain separate account types. Faculty accounts (Panel/Adviser,
Department Head, Dean) may hold any combination of the three faculty roles via
RoleAssignment records. Legacy boolean flags and account_type remain synchronized
for backwards compatibility and existing records are preserved.
"""
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import escape

from .models import AuditLog, RoleAssignment, UserAccount

ACCOUNT_TYPES = ('student', 'panel', 'department_head', 'dean', 'admin')
FACULTY_ROLES = ('panel', 'department_head', 'dean')
ACCOUNT_TYPE_LABELS = {
    'student': 'Student',
    'panel': 'Panel / Adviser',
    'department_head': 'Department Head',
    'dean': 'Dean',
    'admin': 'Admin',
}
LEGACY_ACCOUNT_ALIASES = {
    'faculty': 'panel',
    'panelist': 'panel',
    'adviser': 'panel',
    'user': 'student',
    'headdept': 'department_head',
    'head_department': 'department_head',
    'superadmin': 'admin',
    'super_admin': 'admin',
    'root': 'admin',
}

ROLE_PERMISSIONS = {
    'student': {
        'student.workspace',
    },
    'panel': {
        'faculty.workspace',
        'panel.dashboard',
        'panel.students',
        'panel.assignments',
        'panel.schedules',
        'panel.reviews',
        'panel.evaluations',
    },
    'department_head': {
        'faculty.workspace',
        'department_head.dashboard',
        'department_head.registrations',
        'department_head.nominations',
        'department_head.applications',
        'department_head.panels',
        'department_head.schedules',
    },
    'dean': {
        'faculty.workspace',
        'dean.dashboard',
        'dean.applications',
        'dean.final_approve',
        'dean.schedules',
    },
    'admin': {
        'admin.workspace',
        'admin.accounts',
        'admin.faculty',
        'admin.departments',
        'admin.audit',
        'admin.settings',
        'admin.documents',
        'admin.manuscripts',
        'admin.forms',
    },
}


def normalize_account_type(value):
    value = (value or '').strip().lower().replace('-', '_').replace(' ', '_')
    if value in LEGACY_ACCOUNT_ALIASES:
        return LEGACY_ACCOUNT_ALIASES[value]
    if value in ('panel_adviser', 'panel___adviser'):
        return 'panel'
    return value if value in ACCOUNT_TYPES else ''


def _authenticated_active(user):
    return bool(
        user
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
    )


def _legacy_single_role(user):
    stored = normalize_account_type(getattr(user, 'account_type', ''))
    if stored and stored != 'student':
        return stored
    if bool(getattr(user, 'is_superuser', False)):
        return 'admin'
    if bool(getattr(user, 'is_staff', False)):
        return 'admin'
    if bool(getattr(user, 'is_department_head', False) or getattr(user, 'is_headdept', False)):
        return 'department_head'
    if bool(getattr(user, 'is_dean', False)):
        return 'dean'
    if bool(getattr(user, 'is_faculty', False)):
        return 'panel'
    return 'student'


def _audit(actor, action, target=None, summary='', metadata=None, request=None):
    # Avoid importing services at module load (services imports rbac).
    try:
        from .services import log_audit
        return log_audit(actor, action, target=target, summary=summary, metadata=metadata, request=request)
    except Exception:
        return None


def _audit_expired_assignments(user):
    if not getattr(user, 'pk', None):
        return
    now = timezone.now()
    try:
        due = list(RoleAssignment.objects.filter(
            user_id=user.pk, revoked_at__isnull=True, expired_at__isnull=True,
            expires_at__isnull=False, expires_at__lte=now,
        ))
    except Exception:
        return
    if not due:
        return
    for row in due:
        updated = RoleAssignment.objects.filter(
            pk=row.pk, expired_at__isnull=True, revoked_at__isnull=True,
        ).update(expired_at=now)
        if updated:
            try:
                AuditLog.objects.create(
                    actor=None, action='role.expired', target_type='users.useraccount',
                    target_id=str(user.pk),
                    summary=f'{row.get_role_display()} role expired for {user.email}.',
                    metadata={
                        'user_id': user.pk, 'email': user.email, 'role': row.role,
                        'assignment_id': row.pk,
                        'expires_at': row.expires_at.isoformat() if row.expires_at else None,
                        'expired_at': now.isoformat(),
                    },
                )
            except Exception:
                pass


def get_active_roles(user, audit_expiry=True, require_active=True):
    """Return the explicit active roles for an account (no role inheritance)."""
    if require_active:
        if not _authenticated_active(user):
            return frozenset()
    elif not user or not getattr(user, 'is_authenticated', False):
        return frozenset()
    legacy = _legacy_single_role(user)
    if legacy == 'admin':
        return frozenset({'admin'})
    if legacy == 'student':
        return frozenset({'student'})
    if legacy not in FACULTY_ROLES:
        return frozenset()
    if audit_expiry:
        _audit_expired_assignments(user)
    try:
        rows = list(RoleAssignment.objects.filter(user_id=user.pk))
    except Exception:
        rows = []
    if not rows:
        # Legacy/ORM-created faculty accounts predate assignment rows.
        return frozenset({legacy})
    now = timezone.now()
    active = set()
    for row in rows:
        if row.revoked_at is not None:
            continue
        if row.expires_at is not None and row.expires_at <= now:
            continue
        if row.role in FACULTY_ROLES:
            active.add(row.role)
    return frozenset(active)


def get_assigned_roles(user, audit_expiry=False):
    """Assigned roles regardless of account activation (for admin display)."""
    return get_active_roles(user, audit_expiry=audit_expiry, require_active=False)


def has_role(user, role):
    role = normalize_account_type(role)
    if not role:
        return False
    return role in get_active_roles(user)


def has_any_role(user, *roles):
    wanted = {normalize_account_type(r) for r in roles} - {''}
    return bool(get_active_roles(user) & wanted)


def get_permissions(user):
    perms = set()
    for role in get_active_roles(user):
        perms.update(ROLE_PERMISSIONS.get(role, set()))
    return perms


def has_permission(user, permission):
    return permission in get_permissions(user)


def primary_role(user):
    roles = get_active_roles(user)
    if not roles:
        return None
    for role in ('admin', 'student', 'dean', 'department_head', 'panel'):
        if role in roles:
            return role
    return None


def serialize_role_assignments(user):
    now = timezone.now()
    try:
        rows = list(RoleAssignment.objects.filter(user_id=user.pk).select_related('assigned_by', 'revoked_by').order_by('id'))
    except Exception:
        rows = []
    if rows:
        result = []
        for row in rows:
            expired = row.revoked_at is None and row.expires_at is not None and row.expires_at <= now
            active = row.revoked_at is None and not expired
            result.append({
                'id': row.pk,
                'role': row.role,
                'role_label': ACCOUNT_TYPE_LABELS.get(row.role, row.role),
                'assigned_at': row.assigned_at.isoformat() if row.assigned_at else None,
                'assigned_by': getattr(row.assigned_by, 'email', None),
                'expires_at': row.expires_at.isoformat() if row.expires_at else None,
                'revoked_at': row.revoked_at.isoformat() if row.revoked_at else None,
                'revoked_by': getattr(row.revoked_by, 'email', None),
                'expired_at': row.expired_at.isoformat() if row.expired_at else (row.expires_at.isoformat() if expired else None),
                'is_active': active,
                'is_expired': expired,
                'reason': row.reason or '',
            })
        return result
    legacy = _legacy_single_role(user)
    if legacy in FACULTY_ROLES:
        return [{
            'id': None, 'role': legacy, 'role_label': ACCOUNT_TYPE_LABELS.get(legacy, legacy),
            'assigned_at': None, 'assigned_by': None, 'expires_at': None,
            'revoked_at': None, 'revoked_by': None, 'expired_at': None,
            'is_active': True, 'is_expired': False, 'reason': 'Legacy account role',
        }]
    return []


def parse_expires_at(value):
    """Parse an optional expiration value sent by clients."""
    if value in (None, ''):
        return None
    if isinstance(value, (int, float)):
        return timezone.now() + timezone.timedelta(days=value)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return timezone.now() + timezone.timedelta(days=int(text))
    parsed = parse_datetime(text.replace('Z', '+00:00'))
    if parsed is None:
        # Support date-only values as end-of-day UTC.
        try:
            from datetime import datetime, time
            parsed = datetime.combine(datetime.fromisoformat(text).date(), time.max)
        except Exception:
            raise ValueError('Invalid expiration datetime.')
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _sync_legacy_fields(user, roles=None):
    if roles is None:
        roles = get_active_roles(user, audit_expiry=False)
    stored = normalize_account_type(getattr(user, 'account_type', ''))
    if 'admin' in roles or 'student' in roles:
        return
    ordered = [r for r in ('dean', 'department_head', 'panel') if r in roles]
    if not ordered and stored in ('admin', 'student'):
        return
    user.is_student = False
    user.is_staff = False
    user.is_superuser = False
    user.is_faculty = 'panel' in roles
    user.is_department_head = 'department_head' in roles
    user.is_headdept = 'department_head' in roles
    user.is_dean = 'dean' in roles
    if ordered:
        user.account_type = ordered[0]
    elif not user.account_type or user.account_type not in FACULTY_ROLES:
        user.account_type = 'panel'
    user.save(update_fields=[
        'account_type', 'is_student', 'is_staff', 'is_superuser',
        'is_faculty', 'is_department_head', 'is_headdept', 'is_dean',
    ])


def _materialize_legacy_role(user, now=None):
    """Create assignment rows for legacy flag/account_type-only accounts."""
    if RoleAssignment.objects.filter(user=user).exists():
        return
    stored = normalize_account_type(getattr(user, 'account_type', ''))
    if stored == 'admin' or getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False):
        return
    roles = []
    if stored in FACULTY_ROLES:
        roles.append(stored)
    flagged = []
    if getattr(user, 'is_department_head', False) or getattr(user, 'is_headdept', False):
        flagged.append('department_head')
    if getattr(user, 'is_dean', False):
        flagged.append('dean')
    if getattr(user, 'is_faculty', False):
        flagged.append('panel')
    if not roles:
        roles = flagged
    if not roles:
        return
    stamp = now or timezone.now()
    for role in roles:
        RoleAssignment.objects.create(
            user=user, role=role, assigned_at=stamp,
            reason='Migrated from existing account role.',
        )


def assign_role(user, role, actor=None, expires_at=None, reason='', request=None):
    role = normalize_account_type(role)
    if role not in FACULTY_ROLES:
        raise ValueError('Only faculty roles (panel, department_head, dean) can be assigned.')
    if isinstance(expires_at, str) or isinstance(expires_at, (int, float)):
        expires_at = parse_expires_at(expires_at)
    stored = normalize_account_type(getattr(user, 'account_type', ''))
    if stored in ('student', 'admin') or bool(getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False)):
        raise ValueError('Student and Admin accounts cannot hold faculty roles.')
    now = timezone.now()
    _materialize_legacy_role(user, now=now)
    current = RoleAssignment.objects.filter(
        user=user, role=role, revoked_at__isnull=True,
    ).order_by('-id').first()
    if current is not None and current.expires_at is not None and current.expires_at <= now:
        # Mark stale row expired before creating a fresh assignment.
        if current.expired_at is None:
            current.expired_at = now
            current.save(update_fields=['expired_at'])
        current = None
    if current is not None:
        changed = False
        if expires_at is not None and current.expires_at != expires_at:
            current.expires_at = expires_at
            changed = True
        if reason and current.reason != reason:
            current.reason = reason
            changed = True
        if changed:
            current.save(update_fields=['expires_at', 'reason'])
        assignment = current
        action = 'role.updated'
    else:
        assignment = RoleAssignment.objects.create(
            user=user, role=role, assigned_by=actor if getattr(actor, 'is_authenticated', False) else None,
            assigned_at=now, expires_at=expires_at, reason=reason or '',
        )
        action = 'role.assigned'
    if not getattr(user, 'account_type', '') or normalize_account_type(user.account_type) not in FACULTY_ROLES:
        user.account_type = role
        user.is_student = False
        user.is_staff = False
        user.is_superuser = False
        user.save(update_fields=['account_type', 'is_student', 'is_staff', 'is_superuser'])
    _sync_legacy_fields(user)
    if role == 'panel':
        try:
            from .services import ensure_faculty_profile
            ensure_faculty_profile(user)
        except Exception:
            pass
    _audit(actor, action, target=user,
           summary=f'{ACCOUNT_TYPE_LABELS.get(role, role)} role {"updated" if action == "role.updated" else "assigned"} for {user.email}.',
           metadata={
               'user_id': user.pk, 'email': user.email, 'role': role,
               'expires_at': expires_at.isoformat() if expires_at else None,
               'reason': reason or '', 'temporary': bool(expires_at),
               'roles': sorted(get_active_roles(user, audit_expiry=False)),
           }, request=request)
    return assignment


def revoke_role(user, role, actor=None, reason='', request=None):
    role = normalize_account_type(role)
    if role not in FACULTY_ROLES:
        raise ValueError('Invalid faculty role.')
    now = timezone.now()
    _materialize_legacy_role(user, now=now)
    qs = RoleAssignment.objects.filter(user=user, role=role, revoked_at__isnull=True)
    rows = list(qs)
    if not rows:
        return False
    qs.update(revoked_at=now, revoked_by=actor if getattr(actor, 'is_authenticated', False) else None)
    _sync_legacy_fields(user)
    _audit(actor, 'role.revoked', target=user,
           summary=f'{ACCOUNT_TYPE_LABELS.get(role, role)} role revoked from {user.email}.',
           metadata={
               'user_id': user.pk, 'email': user.email, 'role': role,
               'reason': reason or '', 'revoked_at': now.isoformat(),
               'roles': sorted(get_active_roles(user, audit_expiry=False)),
           }, request=request)
    return True


def set_user_roles(user, role_specs, actor=None, reason='', request=None):
    """Replace a user's active faculty roles with role_specs.

    role_specs accepts strings or dicts {'role': ..., 'expires_at': ...}.
    Expiration is preserved for unchanged roles unless explicitly supplied.
    """
    normalized = {}
    for item in role_specs or []:
        expiry_specified = False
        if isinstance(item, str):
            role, expires_at = normalize_account_type(item), None
        elif isinstance(item, dict):
            role = normalize_account_type(item.get('role') or item.get('account_type'))
            expiry_specified = 'expires_at' in item or 'expiration' in item
            expires_at = item.get('expires_at', item.get('expiration'))
            if expires_at not in (None, ''):
                expires_at = parse_expires_at(expires_at)
            else:
                expires_at = None
        else:
            continue
        if role not in FACULTY_ROLES:
            raise ValueError('Only panel, department_head and dean roles can be assigned.')
        normalized[role] = (expires_at, expiry_specified)
    _materialize_legacy_role(user)
    current_rows = list(RoleAssignment.objects.filter(user=user, revoked_at__isnull=True))
    now = timezone.now()
    current_active = {}
    for row in current_rows:
        if row.expires_at is not None and row.expires_at <= now:
            if row.expired_at is None:
                row.expired_at = now
                row.save(update_fields=['expired_at'])
            continue
        current_active[row.role] = row
    for role in list(current_active):
        if role not in normalized:
            revoke_role(user, role, actor=actor, reason=reason, request=request)
    for role, (expires_at, expiry_specified) in normalized.items():
        if role in current_active:
            row = current_active[role]
            # Update expiration when the caller supplied the field explicitly
            # (including clearing an existing expiry with null).
            if expiry_specified and row.expires_at != expires_at:
                previous_expiry = row.expires_at
                row.expires_at = expires_at
                row.save(update_fields=['expires_at'])
                _audit(actor, 'role.updated', target=user,
                       summary=f'{ACCOUNT_TYPE_LABELS.get(role, role)} role expiry updated for {user.email}.',
                       metadata={
                           'user_id': user.pk, 'email': user.email, 'role': role,
                           'previous_expires_at': previous_expiry.isoformat() if previous_expiry else None,
                           'expires_at': expires_at.isoformat() if expires_at else None,
                           'reason': reason or '',
                           'roles': sorted(get_active_roles(user, audit_expiry=False)),
                       }, request=request)
        else:
            assign_role(user, role, actor=actor, expires_at=expires_at, reason=reason, request=request)
    # Keep flag synchronization current even when no rows changed.
    _sync_legacy_fields(user)


def expire_due_assignments(now=None):
    """Mark and audit all expired assignments. Returns count expired."""
    now = now or timezone.now()
    rows = list(RoleAssignment.objects.filter(
        revoked_at__isnull=True, expired_at__isnull=True,
        expires_at__isnull=False, expires_at__lte=now,
    ).select_related('user'))
    count = 0
    for row in rows:
        updated = RoleAssignment.objects.filter(
            pk=row.pk, expired_at__isnull=True, revoked_at__isnull=True,
        ).update(expired_at=now)
        if not updated:
            continue
        count += 1
        try:
            AuditLog.objects.create(
                actor=None, action='role.expired', target_type='users.useraccount',
                target_id=str(row.user_id),
                summary=f'{row.get_role_display()} role expired for {row.user.email}.',
                metadata={
                    'user_id': row.user_id, 'email': row.user.email, 'role': row.role,
                    'assignment_id': row.pk,
                    'expires_at': row.expires_at.isoformat() if row.expires_at else None,
                    'expired_at': now.isoformat(),
                },
            )
        except Exception:
            pass
        try:
            if row.user_id:
                _sync_legacy_fields(row.user)
        except Exception:
            pass
    return count
