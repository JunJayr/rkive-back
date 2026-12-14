"""Stateful defense-workflow services.

This module layers the sequential Concept -> Proposal -> Final -> Manuscript
workflow, panel assignment/acceptance, signed approvals and schedule conflict
checks on top of the original document-generation records.
"""
import os
import uuid
from datetime import date, time
from io import BytesIO

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    ApplicationDefense, DefenseApprovalRecord, DefenseEndorsement, DefenseSchedule, Department, Faculty, Notification,
    OfficialTemplate, PanelApplication, PanelApproval, PanelAssignment, PanelRegistration,
    StudentProponent, SubmissionReview, SystemSetting, UserAccount,
)
from .services import (
    get_account_type, get_faculty_profile, is_dean, is_research_admin, is_superadmin,
    log_audit, record_application_review,
)
from .workflow import DEFAULT_DEFENSE_STAGES

STAGE_ORDER = ['panel_nomination', 'concept', 'proposal', 'final', 'manuscript']
STAGE_LABELS = {
    'panel_nomination': 'Panel Nomination',
    'concept': 'Concept Defense',
    'proposal': 'Proposal Defense',
    'final': 'Final Defense',
    'manuscript': 'Manuscript Publication',
}
DEPARTMENT_HEAD_TYPES = {'department_head'}
DEPARTMENT_ROLES = {'student', 'panel'}
SIGNATURE_SLOTS = ('panel_chair', 'adviser', 'panel1', 'panel2', 'panel3')
NOMINATION_ROLES = (
    ('adviser', 'Research Adviser'),
    ('panel_chair', 'Panel Chair'),
    ('panel1', 'Panel Member 1'),
    ('panel2', 'Panel Member 2'),
    ('panel3', 'Panel Member 3'),
)
NOMINATION_FIELDS = (
    'department', 'research_title', 'lead_researcher',
)
APPLICATION_FIELDS = (
    'department', 'research_title', 'lead_researcher', 'lead_contactno',
    'datetime_defense', 'place_defense', 'documenter',
)


class WorkflowError(Exception):
    """A user-facing workflow rule violation (mapped to HTTP 400/403/409)."""

    def __init__(self, message, code='invalid'):
        super().__init__(message)
        self.message = message
        self.code = code


def _normalize(value):
    return (value or '').strip().casefold()


def user_department(user):
    """Effective department for scoping, from the account or faculty profile."""
    if not user or not getattr(user, 'is_authenticated', False):
        return ''
    direct = (getattr(user, 'department', '') or '').strip()
    if direct:
        return direct.casefold()
    faculty = get_faculty_profile(user)
    return (getattr(faculty, 'department', '') or '').strip().casefold()


def is_department_head(user):
    return bool(
        user
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
        and (getattr(user, 'is_department_head', False) or getattr(user, 'is_headdept', False))
        and not getattr(user, 'is_superuser', False)
        and not getattr(user, 'is_staff', False)
    )


def can_manage_settings(user):
    """Admin and Superadmin manage shared ISO numbers/templates."""
    return is_superadmin(user) or is_research_admin(user)


def can_create_department_accounts(user):
    return is_superadmin(user) or is_department_head(user)


def can_manage_department(user, department):
    if is_superadmin(user):
        return True
    if not is_department_head(user) or not user_department(user):
        return False
    if _normalize(department) == user_department(user):
        return True
    # A Department Head may also manage records explicitly scoped to one of
    # their assigned programs when the department field is a broader unit.
    program = _normalize(department)
    return bool(program) and program in {
        _normalize(value) for value in (getattr(user, 'program_scope', None) or [])
    }


def full_name(user):
    if not user:
        return ''
    return f'{getattr(user, "first_name", "") or ""} {getattr(user, "last_name", "") or ""}'.strip()


def _author_names(app):
    names = [app.lead_researcher]
    for item in (app.proponents or []):
        names.append(item.get('name') if isinstance(item, dict) else item)
    for field in ('co_researcher', 'co_researcher1', 'co_researcher2', 'co_researcher3', 'co_researcher4'):
        names.append(getattr(app, field, None))
    names.extend([full_name(app.user), getattr(app.user, 'email', None)])
    return {_normalize(n) for n in names if n}


def is_group_member(user, app):
    """Group ownership: creator, explicit member, or a matching proponent."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if app.user_id == user.userID:
        return True
    if app.group_members.filter(userID=user.userID).exists():
        return True
    names = _author_names(app)
    mine = {_normalize(full_name(user)), _normalize(getattr(user, 'email', None))}
    return bool(names & mine - {''})


def can_view_application(user, app):
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if is_superadmin(user) or is_research_admin(user):
        return True
    if is_dean(user):
        # The Dean gives final approval and must be able to review the
        # complete record (panel signatures, endorsements, recommendations).
        return True
    if is_group_member(user, app):
        return True
    if can_manage_department(user, app.department):
        return True
    faculty = get_faculty_profile(user)
    if faculty and active_assignment_for_panelist(app, faculty):
        return True
    if app.panel_assignments.filter(
        panelist__user=user, is_active=True, attempt=app.current_attempt,
    ).exists():
        return True
    # Assigned adviser/chair on legacy records.
    ids = {
        app.adviser_id, app.panel_chair_id, app.panel1_id,
        app.panel2_id, app.panel3_id,
    }
    if faculty and faculty.facultyID in ids:
        return True
    return app.panel_assignments.filter(panelist__user=user, is_active=True).exists()


def can_edit_application(user, app):
    if app.status in ('submitted', 'pending', 'approved'):
        return False
    if is_superadmin(user):
        return True
    if is_group_member(user, app):
        return True
    return can_manage_department(user, app.department)


def can_submit_for_group(user, app):
    return is_group_member(user, app)


def can_assign_panels(user, app):
    if app.status in ('submitted', 'pending', 'approved', 'adviser_endorsed', 'panel_review', 'recommended'):
        return False
    return can_manage_department(user, app.department)


def stage_of(app):
    return (getattr(app, 'defense_type', '') or 'concept').strip().lower()


# ---------------------------------------------------------------------------
# Panel Nomination: persisted first stage and approved faculty roster
# ---------------------------------------------------------------------------
def normalize_title(value):
    return _normalize(value)


def latest_nomination(user, title, approved_only=False):
    """Find the nomination for this group, mirroring legacy title matching."""
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    qs = PanelApplication.objects.filter(user=user).order_by('-created_at', '-panelID')
    title = (title or '').strip()
    if title:
        qs = qs.filter(Q(research_title__iexact=title) | Q(research_title__icontains=title))
    if approved_only:
        qs = qs.filter(status='approved')
    return qs.first()


def nomination_for_application(app, approved_only=False):
    nomination = getattr(app, 'nomination', None)
    if nomination is not None:
        if not approved_only or nomination.status == 'approved':
            return nomination
        return None
    return latest_nomination(app.user, app.research_title, approved_only=approved_only)


def _roster_label(role):
    for key, label in NOMINATION_ROLES:
        if key == role:
            return label
    if role.startswith('panel'):
        suffix = role.replace('panel', '')
        return f'Panel Member {suffix}' if suffix.isdigit() else 'Panel Member'
    return role.replace('_', ' ').title()


def sanitize_roster(value):
    """Build an ordered roster from database-backed faculty IDs only."""
    entries = []
    seen = set()
    for item in value or []:
        if not isinstance(item, dict):
            continue
        faculty_id = item.get('faculty_id', item.get('id'))
        faculty = Faculty.objects.filter(facultyID=faculty_id).first() if faculty_id else None
        if not faculty or faculty.facultyID in seen:
            continue
        seen.add(faculty.facultyID)
        role = str(item.get('role') or 'extra').strip().lower()
        if role not in {key for key, _ in NOMINATION_ROLES} and not role.startswith('panel'):
            role = 'extra'
        entries.append({
            'role': role,
            'label': _roster_label(role),
            'faculty_id': faculty.facultyID,
            'name': faculty.name,
            'title': faculty.title or '',
        })
    return entries


def nomination_roster(nomination):
    """Ordered roster for a nomination, including backfilled legacy records."""
    if not nomination:
        return []
    stored = sanitize_roster(nomination.faculty_roster or [])
    if stored:
        return stored
    faculty_map = {f.facultyID: f for f in Faculty.objects.all()}
    result = []
    for role, label in NOMINATION_ROLES:
        faculty_id = getattr(nomination, f'{role}_id', None)
        if not faculty_id:
            continue
        faculty = faculty_map.get(faculty_id)
        result.append({
            'role': role,
            'label': label,
            'faculty_id': faculty_id,
            'name': faculty.name if faculty else '',
            'title': faculty.title if faculty else '',
        })
    return result


def normalize_proponents(value):
    result = []
    if isinstance(value, str):
        value = [value]
    for item in value or []:
        if isinstance(item, dict):
            name = (item.get('name') or '').strip()
            if not name:
                continue
            result.append({
                'name': name,
                'email': (item.get('email') or '').strip(),
                'user': item.get('user') or None,
            })
        else:
            name = str(item or '').strip()
            if name:
                result.append({'name': name, 'email': '', 'user': None})
    return result


def sync_legacy_roster_fields(obj, roster):
    for role, _ in NOMINATION_ROLES:
        setattr(obj, f'{role}_id', None)
    for entry in roster:
        role = entry.get('role')
        if role in {key for key, _ in NOMINATION_ROLES}:
            setattr(obj, f'{role}_id', entry.get('faculty_id'))


def sync_legacy_proponent_fields(obj, proponents):
    for index in range(1, 6):
        field = 'co_researcher' if index == 1 else f'co_researcher{index}'
        setattr(obj, field, '')
    for index, item in enumerate(proponents[:5]):
        field = 'co_researcher' if index == 0 else f'co_researcher{index + 1}'
        setattr(obj, field, item.get('name', ''))


def apply_nomination_data(nomination, data, actor=None):
    """Persist submitted nomination values using server-resolved faculty."""
    data = data or {}
    for field in NOMINATION_FIELDS:
        if field in data:
            setattr(nomination, field, data.get(field) or '')
    roster_value = data.get('faculty_roster')
    if roster_value is None:
        roster_value = [
            {'role': role, 'faculty_id': data.get(role)}
            for role, _ in NOMINATION_ROLES
            if data.get(role)
        ]
    nomination.faculty_roster = sanitize_roster(roster_value)
    nomination.proponents = normalize_proponents(data.get('proponents'))
    nomination.form_data = dict(data) if isinstance(data, dict) else {}
    sync_legacy_roster_fields(nomination, nomination.faculty_roster)
    sync_legacy_proponent_fields(nomination, nomination.proponents)
    nomination.department = nomination.department or (getattr(actor, 'department', '') or '')
    return nomination


def _nomination_adviser_user(nomination):
    roster = nomination.faculty_roster or nomination_roster(nomination)
    for entry in roster:
        if entry.get('role') == 'adviser' and entry.get('faculty_id'):
            faculty = Faculty.objects.filter(facultyID=entry['faculty_id']).select_related('user').first()
            if faculty and faculty.user_id:
                return faculty.user
    if getattr(nomination, 'adviser_id', None) and getattr(nomination.adviser, 'user_id', None):
        return nomination.adviser.user
    return None


def is_nomination_adviser(user, nomination):
    adviser = _nomination_adviser_user(nomination)
    if adviser and getattr(user, 'userID', None) == adviser.userID:
        return True
    faculty = get_faculty_profile(user)
    roster = nomination.faculty_roster or nomination_roster(nomination)
    return bool(faculty and any(e.get('role') == 'adviser' and e.get('faculty_id') == faculty.facultyID for e in roster))


def can_review_nomination_as_adviser(user, nomination):
    return is_nomination_adviser(user, nomination) and not is_research_admin(user)


def nomination_blockers(nomination):
    """Reasons shown beside a disabled nomination Submit button."""
    reasons = []
    status = nomination.status
    if status in ('submitted', 'pending'):
        reasons.append('This Panel Nomination has been submitted and is awaiting Adviser review.')
    elif status == 'adviser_approved':
        reasons.append('This Panel Nomination was approved by the Adviser and is awaiting panel invitation responses / Department Head action.')
    elif status == 'panel_invited':
        reasons.append('Panel invitations have been sent. Department Head approval is still required.')
    elif status == 'approved':
        reasons.append('This Panel Nomination is already approved.')
    elif status in ('rejected', 'revision_required'):
        reasons.append((
            'A revision attempt is required before resubmitting. '
            + (nomination.decision_reason or '').strip()
        ).strip())
    if not (nomination.research_title or '').strip():
        reasons.append('Research title is required.')
    if len(nomination.proponents or []) < 3:
        reasons.append('At least three research proponents are required.')
    roles = {entry.get('role') for entry in (nomination.faculty_roster or [])}
    for role in ('adviser', 'panel_chair', 'panel1'):
        if role not in roles:
            reasons.append(f'{_roster_label(role)} is required.')
    non_adviser_ids = {
        entry.get('faculty_id') for entry in (nomination.faculty_roster or [])
        if entry.get('role') != 'adviser' and entry.get('faculty_id')
    }
    if len(non_adviser_ids) < 3:
        reasons.append(
            'At least three distinct nominated faculty members are required '
            f'(currently {len(non_adviser_ids)}).'
        )
    return reasons


def nomination_status_reason(nomination):
    if not nomination:
        return 'No approved Panel Nomination was found for this research group.'
    status = nomination.status
    if status == 'approved':
        return ''
    if status in ('rejected', 'revision_required'):
        return 'Panel Nomination requires revision: ' + (nomination.decision_reason or 'See review comments.')
    if status in ('submitted', 'pending'):
        return 'Panel Nomination is awaiting Adviser review.'
    if status == 'adviser_approved':
        return 'Panel Nomination was approved by the Adviser. Panel invitations must be sent and completed before Department Head approval.'
    if status == 'panel_invited':
        return 'Panel invitations were sent. Waiting for panel responses and Department Head approval.'
    return 'Panel Nomination has not been approved yet.'


def _student_registration_approved(user):
    # Backward-compatible: existing students without an explicit submitted workflow
    # are not blocked unless registration was explicitly rejected/returned.
    status = (getattr(user, 'registration_status', '') or 'draft')
    return status in ('approved', 'draft') and status != 'draft' or status == 'approved'


def ensure_student_registration_approved(user):
    status = (getattr(user, 'registration_status', '') or 'draft')
    if status == 'approved':
        return
    # Legacy/seeded student accounts may have no registration workflow record.
    # Do not block them unless they explicitly entered the registration workflow.
    if status == 'draft' and not getattr(user, 'registration_submitted_at', None):
        return
    raise WorkflowError(
        'Student academic registration must be approved by the Adviser before this action.',
        'registration_required',
    )


@transaction.atomic
def submit_student_registration(user, data):
    if get_account_type(user) != 'student':
        raise WorkflowError('Only student accounts can submit student registration.', 'forbidden')
    dept = (data.get('department') or data.get('registration_department') or user.department or '').strip()
    if not dept:
        raise WorkflowError('Department is required for student registration.', 'invalid')
    proponents = normalize_proponents(data.get('proponents') or [])
    # ensure lead is present
    lead_name = full_name(user)
    if lead_name and not any(_normalize(p.get('name')) == _normalize(lead_name) for p in proponents):
        proponents.insert(0, {'name': lead_name, 'email': getattr(user, 'email', '') or '', 'user': user.userID})
    if len(proponents) < 1:
        raise WorkflowError('At least one proponent is required.', 'invalid')
    # adviser selection (explicit assigned adviser; only this adviser may review)
    adviser_id = data.get('adviser_id') or data.get('faculty_id') or data.get('registration_adviser_id')
    adviser = Faculty.objects.filter(facultyID=adviser_id).select_related('user').first() if adviser_id else None
    if not adviser or not adviser.user_id:
        raise WorkflowError('Select a valid Adviser account for registration approval.', 'invalid')
    if get_account_type(adviser.user) not in ('panel', 'adviser') and not getattr(adviser.user, 'is_faculty', False):
        raise WorkflowError('Selected adviser must be a Panel/Adviser account.', 'invalid')
    # replace proponents
    StudentProponent.objects.filter(student=user).delete()
    for idx, p in enumerate(proponents):
        StudentProponent.objects.create(
            student=user,
            name=p.get('name',''),
            email=p.get('email','') or '',
            student_number=(p.get('student_number') or '') if isinstance(p, dict) else '',
            is_lead=(idx == 0),
            order=idx,
        )
    user.registration_department = dept
    user.department = user.department or dept
    user.registration_status = 'submitted'
    user.registration_submitted_at = timezone.now()
    user.registration_reason = ''
    user.registration_reviewed_by = None
    user.registration_approved_at = None
    user.registration_adviser = adviser
    user.save(update_fields=[
        'registration_department', 'department', 'registration_status',
        'registration_submitted_at', 'registration_reason', 'registration_reviewed_by', 'registration_approved_at',
        'registration_adviser',
    ])
    # store adviser as pending mentorship/request marker using notification metadata; avoid blocking existing mentorship flow
    notify(adviser.user, 'Student registration submitted',
           f'{full_name(user) or user.email} submitted academic registration and selected you as Adviser.',
           'registration', '/panel', {'student_id': user.userID, 'department': dept})
    log_audit(user, 'registration.submitted', target=user,
              summary='Submitted student academic registration.',
              metadata={'department': dept, 'adviser_id': adviser.facultyID, 'proponent_count': len(proponents)})
    return user


@transaction.atomic
def review_student_registration(student_user, adviser_user, decision, reason=''):
    if get_account_type(student_user) != 'student':
        raise WorkflowError('Target account is not a student.', 'invalid')
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid registration decision.', 'invalid')
    if (student_user.registration_status or 'draft') != 'submitted':
        raise WorkflowError('Student registration is not awaiting review.', 'invalid')
    faculty = get_faculty_profile(adviser_user)
    if not faculty:
        raise WorkflowError('Only an Adviser/Panel account can review student registration.', 'forbidden')
    adviser_dept = user_department(adviser_user)
    student_dept = _normalize(student_user.registration_department or student_user.department)
    if adviser_dept and student_dept and adviser_dept != student_dept and not can_manage_department(adviser_user, student_dept):
        raise WorkflowError('You cannot review registrations outside your department scope.', 'forbidden')
    assigned = getattr(student_user, 'registration_adviser', None)
    if assigned is None:
        raise WorkflowError('This registration has no assigned Adviser. The student must resubmit and select an Adviser.', 'invalid')
    if assigned.facultyID != faculty.facultyID:
        raise WorkflowError('Only the assigned Adviser may review this student registration.', 'forbidden')
    if decision != 'approved' and not (reason or '').strip():
        raise WorkflowError('A reason is required when returning a registration.', 'reason_required')
    student_user.registration_status = decision
    student_user.registration_reason = '' if decision == 'approved' else reason.strip()
    student_user.registration_reviewed_by = adviser_user
    student_user.registration_approved_at = timezone.now() if decision == 'approved' else None
    if decision == 'approved' and not student_user.department:
        student_user.department = student_user.registration_department
    student_user.save(update_fields=['registration_status','registration_reason','registration_reviewed_by','registration_approved_at','department'])
    notify(student_user, 'Academic registration decision',
           f'Your academic registration was {decision.replace("_", " ")}.' + (f' Reason: {student_user.registration_reason}' if student_user.registration_reason else ''),
           'registration', '/auth/register', {'status': decision})
    log_audit(adviser_user, f'registration.{decision}', target=student_user,
              summary=f'Student registration {decision}.',
              metadata={'reason': student_user.registration_reason, 'department': student_user.registration_department, 'adviser_id': faculty.facultyID})
    return student_user


def serialize_student_registration(user):
    props = [{
        'proponent_id': p.proponentID,
        'name': p.name,
        'email': p.email,
        'student_number': p.student_number,
        'is_lead': p.is_lead,
        'order': p.order,
    } for p in StudentProponent.objects.filter(student=user)]
    adv = getattr(user, 'registration_adviser', None)
    return {
        'user_id': user.userID,
        'email': getattr(user, 'email', '') or '',
        'first_name': getattr(user, 'first_name', '') or '',
        'last_name': getattr(user, 'last_name', '') or '',
        'status': getattr(user, 'registration_status', 'draft') or 'draft',
        'department': getattr(user, 'registration_department', '') or getattr(user, 'department', '') or '',
        'submitted_at': user.registration_submitted_at.isoformat() if getattr(user, 'registration_submitted_at', None) else None,
        'approved_at': user.registration_approved_at.isoformat() if getattr(user, 'registration_approved_at', None) else None,
        'reason': getattr(user, 'registration_reason', '') or '',
        'adviser_id': adv.facultyID if adv else None,
        'adviser_name': adv.name if adv else '',
        'proponents': props,
    }


@transaction.atomic
def submit_panel_registration(user, data, signature_file=None):
    if get_account_type(user) != 'panel':
        raise WorkflowError('Only Panel / Adviser accounts can submit panel registration.', 'forbidden')
    full_name_value = (data.get('full_name') or full_name(user) or '').strip()
    email = (data.get('email') or getattr(user, 'email', '') or '').strip().lower()
    department = (data.get('department') or getattr(user, 'department', '') or '').strip()
    if not full_name_value:
        raise WorkflowError('Full name is required.', 'invalid')
    if not email or '@' not in email:
        raise WorkflowError('A valid email is required.', 'invalid')
    if not department:
        raise WorkflowError('Department is required.', 'invalid')
    reg, _ = PanelRegistration.objects.get_or_create(user=user, defaults={'full_name': full_name_value, 'email': email, 'department': department})
    reg.full_name = full_name_value
    reg.email = email
    reg.department = department
    if signature_file is not None:
        if hasattr(signature_file, 'size') and signature_file.size and signature_file.size > 5 * 1024 * 1024:
            raise WorkflowError('Signature image is too large (max 5 MB).', 'invalid')
        reg.signature = signature_file
    if not reg.signature:
        raise WorkflowError('An e-signature image is required for panel registration.', 'signature_required')
    reg.status = 'submitted'
    reg.submitted_at = timezone.now()
    reg.reviewed_at = None
    reg.reviewed_by = None
    reg.decision_reason = ''
    # keep account department in sync for scoping; activation remains separate
    user.department = user.department or department
    reg.save()
    user.save(update_fields=['department'])
    notify_department_heads(department, 'Panel registration submitted',
                            f'{reg.full_name} submitted panel registration for {department}.',
                            '/department-head', {'panel_registration_id': reg.registrationID, 'user_id': user.userID})
    log_audit(user, 'panel_registration.submitted', target=reg,
              summary='Submitted panel registration.',
              metadata={'department': department, 'has_signature': bool(reg.signature)})
    return reg


def is_panel_registration_approved(user):
    if get_account_type(user) != 'panel':
        return True
    reg = PanelRegistration.objects.filter(user=user).first()
    return bool(reg and reg.status == 'approved')


def ensure_panel_registration_approved(user):
    if not is_panel_registration_approved(user):
        raise WorkflowError('Panel registration must be approved by the Department Head before participating in defenses.', 'panel_registration_required')


@transaction.atomic
def review_panel_registration(registration, actor, decision, reason=''):
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid decision.', 'invalid')
    if not can_manage_department(actor, registration.department):
        raise WorkflowError('You cannot review panel registrations outside your department scope.', 'forbidden')
    if registration.status not in ('submitted', 'pending', 'draft'):
        # allow re-review of submitted records only
        if registration.status not in ('submitted',):
            raise WorkflowError('This panel registration is not awaiting review.', 'invalid')
    if decision != 'approved' and not (reason or '').strip():
        raise WorkflowError('A reason is required when returning a panel registration.', 'reason_required')
    registration.status = decision
    registration.decision_reason = '' if decision == 'approved' else reason.strip()
    registration.reviewed_by = actor
    registration.reviewed_at = timezone.now()
    if decision == 'approved':
        faculty = get_faculty_profile(registration.user) or ensure_faculty_profile_for_registration(registration)
        if faculty:
            registration.faculty = faculty
    registration.save()
    notify(registration.user, 'Panel registration decision',
           f'Your panel registration was {decision.replace("_", " ")}.' + (f' Reason: {registration.decision_reason}' if registration.decision_reason else ''),
           'panel_registration', '/panel', {'status': decision})
    log_audit(actor, f'panel_registration.{decision}', target=registration,
              summary=f'Panel registration {decision}.',
              metadata={'user_id': registration.user_id, 'reason': registration.decision_reason})
    return registration


def ensure_faculty_profile_for_registration(registration):
    # ensure Faculty exists and is linked for approved panel accounts
    user = registration.user
    if not user:
        return None
    from .services import ensure_faculty_profile
    if get_account_type(user) != 'panel':
        return None
    # temporarily ensure department/name available
    if registration.department and not user.department:
        user.department = registration.department
        user.save(update_fields=['department'])
    faculty = ensure_faculty_profile(user)
    if faculty and registration.full_name and (faculty.name or '').strip().casefold() != registration.full_name.strip().casefold():
        conflict = Faculty.objects.filter(name__iexact=registration.full_name.strip()).exclude(facultyID=faculty.facultyID).exists()
        if not conflict:
            faculty.name = registration.full_name.strip()
            faculty.department = registration.department or faculty.department
            faculty.save(update_fields=['name', 'department'])
    return faculty


def serialize_panel_registration(reg):
    if not reg:
        return None
    return {
        'registration_id': reg.registrationID,
        'user_id': reg.user_id,
        'full_name': reg.full_name,
        'email': reg.email,
        'department': reg.department,
        'status': reg.status,
        'submitted_at': reg.submitted_at.isoformat() if reg.submitted_at else None,
        'reviewed_at': reg.reviewed_at.isoformat() if reg.reviewed_at else None,
        'decision_reason': reg.decision_reason or '',
        'has_signature': bool(reg.signature),
        'signature_url': f'/api/registration/panel/{reg.registrationID}/signature/' if reg.signature else None,
    }


@transaction.atomic
def save_nomination(user, data, nomination=None, submit=False):
    ensure_student_registration_approved(user)
    created = nomination is None
    nomination = nomination or PanelApplication(user=user, status='draft')
    apply_nomination_data(nomination, data, user)
    if submit:
        blockers = nomination_blockers(nomination)
        if blockers:
            raise WorkflowError('Panel Nomination is not ready to submit.', 'blocked')
        nomination.status = 'submitted'
        nomination.submitted_at = timezone.now()
        nomination.decision_reason = ''
        nomination.adviser_approved_at = None
        nomination.adviser_approved_by = None
        nomination.department_head_approved_at = None
        nomination.department_head_approved_by = None
    nomination.save()
    nomination.group_members.add(user)
    if created:
        log_audit(user, 'nomination.created', target=nomination,
                  summary='Created Panel Nomination.',
                  metadata={'nomination_id': nomination.panelID}, request=None)
    if submit:
        log_audit(user, 'nomination.submitted', target=nomination,
                  summary='Submitted Panel Nomination for Adviser review.',
                  metadata={'nomination_id': nomination.panelID, 'attempt': nomination.current_attempt},
                  request=None)
        adviser = _nomination_adviser_user(nomination)
        if adviser:
            notify(adviser, 'Panel nomination awaiting your review',
                   f'{nomination.research_title or "A panel nomination"} was submitted and needs Adviser review.',
                   'nomination', '/panel', {'nomination_id': nomination.panelID})
    return nomination, created


@transaction.atomic
def revise_nomination(nomination, actor):
    if nomination.status not in ('rejected', 'revision_required'):
        raise WorkflowError('Only a rejected nomination can be revised.', 'invalid')
    nomination.status = 'draft'
    nomination.current_attempt += 1
    nomination.submitted_at = None
    nomination.approved_at = None
    nomination.decision_reason = ''
    nomination.adviser_approved_at = None
    nomination.adviser_approved_by = None
    nomination.department_head_approved_at = None
    nomination.department_head_approved_by = None
    nomination.save(update_fields=[
        'status', 'current_attempt', 'submitted_at', 'approved_at', 'decision_reason',
        'adviser_approved_at', 'adviser_approved_by', 'department_head_approved_at', 'department_head_approved_by',
    ])
    log_audit(actor, 'nomination.revised', target=nomination,
              summary=f'Started nomination revision {nomination.current_attempt}.',
              metadata={'attempt': nomination.current_attempt}, request=None)
    return nomination


@transaction.atomic
def adviser_review_nomination(nomination, actor, decision, comments=''):
    if not can_review_nomination_as_adviser(actor, nomination):
        raise WorkflowError('Only the nominated Adviser can review this nomination.', 'forbidden')
    if nomination.status not in ('submitted', 'pending'):
        raise WorkflowError('This nomination is not awaiting Adviser review.', 'invalid')
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid nomination decision.', 'invalid')
    if decision != 'approved' and not (comments or '').strip():
        raise WorkflowError('A reason is required when returning a nomination.', 'reason_required')
    if decision == 'approved':
        nomination.status = 'adviser_approved'
        nomination.adviser_approved_at = timezone.now()
        nomination.adviser_approved_by = actor
        nomination.decision_reason = ''
        nomination.save(update_fields=['status','adviser_approved_at','adviser_approved_by','decision_reason'])
        # Invitations are sent only after Adviser approval.
        seed_nomination_invitations(nomination, actor)
        nomination.status = 'panel_invited'
        nomination.save(update_fields=['status'])
        notify_department_heads(nomination.department, 'Nomination ready for panel/department review',
                                f'{nomination.research_title or "A panel nomination"} was approved by the Adviser and panel invitations were sent.',
                                '/department-head', {'nomination_id': nomination.panelID})
    else:
        nomination.status = decision
        nomination.decision_reason = (comments or '').strip()
        nomination.adviser_approved_at = None
        nomination.adviser_approved_by = None
        nomination.save(update_fields=['status','decision_reason','adviser_approved_at','adviser_approved_by'])
    recipients = {nomination.user_id}
    recipients.update(nomination.group_members.values_list('userID', flat=True))
    for user in UserAccount.objects.filter(userID__in=recipients, is_active=True):
        notify(user, 'Panel Nomination Adviser decision',
               f'{nomination.research_title or "Your Panel Nomination"} was {decision.replace("_"," ")} by the Adviser.' + (f' Reason: {nomination.decision_reason}' if nomination.decision_reason else ''),
               'application_decision', '/user/panel-nomination', {'nomination_id': nomination.panelID})
    log_audit(actor, f'nomination.adviser_{decision}', target=nomination,
              summary=f'Adviser {decision} panel nomination.',
              metadata={'nomination_id': nomination.panelID, 'reason': nomination.decision_reason})
    return nomination


@transaction.atomic
def department_head_review_nomination(nomination, actor, decision, comments=''):
    if not can_manage_department(actor, nomination.department):
        raise WorkflowError('You cannot review nominations outside your department scope.', 'forbidden')
    if nomination.status not in ('adviser_approved', 'panel_invited'):
        raise WorkflowError('Nomination must be Adviser-approved before Department Head decision.', 'invalid')
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid nomination decision.', 'invalid')
    if decision == 'approved':
        app = seeded_nomination_application(nomination)
        assignments = list(active_assignments(app)) if app else []
        if not assignments:
            raise WorkflowError('Panel invitations have not been sent yet.', 'invalid')
        pending = [a for a in assignments if a.response == 'pending']
        declined = [a for a in assignments if a.response == 'declined']
        if pending or declined:
            reasons = []
            if pending:
                reasons.append('Pending responses: ' + ', '.join((a.panelist.name if a.panelist else 'Unknown') for a in pending))
            if declined:
                reasons.append('Declined invitations must be replaced: ' + ', '.join((a.panelist.name if a.panelist else 'Unknown') for a in declined))
            raise WorkflowError(' '.join(reasons), 'blocked')
        nomination.status = 'approved'
        nomination.approved_at = timezone.now()
        nomination.department_head_approved_at = timezone.now()
        nomination.department_head_approved_by = actor
        nomination.decision_reason = ''
    else:
        if not (comments or '').strip():
            raise WorkflowError('A reason is required when returning a nomination.', 'reason_required')
        nomination.status = decision
        nomination.decision_reason = (comments or '').strip()
        nomination.department_head_approved_at = None
        nomination.department_head_approved_by = None
        nomination.approved_at = None
        # lock invitations on return
        app = seeded_nomination_application(nomination)
        if app:
            app.panel_assignments.filter(attempt=app.current_attempt, is_active=True).update(is_active=False)
    nomination.save(update_fields=['status','approved_at','department_head_approved_at','department_head_approved_by','decision_reason'])
    recipients = {nomination.user_id}
    recipients.update(nomination.group_members.values_list('userID', flat=True))
    for user in UserAccount.objects.filter(userID__in=recipients, is_active=True):
        notify(user, 'Panel Nomination Department Head decision',
               f'{nomination.research_title or "Your Panel Nomination"} was {decision.replace("_"," ")} by the Department Head.' + (f' Reason: {nomination.decision_reason}' if nomination.decision_reason else ''),
               'application_decision', '/user/panel-nomination', {'nomination_id': nomination.panelID})
    log_audit(actor, f'nomination.department_head_{decision}', target=nomination,
              summary=f'Department Head {decision} panel nomination.',
              metadata={'nomination_id': nomination.panelID, 'reason': nomination.decision_reason})
    return nomination


@transaction.atomic
def set_nomination_decision(nomination, status, actor, comments='', formal=False):
    """Legacy compatibility wrapper. Does NOT auto-approve final nomination on invitation acceptance."""
    if status not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid nomination decision.', 'invalid')
    if not formal:
        # keep as pending review marker for legacy review endpoints
        if nomination.status in ('draft',):
            nomination.status = 'submitted'
        nomination.decision_reason = comments or nomination.decision_reason or ''
        nomination.save(update_fields=['status', 'decision_reason'])
        return nomination
    # Formal decisions must go through explicit role actions.
    if status == 'approved':
        raise WorkflowError('Final nomination approval requires Department Head action.', 'forbidden')
    return department_head_review_nomination(nomination, actor, status, comments) if can_manage_department(actor, nomination.department) else adviser_review_nomination(nomination, actor, status, comments)


def seeded_nomination_application(nomination):
    """First concept-defense draft seeded from a nomination, if any."""
    if not nomination:
        return None
    seeded_app = ApplicationDefense.objects.filter(
        nomination=nomination, defense_type='concept',
    ).order_by('-applicationID').first()
    if seeded_app is None:
        seeded_app = ApplicationDefense.objects.filter(
            user=nomination.user, defense_type='concept',
            research_title__iexact=(nomination.research_title or '').strip(),
        ).order_by('-applicationID').first()
    return seeded_app


def sync_nomination_approval_from_invitations(nomination):
    """Compatibility shim.

    IMPORTANT: nominations are NOT auto-approved when all panelists accept.
    Acceptance only satisfies invitation readiness; Department Head must approve.
    """
    if not nomination:
        return nomination
    if nomination.status == 'adviser_approved':
        app = seeded_nomination_application(nomination)
        if app and active_assignments(app):
            nomination.status = 'panel_invited'
            nomination.save(update_fields=['status'])
    return nomination


def serialize_nomination(nomination, user=None, include_history=True):
    nomination = sync_nomination_approval_from_invitations(nomination)
    reviews = panel_reviews(nomination)
    seeded_app = seeded_nomination_application(nomination)
    panel_invitations = []
    if seeded_app:
        for a in active_assignments(seeded_app):
            panel_invitations.append({
                'assignment_id': a.assignmentID,
                'faculty_id': a.panelist_id,
                'name': a.panelist.name if a.panelist else '',
                'position': a.position,
                'position_label': a.get_position_display(),
                'response': a.response,
                'response_reason': a.response_reason or '',
                'responded_at': a.responded_at.isoformat() if a.responded_at else None,
            })

    data = {
        'nomination_id': nomination.panelID,
        'id': nomination.panelID,
        'panelID': nomination.panelID,
        'stage': 'panel_nomination',
        'stage_label': STAGE_LABELS['panel_nomination'],
        'department': nomination.department or '',
        'research_title': nomination.research_title or '',
        'lead_researcher': nomination.lead_researcher or '',
        'lead_contactno': (nomination.form_data or {}).get('lead_contactno', ''),
        'proponents': nomination.proponents or [],
        'faculty_roster': nomination.faculty_roster or nomination_roster(nomination),
        'form_data': nomination.form_data or {},
        'status': nomination.status,
        'decision_reason': nomination.decision_reason or '',
        'submitted_at': nomination.submitted_at.isoformat() if nomination.submitted_at else None,
        'approved_at': nomination.approved_at.isoformat() if nomination.approved_at else None,
        'adviser_approved_at': nomination.adviser_approved_at.isoformat() if getattr(nomination,'adviser_approved_at',None) else None,
        'adviser_approved_by': getattr(nomination.adviser_approved_by, 'email', None) if getattr(nomination, 'adviser_approved_by_id', None) else None,
        'department_head_approved_at': nomination.department_head_approved_at.isoformat() if getattr(nomination,'department_head_approved_at',None) else None,
        'department_head_approved_by': getattr(nomination.department_head_approved_by, 'email', None) if getattr(nomination, 'department_head_approved_by_id', None) else None,
        'attempt': nomination.current_attempt,
        'created_at': nomination.created_at.isoformat() if nomination.created_at else None,
        'docx_file': nomination.docx_file.name if nomination.docx_file else '',
        'pdf_file': nomination.pdf_file.name if nomination.pdf_file else '',
        'submit_blockers': nomination_blockers(nomination),
        'reason': nomination_status_reason(nomination),
        'panel_invitations': panel_invitations,
        'stage_gate': {
            'stage': 'panel_nomination',
            'satisfied': nomination.status == 'approved',
            'missing': [] if nomination.status == 'approved' else ['panel_nomination'],
            'message': nomination_status_reason(nomination),
        },
    }
    if include_history:
        data['reviews'] = [
            {
                'review_id': r.reviewID,
                'reviewer': r.reviewer.name if r.reviewer else '',
                'status': r.status,
                'comments': r.comments,
                'reviewed_at': r.reviewed_at.isoformat() if r.reviewed_at else None,
            }
            for r in reviews
        ]
    if user:
        data['permissions'] = {
            'can_view': is_group_member(user, nomination) or can_manage_department(user, nomination.department),
            'can_edit': (
                nomination.status in ('draft', 'rejected', 'revision_required')
                and (is_group_member(user, nomination) or can_manage_department(user, nomination.department))
            ),
            'can_submit': is_group_member(user, nomination),
        }
    return data


def apply_application_data(app, data, roster, nomination):
    """Persist defense form values while locking faculty to the approved roster."""
    data = data or {}
    for field in APPLICATION_FIELDS:
        if field in data:
            setattr(app, field, data.get(field) or '')
    app.proponents = normalize_proponents(data.get('proponents'))
    app.form_data = dict(data)
    app.faculty_roster = roster or []
    if nomination:
        app.nomination = nomination
    sync_legacy_roster_fields(app, app.faculty_roster)
    sync_legacy_proponent_fields(app, app.proponents)
    return app


def seed_assignments_from_roster(app, roster, actor=None):
    """Seed the Department Head's panel with the approved nomination roster."""
    if not roster:
        return []
    existing = active_assignments(app)
    seen = {a.panelist_id for a in existing if a.panelist_id}
    created = []
    slot = 0
    for entry in roster:
        role = entry.get('role')
        faculty_id = entry.get('faculty_id')
        if not faculty_id or faculty_id in seen:
            continue
        if role in ('adviser', 'panel_chair', 'panel1', 'panel2', 'panel3'):
            position = role
        else:
            position = 'extra'
        if position == 'extra':
            slot += 1
        assignment = PanelAssignment.objects.create(
            application=app, panelist_id=faculty_id, position=position, slot=slot,
            attempt=app.current_attempt, assigned_by=actor, response='pending',
        )
        seen.add(faculty_id)
        created.append(assignment)
        faculty = Faculty.objects.filter(facultyID=faculty_id).first()
        if faculty and faculty.user and getattr(faculty.user, 'is_active', False):
            notify(faculty.user, 'Defense panel assignment',
                   f'You were nominated as {_roster_label(role)} for '
                   f'{app.research_title or "a defense application"}. Please accept or decline.',
                   'panel_assignment', '/panel',
                   {'assignment_id': assignment.assignmentID, 'application_id': app.applicationID})
    return created


def seed_nomination_invitations(nomination, actor=None):
    """Create the first defense draft and invite every nominated faculty member.

    Panel invitations are tied to a defense application, so a submitted
    nomination seeds the first (concept) draft. The draft remains locked by the
    stage gate until the nomination itself is approved, but panelists can
    already accept or decline their invitations.
    """
    if not nomination:
        return []
    roster = nomination.faculty_roster or nomination_roster(nomination)
    if not roster:
        return []

    title = (nomination.research_title or '').strip()
    drafts = ApplicationDefense.objects.filter(
        user=nomination.user, defense_type='concept', status='draft',
    ).order_by('-applicationID')
    app = drafts.filter(research_title__iexact=title).first() if title else drafts.first()

    if app is None:
        app = ApplicationDefense(
            user=nomination.user, defense_type='concept', status='draft',
            department=nomination.department or '',
            research_title=title,
        )

    context = dict(nomination.form_data or {})
    context.update({
        'department': nomination.department or '',
        'research_title': title,
        'lead_researcher': nomination.lead_researcher or '',
        'lead_contactno': (nomination.form_data or {}).get('lead_contactno', ''),
        'proponents': nomination.proponents or [],
    })
    apply_application_data(app, context, roster, nomination)
    app.save()

    # The draft is seeded once per submitted roster. If a revision changed the
    # nominated people, retire stale invitations before adding the new ones so
    # panelists who are no longer part of the study cannot keep an active slot.
    desired_ids = {
        entry.get('faculty_id') for entry in roster
        if entry.get('faculty_id')
    }
    if app.status == 'draft':
        for assignment in app.panel_assignments.filter(
            attempt=app.current_attempt, is_active=True,
        ):
            if assignment.panelist_id not in desired_ids:
                assignment.is_active = False
                assignment.save(update_fields=['is_active', 'updated_at'])

    app.group_members.add(nomination.user)
    app.group_members.add(*nomination.group_members.all())
    return seed_assignments_from_roster(app, roster, actor)


def active_assignments(app, include_adviser=True):
    qs = app.panel_assignments.filter(attempt=app.current_attempt, is_active=True)
    if not include_adviser:
        qs = qs.exclude(position='adviser')
    return qs.select_related('panelist', 'panelist__user')


def active_assignment_for_panelist(app, faculty):
    if not faculty:
        return None
    return active_assignments(app).filter(panelist=faculty).first()


# ---------------------------------------------------------------------------
# Stage sequencing and submission rules
# ---------------------------------------------------------------------------
def approved_stages(user, app):
    """Stages approved by this research group (legacy records included)."""
    approved = set()
    title = (app.research_title or '').strip()
    qs = ApplicationDefense.objects.filter(user=app.user)
    if title:
        qs = qs.filter(Q(research_title__iexact=title) | Q(research_title__icontains=title))
    for defense in qs.filter(status='approved'):
        approved.add(stage_of(defense))

    # The approved Panel Nomination is the mandatory first stage.
    if nomination_for_application(app, approved_only=True):
        approved.add('panel_nomination')
    else:
        from django.contrib.contenttypes.models import ContentType
        try:
            nomination_ct = ContentType.objects.get(app_label='users', model='panelapplication')
        except ContentType.DoesNotExist:
            nomination_ct = None
        if nomination_ct is not None:
            nomination_ids = set(
                PanelApplication.objects.filter(user=app.user)
                .filter(Q(research_title__iexact=title) | Q(research_title__icontains=title))
                .values_list('panelID', flat=True)
            ) if title else set(
                PanelApplication.objects.filter(user=app.user).values_list('panelID', flat=True)
            )
            if SubmissionReview.objects.filter(
                content_type=nomination_ct, object_id__in=nomination_ids, status='approved'
            ).exists():
                approved.add('panel_nomination')

    ct = None
    try:
        from django.contrib.contenttypes.models import ContentType
        ct = ContentType.objects.get(app_label='users', model='applicationdefense')
    except Exception:
        pass
    if ct is not None:
        legacy_ids = set(qs.filter(status='draft').values_list('applicationID', flat=True))
        for row in SubmissionReview.objects.filter(
            content_type=ct, object_id__in=legacy_ids, status='approved'
        ).values_list('object_id', flat=True):
            legacy = qs.filter(applicationID=row).first()
            if legacy:
                approved.add(stage_of(legacy))

    # Groups that predate Panel Nomination have no nomination row at all. An
    # approved historical defense is enough evidence that they were allowed to
    # continue, so keep those approvals usable without weakening the gate for
    # groups that do have an explicit pending/rejected nomination.
    explicit = PanelApplication.objects.filter(user=app.user)
    explicit = explicit.filter(
        Q(research_title__iexact=title) | Q(research_title__icontains=title)
    ) if title else explicit
    if not explicit.exists() and any(
        stage in approved for stage in ('concept', 'proposal', 'final', 'manuscript')
    ):
        approved.add('panel_nomination')
    return approved


def stage_gate(app):
    stage = stage_of(app)
    done = approved_stages(app.user, app)
    prerequisites = []
    for item in DEFAULT_DEFENSE_STAGES:
        if item['key'] == stage:
            prerequisites = list(item['requires'])
            break
    if stage in ('concept', 'proposal', 'final') and 'panel_nomination' not in prerequisites:
        prerequisites.insert(0, 'panel_nomination')
    blocked = [p for p in prerequisites if p not in done]
    if not blocked:
        message = ''
    elif blocked[0] == 'panel_nomination':
        # Give students the actionable state (pending/rejected/no record) rather
        # than only the generic prerequisite label.
        message = nomination_status_reason(nomination_for_application(app))
    else:
        message = (
            f'{STAGE_LABELS.get(blocked[0], blocked[0])} must be approved before '
            f'{STAGE_LABELS.get(stage, stage)} can proceed.'
        )
    return {
        'stage': stage,
        'prerequisites': prerequisites,
        'completed': sorted(done),
        'satisfied': not blocked,
        'missing': blocked,
        'message': message,
    }


def panel_readiness(app):
    assignments = list(active_assignments(app, include_adviser=False))
    distinct = {a.panelist_id for a in assignments if a.panelist_id}
    accepted = [a for a in assignments if a.response == 'accepted']
    pending = [a for a in assignments if a.response == 'pending']
    declined = [a for a in assignments if a.response == 'declined']

    def name(a):
        return a.panelist.name if a.panelist else 'Unknown panelist'

    return {
        'count': len(assignments),
        'distinct_count': len(distinct),
        'accepted': [name(a) for a in accepted],
        'pending': [name(a) for a in pending],
        'declined': [name(a) for a in declined],
        'all_accepted': bool(assignments) and not pending and not declined and len(distinct) >= 3,
    }


def panel_confirmations(app):
    """Per-stage confirmation state for every active member (adviser included).

    ``panel_readiness`` intentionally counts only the non-adviser panel for the
    minimum-three rule. Each defense stage, however, also invites the adviser,
    so this helper exposes the full roster state used by the submission gate and
    by the student's confirmation card.
    """
    assignments = list(active_assignments(app))
    panelist_ids = [a.panelist_id for a in assignments if a.panelist_id]
    decisions = {
        approval.panelist_id: approval.status
        for approval in PanelApproval.objects.filter(
            application=app, attempt=app.current_attempt,
            panelist_id__in=panelist_ids,
        )
    }

    def name(assignment):
        return assignment.panelist.name if assignment.panelist else 'Unknown panelist'

    accepted = [a for a in assignments if a.response == 'accepted']
    pending = [a for a in assignments if a.response == 'pending']
    declined = [a for a in assignments if a.response == 'declined']
    approved = [a for a in assignments if decisions.get(a.panelist_id) == 'approved']
    rejected = [
        a for a in assignments
        if decisions.get(a.panelist_id) in ('rejected', 'revision_required')
    ]
    return {
        'count': len(assignments),
        'accepted': [name(a) for a in accepted],
        'pending': [name(a) for a in pending],
        'declined': [name(a) for a in declined],
        'approved': [name(a) for a in approved],
        'rejected': [name(a) for a in rejected],
        'all_accepted': bool(assignments) and not pending and not declined,
        'all_approved': bool(assignments) and len(approved) == len(assignments),
    }


def _panel_registration_ok_for_faculty(faculty):
    if not faculty or not faculty.user_id:
        # Legacy faculty records without linked accounts remain usable.
        return True, ''
    user = faculty.user
    if get_account_type(user) != 'panel':
        return True, ''
    reg = PanelRegistration.objects.filter(user=user).first()
    if reg and reg.status == 'approved':
        return True, ''
    if reg:
        return False, f'Panel registration for {faculty.name} is {reg.status}; Department Head approval is required before participation.'
    return False, f'Panel registration for {faculty.name} has not been approved by the Department Head.'


def _ensure_panel_registration_for_assignments(assignments):
    reasons = []
    for a in assignments:
        ok, msg = _panel_registration_ok_for_faculty(a.panelist)
        if not ok:
            reasons.append(msg)
    return reasons


def endorsement_for_attempt(app, attempt=None):
    attempt = app.current_attempt if attempt is None else attempt
    return DefenseEndorsement.objects.filter(application=app).order_by('-created_at', '-endorsementID').first()


def is_endorsed_for_attempt(app, attempt=None):
    attempt = app.current_attempt if attempt is None else attempt
    rec = DefenseApprovalRecord.objects.filter(application=app, attempt=attempt, action='adviser_endorsed').order_by('-created_at').first()
    if rec:
        returned = DefenseApprovalRecord.objects.filter(application=app, attempt=attempt, action__in=['adviser_returned','dh_returned','dean_returned']).order_by('-created_at').first()
        return not (returned and returned.created_at > rec.created_at)
    end = endorsement_for_attempt(app)
    return bool(end and end.endorsed and (end.decided_at or end.created_at) and (not app.submitted_at or end.decided_at >= app.submitted_at or end.created_at >= (app.submitted_at or end.created_at)))


def submission_blockers(app):
    """Submission blockers for Concept/Proposal/Final defense applications."""
    reasons = []
    status = app.status
    if status in ('submitted', 'pending', 'adviser_endorsed', 'panel_review', 'recommended'):
        reasons.append('This application has already been submitted and is in the approval workflow.')
    elif status == 'approved':
        reasons.append('This application is already approved.')
    elif status in ('rejected', 'revision_required'):
        reasons.append(
            'A revision attempt is required before resubmitting. '
            + (app.decision_reason or '').strip()
        )
    gate = stage_gate(app)
    if not gate['satisfied']:
        reasons.append(gate['message'])
    if not (app.research_title or '').strip():
        reasons.append('Research title is required.')
    if not (app.lead_researcher or '').strip():
        reasons.append('Lead researcher is required.')
    if len(app.proponents or []) < 3:
        reasons.append('At least three research proponents are required.')
    if not (app.department or '').strip():
        reasons.append('Department is required.')
    if not (app.datetime_defense or '').strip():
        reasons.append('Proposed defense schedule is required.')
    if not (app.place_defense or '').strip():
        reasons.append('Venue or meeting link is required.')

    confirmations = panel_confirmations(app)
    if confirmations['count'] == 0:
        reasons.append('A panel has not been assigned for this application yet.')
    elif not confirmations['all_accepted']:
        if confirmations['pending']:
            reasons.append('Waiting for panel confirmation: ' + ', '.join(confirmations['pending']) + '.')
        if confirmations['declined']:
            reasons.append('Declined: ' + ', '.join(confirmations['declined']) + '. The Department Head must replace them.')
    reasons.extend(_ensure_panel_registration_for_assignments(list(active_assignments(app))))
    return reasons

def refresh_panel_lock(app):
    readiness = panel_readiness(app)
    should_lock = readiness['all_accepted'] and app.status == 'draft'
    if app.panel_locked != should_lock:
        app.panel_locked = should_lock
        app.save(update_fields=['panel_locked'])
    return app.panel_locked


# ---------------------------------------------------------------------------
# Panel assignment / response
# ---------------------------------------------------------------------------
def notify(user, title, message, category='workflow', link='', metadata=None):
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    return Notification.objects.create(
        recipient=user, title=title, message=message, category=category,
        link=link, metadata=metadata or {},
    )


def notify_department_heads(department, title, message, link='', metadata=None):
    heads = UserAccount.objects.filter(is_active=True, department=(department or '').strip().casefold())
    if not heads.exists():
        heads = UserAccount.objects.filter(is_active=True, is_department_head=True,
                                           department__iexact=(department or '').strip())
    for head in heads:
        if is_department_head(head):
            notify(head, title, message, 'panel_assignment', link, metadata)


@transaction.atomic
def assign_panelist(app, faculty, position, actor, replace_assignment=None, correction=False):
    """Assign/replace a panelist. Caller must already have checked authorization."""
    if app.status == 'approved':
        raise WorkflowError('Panel assignments are fixed after final approval.', 'locked')
    if not faculty:
        raise WorkflowError('A valid faculty member is required.', 'invalid')
    ok, msg = _panel_registration_ok_for_faculty(faculty)
    if not ok:
        raise WorkflowError(msg, 'panel_registration_required')
    if position not in {choice for choice, _ in PanelAssignment.POSITION_CHOICES}:
        raise WorkflowError('Invalid panel position.', 'invalid')
    if app.panel_locked and not correction:
        raise WorkflowError(
            'The panel is locked because all assigned panelists accepted. '
            'Use the Department Head correction action before changing it.',
            'locked',
        )
    if position == 'adviser':
        raise WorkflowError('Adviser nominations use the existing adviser field and review flow.', 'invalid')

    old = None
    if replace_assignment is not None:
        old = PanelAssignment.objects.filter(
            assignmentID=replace_assignment, application=app,
            attempt=app.current_attempt, is_active=True,
        ).first()
        if not old:
            raise WorkflowError('The assignment to replace was not found.', 'invalid')
        if old.position == 'adviser':
            raise WorkflowError('Adviser assignments cannot be replaced here.', 'invalid')

    existing = active_assignments(app)
    considered = existing.exclude(assignmentID=old.assignmentID) if old else existing
    slot = 0
    if position == 'extra':
        slot = max([a.slot for a in considered if a.position == 'extra'] or [0]) + 1
    if considered.filter(position=position, panelist=faculty).exists():
        raise WorkflowError('That faculty member is already assigned to this position.', 'duplicate')
    if position != 'extra' and considered.filter(position=position).exclude(position='adviser').exists():
        raise WorkflowError('That panel position is already filled.', 'duplicate')
    if faculty.facultyID in {a.panelist_id for a in considered}:
        raise WorkflowError('Panelists must be distinct.', 'duplicate')

    changed_after_endorsement = bool(app.adviser_endorsed_at or is_endorsed_for_attempt(app) or app.status in ('adviser_endorsed', 'panel_review', 'recommended'))
    assignment = PanelAssignment.objects.create(
        application=app, panelist=faculty, position=position, slot=slot,
        attempt=app.current_attempt, assigned_by=actor,
        is_correction=bool(correction), response='pending',
    )
    if old:
        old.is_active = False
        old.superseded_by = assignment
        old.save(update_fields=['is_active', 'superseded_by', 'updated_at'])

    app.panel_locked = False
    app.save(update_fields=['panel_locked'])
    if changed_after_endorsement and not correction:
        # Panel changed after endorsement: invalidate endorsement and require renewed endorsement + panel review.
        _invalidate_endorsement_for_reselection(app, actor=actor, reason='Panel composition changed after endorsement; renewed Adviser endorsement and panel review are required.')
    log_audit(
        actor,
        'application.panel_correction' if correction else 'application.panel_assignment',
        target=app,
        summary=f'Assigned {faculty.name} as {assignment.get_position_display()}.',
        metadata={
            'assignment_id': assignment.assignmentID,
            'replaced_assignment_id': getattr(old, 'assignmentID', None),
            'correction': bool(correction), 'attempt': app.current_attempt,
            'endorsement_invalidated': bool(changed_after_endorsement and not correction),
        },
    )
    link_user = faculty.user
    if link_user and getattr(link_user, 'is_active', False):
        notify(
            link_user, 'Defense panel assignment',
            f'You were assigned as {assignment.get_position_display()} for '
            f'{app.research_title or "a defense application"}. Please accept or decline.',
            'panel_assignment', '/panel',
            {'assignment_id': assignment.assignmentID, 'application_id': app.applicationID},
        )
    if changed_after_endorsement and not correction and app.adviser and getattr(app.adviser, 'user', None):
        notify(app.adviser.user, 'Panel changed - endorsement required again',
               f'Panel composition changed for {app.research_title or "a defense application"}. Renew Adviser endorsement before panel review continues.',
               'workflow', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    return assignment


@transaction.atomic
def remove_panelist(app, assignment_id, actor, correction=False):
    if app.status == 'approved':
        raise WorkflowError('Panel assignments are fixed after final approval.', 'locked')
    if app.panel_locked and not correction:
        raise WorkflowError('The panel is locked; use the Department Head correction action.', 'locked')
    assignment = PanelAssignment.objects.filter(
        assignmentID=assignment_id, application=app,
        attempt=app.current_attempt, is_active=True,
    ).first()
    if not assignment:
        raise WorkflowError('Assignment not found.', 'invalid')
    if assignment.position == 'adviser':
        raise WorkflowError('Adviser assignments cannot be removed here.', 'invalid')
    changed_after_endorsement = bool(app.adviser_endorsed_at or is_endorsed_for_attempt(app) or app.status in ('adviser_endorsed', 'panel_review', 'recommended'))
    assignment.is_active = False
    assignment.save(update_fields=['is_active', 'updated_at'])
    app.panel_locked = False
    app.save(update_fields=['panel_locked'])
    if changed_after_endorsement and not correction:
        _invalidate_endorsement_for_reselection(app, actor=actor, reason='Panel composition changed after endorsement; renewed Adviser endorsement and panel review are required.')
    log_audit(actor, 'application.panel_removed', target=app,
              summary=f'Removed {assignment.panelist} from the panel.',
              metadata={'assignment_id': assignment_id, 'correction': bool(correction), 'endorsement_invalidated': bool(changed_after_endorsement and not correction)},
              )
    return assignment


@transaction.atomic
def unlock_panel_for_correction(app, actor):
    if app.status in ('submitted', 'pending', 'approved'):
        raise WorkflowError('Corrections are only available before submission.', 'locked')
    app.panel_locked = False
    data = dict(app.form_data or {})
    data['panel_corrections'] = int(data.get('panel_corrections') or 0) + 1
    app.form_data = data
    app.save(update_fields=['panel_locked', 'form_data'])
    log_audit(actor, 'application.panel_correction_unlock', target=app,
              summary='Department Head unlocked the panel for correction before submission.',
              metadata={'corrections': data['panel_corrections']},
              )
    return app


def _clone_active_assignments_to_attempt(app, new_attempt):
    """Clone active assignments into a new attempt so old attempt history is preserved."""
    current = list(PanelAssignment.objects.filter(application=app, attempt=app.current_attempt, is_active=True).order_by('assignmentID'))
    # deactivate old-attempt rows (history preserved)
    PanelAssignment.objects.filter(application=app, attempt=app.current_attempt, is_active=True).update(is_active=False, replaced_at=timezone.now())
    clones = []
    for a in current:
        clones.append(PanelAssignment(
            application=app, panelist_id=a.panelist_id, position=a.position, slot=a.slot,
            attempt=new_attempt, assigned_by_id=a.assigned_by_id,
            response=a.response, response_reason=a.response_reason, responded_at=a.responded_at,
            is_correction=a.is_correction, is_active=True,
        ))
    if clones:
        PanelAssignment.objects.bulk_create(clones)
    return clones


def _invalidate_endorsement_for_reselection(app, actor=None, reason=''):
    """Invalidate prior endorsement/reviews for current attempt when panel changes.

    Preserves all previous decisions/signatures by moving to a new attempt and
    cloning assignments; old attempt retains PanelApproval/DefenseApprovalRecord history.
    """
    latest = DefenseEndorsement.objects.filter(application=app).order_by('-created_at', '-endorsementID').first()
    if latest and latest.endorsed:
        latest.endorsed = False
        latest.comments = ((latest.comments or '') + f"\n[Invalidated] {reason}").strip()
        latest.decided_at = timezone.now()
        latest.save(update_fields=['endorsed', 'comments', 'decided_at'])

    # Draft/setup case: no submitted workflow yet; clear stale endorsement only.
    if app.status == 'draft' and not app.submitted_at:
        app.adviser_endorsed_at = None
        app.adviser_endorsed_by = None
        app.panel_review_completed_at = None
        app.dh_recommended_at = None
        app.dh_recommended_by = None
        app.dean_approved_at = None
        app.dean_approved_by = None
        app.approved_at = None
        app.decision_reason = ''
        app.panel_locked = False
        app.save(update_fields=[
            'adviser_endorsed_at','adviser_endorsed_by','panel_review_completed_at',
            'dh_recommended_at','dh_recommended_by','dean_approved_at','dean_approved_by',
            'approved_at','decision_reason','panel_locked',
        ])
        log_audit(actor, 'application.endorsement_invalidated', target=app,
                  summary='Draft endorsement invalidated due to panel change.',
                  metadata={'attempt': app.current_attempt, 'reason': reason, 'draft': True})
        return

    DefenseApprovalRecord.objects.create(
        application=app,
        actor=actor if getattr(actor, 'is_authenticated', False) else None,
        role=get_account_type(actor) or '',
        action='adviser_returned',
        attempt=app.current_attempt,
        comments=reason or 'Panel changed; renewed adviser endorsement required.',
    )
    # Move to a new attempt so previous PanelApproval signatures/decisions remain as history.
    old_attempt = app.current_attempt
    app.current_attempt = old_attempt + 1
    _clone_active_assignments_to_attempt_keeping_source_attempt(app, old_attempt, app.current_attempt)

    app.adviser_endorsed_at = None
    app.adviser_endorsed_by = None
    app.panel_review_completed_at = None
    app.dh_recommended_at = None
    app.dh_recommended_by = None
    app.dean_approved_at = None
    app.dean_approved_by = None
    # Return to Adviser for renewed endorsement. Keep as submitted (not draft) if it was already submitted.
    app.status = 'submitted'
    app.panel_locked = False
    app.approved_at = None
    app.decision_reason = reason or 'Panel changed. Renewed Adviser endorsement and panel review are required.'
    app.submitted_at = app.submitted_at or timezone.now()
    app.save(update_fields=[
        'current_attempt', 'adviser_endorsed_at', 'adviser_endorsed_by', 'panel_review_completed_at',
        'dh_recommended_at', 'dh_recommended_by', 'dean_approved_at', 'dean_approved_by',
        'status', 'panel_locked', 'submitted_at', 'approved_at', 'decision_reason',
    ])
    log_audit(actor, 'application.endorsement_invalidated', target=app,
              summary='Endorsement invalidated due to panel change/decline; new review attempt created.',
              metadata={'previous_attempt': old_attempt, 'attempt': app.current_attempt, 'reason': reason})
    if app.adviser and getattr(app.adviser, 'user', None):
        notify(app.adviser.user, 'Renewed endorsement required',
               f'Panel changed for {app.research_title or "a defense application"}. Please review and endorse again.',
               'workflow', '/panel', {'application_id': app.applicationID, 'attempt': app.current_attempt})


def _clone_active_assignments_to_attempt_keeping_source_attempt(app, source_attempt, new_attempt):
    """Clone active assignments from source attempt into new attempt; mark source rows inactive."""
    current = list(PanelAssignment.objects.filter(application=app, attempt=source_attempt, is_active=True).order_by('assignmentID'))
    PanelAssignment.objects.filter(application=app, attempt=source_attempt, is_active=True).update(is_active=False)
    clones = []
    for a in current:
        clones.append(PanelAssignment(
            application=app, panelist_id=a.panelist_id, position=a.position, slot=a.slot,
            attempt=new_attempt, assigned_by_id=a.assigned_by_id,
            response=a.response, response_reason=a.response_reason, responded_at=a.responded_at,
            is_correction=a.is_correction, is_active=True,
        ))
    if clones:
        PanelAssignment.objects.bulk_create(clones)


@transaction.atomic
def respond_to_assignment(assignment, user, accept, reason=''):
    """A panelist accepts or declines their own assignment."""
    if not assignment or not assignment.is_active:
        raise WorkflowError('This assignment is no longer active.', 'invalid')
    if assignment.response != 'pending':
        raise WorkflowError('You have already responded to this assignment.', 'invalid')
    faculty = get_faculty_profile(user)
    panelist = getattr(assignment, 'panelist', None)
    panelist_user_id = getattr(panelist, 'user_id', None)
    is_assigned_user = panelist_user_id == getattr(user, 'userID', None)
    if not is_assigned_user and not faculty and panelist and not panelist_user_id:
        user_name = f'{getattr(user, "first_name", "") or ""} {getattr(user, "last_name", "") or ""}'.strip()
        if user_name and (panelist.name or '').strip().casefold() == user_name.casefold():
            is_assigned_user = True
    if not is_assigned_user and faculty and panelist and not panelist_user_id:
        if (panelist.name or '').strip().casefold() == (faculty.name or '').strip().casefold():
            is_assigned_user = True
    if not is_assigned_user and (not faculty or assignment.panelist_id != faculty.facultyID):
        raise WorkflowError('Only the assigned panelist may respond to this invitation.', 'forbidden')
    if not faculty and panelist:
        faculty = panelist
    app = assignment.application
    if app.status == 'approved':
        raise WorkflowError('The assignment is closed for this review attempt.', 'locked')
    if not accept and not (reason or '').strip():
        raise WorkflowError('A reason is required when declining an assignment.', 'reason_required')
    # Panel must be registered/approved before participating.
    if faculty and faculty.user_id:
        ensure_panel_registration_approved(faculty.user)

    assignment.response = 'accepted' if accept else 'declined'
    assignment.response_reason = '' if accept else reason.strip()
    assignment.responded_at = timezone.now()
    assignment.save(update_fields=['response', 'response_reason', 'responded_at', 'updated_at'])

    if accept:
        # Block acceptance when this panelist is already in a confirmed overlapping schedule.
        for sched in DefenseSchedule.objects.filter(application=app, attempt=app.current_attempt, is_active=True, status='confirmed'):
            if assignment.panelist_id not in schedule_faculty_ids(sched):
                continue
            rows = DefenseSchedule.objects.filter(is_active=True, status='confirmed').exclude(application=app).select_related('application')
            for row in rows:
                if not row.defense_date or not row.start_time or not row.end_time:
                    continue
                if row.defense_date != sched.defense_date:
                    continue
                if not (sched.start_time < row.end_time and sched.end_time > row.start_time):
                    continue
                if assignment.panelist_id in schedule_faculty_ids(row):
                    assignment.response = 'pending'
                    assignment.response_reason = ''
                    assignment.responded_at = None
                    assignment.save(update_fields=['response', 'response_reason', 'responded_at', 'updated_at'])
                    raise WorkflowError('Cannot accept invitation due to a confirmed schedule conflict.', 'conflict')

    if not accept:
        # Decline requires reselection; preserve history and invalidate prior endorsement/approvals flow.
        if app.adviser_endorsed_at or is_endorsed_for_attempt(app) or app.status in ('submitted', 'pending', 'adviser_endorsed', 'panel_review', 'recommended'):
            _invalidate_endorsement_for_reselection(app, actor=user, reason=f'Panelist declined: {faculty.name}. {assignment.response_reason}')
        else:
            app.panel_locked = False
            app.status = 'draft'
            app.decision_reason = f'Panelist declined: {faculty.name}. Replacement is required.'
            app.save(update_fields=['panel_locked', 'status', 'decision_reason'])

    refresh_panel_lock(app)
    sync_nomination_approval_from_invitations(getattr(app, 'nomination', None))
    log_audit(
        user, 'application.panel_response', target=app,
        summary=f'{faculty.name} {assignment.response} the panel assignment.',
        metadata={'assignment_id': assignment.assignmentID, 'response': assignment.response, 'reason': assignment.response_reason},
    )
    notify_department_heads(
        app.department, 'Panel invitation response',
        f'{faculty.name} {assignment.response} an invitation for {app.research_title or "a defense"}.'
        + (f' Reason: {assignment.response_reason}' if assignment.response_reason else ''),
        f'/department-head/panels/{app.applicationID}',
        {'application_id': app.applicationID, 'assignment_id': assignment.assignmentID},
    )
    if is_group_member(app.user, app):
        notify(app.user, 'Panel invitation response',
               f'{faculty.name} {assignment.response} an invitation for {app.research_title or "a defense"}.'
               + (f' Reason: {assignment.response_reason}' if assignment.response_reason else ''),
               'panel_response', f'/user/defense-application/{stage_of(app)}',
               {'application_id': app.applicationID})
    if not accept and app.adviser and getattr(app.adviser, 'user', None):
        notify(app.adviser.user, 'Panel changed - endorsement required again',
               f'A panel member declined for {app.research_title or "a defense"}. Replace the panelist and renew Adviser endorsement before panel review continues.',
               'workflow', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    return assignment


# ---------------------------------------------------------------------------
# Signature + panel approval
# ---------------------------------------------------------------------------
def _safe_signature_name(faculty, app):
    return f'{app.applicationID}_{faculty.facultyID}_{uuid.uuid4().hex[:12]}'


def save_signature(file_obj, faculty, app):
    if not file_obj:
        raise WorkflowError('Choose a signature image to attach.', 'signature_required')
    content_type = (getattr(file_obj, 'content_type', '') or '').lower()
    name = (getattr(file_obj, 'name', '') or '').lower()
    allowed = ('image/png', 'image/jpeg', 'image/jpg', 'image/gif', 'image/webp')
    if content_type and content_type not in allowed:
        raise WorkflowError('Signature must be a PNG, JPG, GIF or WEBP image.', 'invalid')
    if name and not name.endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
        raise WorkflowError('Signature file must be an image.', 'invalid')
    if getattr(file_obj, 'size', 0) > 5 * 1024 * 1024:
        raise WorkflowError('Signature image must be 5 MB or smaller.', 'invalid')
    ext = os.path.splitext(getattr(file_obj, 'name', '') or '')[1].lower() or '.png'
    if ext not in ('.png', '.jpg', '.jpeg', '.gif', '.webp'):
        ext = '.png'
    from django.core.files.base import ContentFile
    return ContentFile(file_obj.read(), name=f'{_safe_signature_name(faculty, app)}{ext}')


@transaction.atomic
def attach_signature(app, user, file_obj):
    """Attach the signed image to *this* panelist's approval for *this* app."""
    faculty = get_faculty_profile(user)
    assignment = active_assignment_for_panelist(app, faculty)
    if not assignment:
        assignment = active_assignments(app).filter(panelist__user=user).first()
    if not assignment:
        user_name = f'{getattr(user, "first_name", "") or ""} {getattr(user, "last_name", "") or ""}'.strip()
        names = [n for n in {(faculty.name or '').strip() if faculty else '', user_name} if n]
        for name in names:
            assignment = active_assignments(app).filter(panelist__user__isnull=True, panelist__name__iexact=name).first()
            if assignment:
                break
    if not faculty and assignment and assignment.panelist:
        faculty = assignment.panelist
    if not assignment or assignment.response != 'accepted':
        raise WorkflowError('Only an assigned panelist who accepted may attach a signature.', 'forbidden')
    if app.status not in ('submitted', 'pending', 'panel_review'):
        raise WorkflowError('Signatures may only be attached during panel review.', 'locked')
    content = save_signature(file_obj, faculty, app)
    approval, _ = PanelApproval.objects.get_or_create(
        application=app, panelist=faculty, attempt=app.current_attempt,
        defaults={'assignment': assignment, 'reviewer': user, 'status': 'pending'},
    )
    if approval.status in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('This decision is already recorded; it cannot be changed.', 'locked')
    approval.signature.save(content.name, content, save=True)
    return approval


def other_reviewers_complete(app):
    """Adviser/chair reviews and absence of any rejection in this attempt."""
    reviews = list(panel_reviews(app))
    by_reviewer = {}
    for review in reviews:
        if review.reviewer_id and review.status:
            by_reviewer.setdefault(review.reviewer_id, review.status)
    for review in reviews:
        if review.status in ('rejected', 'revision_required'):
            return False, f'{review.reviewer.name if review.reviewer else "A reviewer"} requested changes.'
    for faculty_id in (app.adviser_id, app.panel_chair_id):
        if faculty_id and by_reviewer.get(faculty_id) != 'approved':
            faculty = Faculty.objects.filter(facultyID=faculty_id).first()
            return False, f'Waiting for {faculty.name if faculty else "a reviewer"} to approve.'
    return True, ''


def _can_act_as_adviser_for_app(user, app):
    faculty = get_faculty_profile(user)
    if faculty and app.adviser_id == faculty.facultyID:
        return True
    nom = getattr(app, 'nomination', None)
    return bool(nom and is_nomination_adviser(user, nom))


@transaction.atomic
def adviser_endorse_application(app, actor, endorsed=True, comments=''):
    if not _can_act_as_adviser_for_app(actor, app):
        raise WorkflowError('Only the assigned Adviser can endorse this application.', 'forbidden')
    if app.status not in ('submitted', 'pending'):
        raise WorkflowError('Application must be submitted before Adviser endorsement.', 'invalid')
    if not endorsed and not (comments or '').strip():
        raise WorkflowError('A reason is required when returning an application.', 'reason_required')
    confirmations = panel_confirmations(app)
    reg_reasons = _ensure_panel_registration_for_assignments(list(active_assignments(app)))
    if not confirmations['all_accepted']:
        raise WorkflowError('All assigned panelists (including adviser) must accept before endorsement.', 'blocked')
    if reg_reasons:
        raise WorkflowError(' '.join(reg_reasons), 'panel_registration_required')
    endorsement, _ = DefenseEndorsement.objects.get_or_create(application=app, defaults={'adviser': app.adviser})
    endorsement.adviser = app.adviser
    endorsement.reviewer = actor
    endorsement.endorsed = bool(endorsed)
    endorsement.comments = comments or ''
    endorsement.decided_at = timezone.now()
    endorsement.save()
    DefenseApprovalRecord.objects.create(
        application=app, actor=actor, role=get_account_type(actor) or 'panel', attempt=app.current_attempt,
        action='adviser_endorsed' if endorsed else 'adviser_returned',
        comments=comments or '',
    )
    if endorsed:
        app.status = 'panel_review'
        app.adviser_endorsed_at = timezone.now()
        app.adviser_endorsed_by = actor
        app.decision_reason = ''
    else:
        app.status = 'revision_required'
        app.decision_reason = comments or 'Returned by Adviser.'
        app.adviser_endorsed_at = None
        app.adviser_endorsed_by = None
    app.save(update_fields=['status','adviser_endorsed_at','adviser_endorsed_by','decision_reason'])
    log_audit(actor, 'application.adviser_endorsed' if endorsed else 'application.adviser_returned', target=app,
              summary=f'Adviser {"endorsed" if endorsed else "returned"} application.', metadata={'attempt': app.current_attempt})
    notify(app.user, 'Adviser endorsement decision',
           f'Your {stage_of(app)} defense application was {"endorsed by the Adviser" if endorsed else "returned by the Adviser"}.' + (f' Reason: {comments}' if comments else ''),
           'workflow', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    for a in active_assignments(app, include_adviser=False):
        if a.panelist and a.panelist.user_id:
            notify(a.panelist.user, 'Application ready for panel review' if endorsed else 'Application returned by Adviser',
                   f'{app.research_title or "A defense application"} {"is ready for your review/signature." if endorsed else "was returned by the Adviser."}',
                   'workflow', '/panel', {'application_id': app.applicationID})
    return app


@transaction.atomic
def record_panel_decision(app, user, decision, comments='', reason='', file_obj=None):
    """Panel member review/approval with required signature for approval."""
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid decision.', 'invalid')
    if app.status != 'panel_review':
        raise WorkflowError('This application is not awaiting panel review. Adviser endorsement and workflow order are required.', 'locked')
    if not is_endorsed_for_attempt(app):
        raise WorkflowError('Adviser endorsement is required before panel review.', 'blocked')
    faculty = get_faculty_profile(user)
    assignment = active_assignment_for_panelist(app, faculty)
    if not assignment:
        assignment = active_assignments(app).filter(panelist__user=user).first()
    if not assignment:
        user_name = f'{getattr(user, "first_name", "") or ""} {getattr(user, "last_name", "") or ""}'.strip()
        names = [n for n in {(faculty.name or '').strip() if faculty else '', user_name} if n]
        for name in names:
            assignment = active_assignments(app).filter(panelist__user__isnull=True, panelist__name__iexact=name).first()
            if assignment:
                break
    if not faculty and assignment and assignment.panelist:
        faculty = assignment.panelist
    if not assignment or assignment.response != 'accepted' or assignment.position == 'adviser':
        raise WorkflowError('Only an assigned non-adviser panelist who accepted may record this review.', 'forbidden')
    if faculty and faculty.user_id:
        ensure_panel_registration_approved(faculty.user)

    approval, _ = PanelApproval.objects.get_or_create(
        application=app, panelist=faculty, attempt=app.current_attempt,
        defaults={'assignment': assignment, 'reviewer': user, 'status': 'pending'},
    )
    if approval.status in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('You have already recorded a decision for this attempt.', 'locked')

    if decision == 'approved':
        if file_obj is not None:
            content = save_signature(file_obj, faculty, app)
            approval.signature.save(content.name, content, save=False)
        if not approval.signature:
            raise WorkflowError('A signature is required before you can approve.', 'signature_required')
    elif not (reason or comments or '').strip():
        raise WorkflowError('A reason is required for rejection or revision.', 'reason_required')

    approval.status = decision
    approval.comments = comments or ''
    approval.reason = reason or ''
    approval.reviewer = user
    approval.assignment = assignment
    approval.decided_at = timezone.now()
    approval.save()
    record_application_review(app, decision, user, comments or reason or '')

    panel = list(active_assignments(app, include_adviser=False))
    panel_ids = {a.panelist_id for a in panel if a.panelist_id}
    decisions = {
        p.panelist_id: p.status
        for p in PanelApproval.objects.filter(
            application=app, attempt=app.current_attempt,
            panelist_id__in=panel_ids,
        )
    }
    rejected = any(status in ('rejected', 'revision_required') for status in decisions.values())
    if rejected:
        app.status = 'revision_required'
        app.decision_reason = (reason or comments or 'A panel member requested revision/rejected.').strip()
        app.panel_review_completed_at = None
    elif panel_ids and all(decisions.get(pid) == 'approved' for pid in panel_ids):
        app.status = 'panel_review'
        app.panel_review_completed_at = timezone.now()
        app.decision_reason = 'All panel members approved. Awaiting Department Head recommendation.'
        notify_department_heads(app.department, 'Application ready for DH recommendation',
                                f'{app.research_title or "A defense application"} has all panel approvals and awaits Department Head recommendation.',
                                f'/department-head/applications/{app.applicationID}', {'application_id': app.applicationID})
    else:
        app.status = 'panel_review'
        app.decision_reason = ''
    app.save(update_fields=['status','decision_reason','panel_review_completed_at'])
    log_audit(user, 'application.panel_decision', target=app,
              summary=f'{faculty.name} {decision} the submitted application.',
              metadata={'approval_id': approval.approvalID, 'decision': decision, 'signature_attached': bool(approval.signature), 'attempt': app.current_attempt, 'application_status': app.status})
    notify(app.user, 'Defense panel review update',
           f'{faculty.name} {decision} {app.research_title or "your defense application"}.' + (f' Reason: {reason or comments}' if (reason or comments) else ''),
           'application_decision', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    return approval, app


@transaction.atomic
def department_head_recommend_application(app, actor, approved=True, comments=''):
    if not can_manage_department(actor, app.department):
        raise WorkflowError('You cannot recommend applications outside your department scope.', 'forbidden')
    if app.status != 'panel_review' or not app.panel_review_completed_at:
        raise WorkflowError('Department Head recommendation requires completed panel approvals.', 'invalid')
    if not approved and not (comments or '').strip():
        raise WorkflowError('A reason is required when returning an application.', 'reason_required')
    DefenseApprovalRecord.objects.create(
        application=app, actor=actor, role='department_head', attempt=app.current_attempt,
        action='dh_recommended' if approved else 'dh_returned', comments=comments or '',
    )
    if approved:
        app.status = 'recommended'
        app.dh_recommended_at = timezone.now()
        app.dh_recommended_by = actor
        app.decision_reason = ''
    else:
        app.status = 'revision_required'
        app.decision_reason = comments or 'Returned by Department Head.'
        app.dh_recommended_at = None
        app.dh_recommended_by = None
    app.save(update_fields=['status','dh_recommended_at','dh_recommended_by','decision_reason'])
    log_audit(actor, 'application.dh_recommended' if approved else 'application.dh_returned', target=app,
              summary=f'Department Head {"recommended" if approved else "returned"} application.', metadata={'attempt': app.current_attempt})
    notify(app.user, 'Department Head recommendation',
           f'Your {stage_of(app)} defense application was {"recommended by the Department Head" if approved else "returned by the Department Head"}.' + (f' Reason: {comments}' if comments else ''),
           'workflow', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    for dean in UserAccount.objects.filter(is_active=True):
        if is_dean(dean):
            notify(dean, 'Application awaiting final approval',
                   f'{app.research_title or "A defense application"} is awaiting Dean final approval.',
                   'workflow', '/admin', {'application_id': app.applicationID})
    return app


@transaction.atomic
def dean_final_approve_application(app, actor, approved=True, comments='', signature_file=None):
    if not is_dean(actor) and not is_superadmin(actor):
        raise WorkflowError('Only the Dean can record final approval.', 'forbidden')
    if app.status != 'recommended' or not app.dh_recommended_at:
        raise WorkflowError('Dean final approval requires Department Head recommendation.', 'invalid')
    if not approved and not (comments or '').strip():
        raise WorkflowError('A reason is required when returning an application.', 'reason_required')
    rec = DefenseApprovalRecord.objects.create(
        application=app, actor=actor, role='dean' if is_dean(actor) else 'superadmin', attempt=app.current_attempt,
        action='dean_approved' if approved else 'dean_returned', comments=comments or '',
    )
    if signature_file is not None:
        rec.signature = signature_file
        rec.save(update_fields=['signature'])
    if approved:
        app.status = 'approved'
        app.approved_at = timezone.now()
        app.dean_approved_at = timezone.now()
        app.dean_approved_by = actor
        app.decision_reason = ''
        if signature_file is not None:
            app.final_approval_signature = signature_file
    else:
        app.status = 'revision_required'
        app.decision_reason = comments or 'Returned by Dean.'
        app.dean_approved_at = None
        app.dean_approved_by = None
    app.save(update_fields=['status','approved_at','dean_approved_at','dean_approved_by','decision_reason','final_approval_signature'])
    log_audit(actor, 'application.dean_approved' if approved else 'application.dean_returned', target=app,
              summary=f'Dean {"gave final approval" if approved else "returned"} application.', metadata={'attempt': app.current_attempt})
    notify(app.user, 'Dean final decision',
           f'Your {stage_of(app)} defense application received Dean final {"approval" if approved else "return"}.' + (f' Reason: {comments}' if comments else ''),
           'workflow', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    notify_department_heads(app.department, 'Dean final decision',
                           f'{app.research_title or "A defense application"} received Dean final {"approval" if approved else "return"}.',
                           f'/department-head/applications/{app.applicationID}', {'application_id': app.applicationID})
    return app


def panel_reviews(app):
    """Legacy reviews belonging to the current submission attempt only."""
    from .services import get_application_reviews
    reviews = get_application_reviews(app)
    if app.submitted_at:
        reviews = reviews.filter(reviewed_at__gte=app.submitted_at)
    return reviews


@transaction.atomic
def revise_application(app, actor):
    """Create a new review attempt after rejection/revision, preserving history."""
    if app.status not in ('rejected', 'revision_required'):
        raise WorkflowError('Only a rejected application can be revised.', 'invalid')
    app.status = 'draft'
    app.current_attempt += 1
    app.submitted_at = None
    app.approved_at = None
    app.decision_reason = ''
    app.panel_locked = False
    app.adviser_endorsed_at = None
    app.adviser_endorsed_by = None
    app.panel_review_completed_at = None
    app.dh_recommended_at = None
    app.dh_recommended_by = None
    app.dean_approved_at = None
    app.dean_approved_by = None
    app.save(update_fields=[
        'status', 'current_attempt', 'submitted_at', 'approved_at',
        'decision_reason', 'panel_locked',
        'adviser_endorsed_at', 'adviser_endorsed_by', 'panel_review_completed_at',
        'dh_recommended_at', 'dh_recommended_by', 'dean_approved_at', 'dean_approved_by',
    ])
    app.panel_assignments.filter(attempt__lt=app.current_attempt, is_active=True).update(is_active=False)
    log_audit(actor, 'application.revised', target=app,
              summary=f'Started review attempt {app.current_attempt}.',
              metadata={'attempt': app.current_attempt},
              )
    return app


# ---------------------------------------------------------------------------
# Scheduling and conflicts
# ---------------------------------------------------------------------------
def schedule_faculty_ids(schedule):
    app = schedule.application
    ids = set(app.panel_assignments.filter(
        attempt=schedule.attempt, is_active=True,
    ).exclude(position='adviser').values_list('panelist_id', flat=True))
    ids.update([
        app.adviser_id, app.panel_chair_id, app.panel1_id,
        app.panel2_id, app.panel3_id,
    ])
    return {pk for pk in ids if pk}


def parse_schedule_date(value):
    if isinstance(value, date) and not isinstance(value, bool):
        return value
    return date.fromisoformat(str(value))


def parse_schedule_time(value):
    if isinstance(value, time):
        return value
    text = str(value)
    if len(text) == 5:
        text += ':00'
    return time.fromisoformat(text)


def find_schedule_conflicts(app, defense_date, start_time, end_time, exclude_schedule_id=None):
    """Confirmed defenses of assigned panelists overlapping the given range.

    Back-to-back times (end == start) are deliberately not conflicts.
    """
    d = parse_schedule_date(defense_date)
    start = parse_schedule_time(start_time)
    end = parse_schedule_time(end_time)
    if end <= start:
        raise WorkflowError('End time must be after start time.', 'invalid')

    faculty_ids = schedule_faculty_ids_for_application(app)
    if not faculty_ids:
        return []

    queryset = DefenseSchedule.objects.filter(
        status='confirmed', is_active=True, defense_date=d,
        start_time__lt=end, end_time__gt=start,
    ).exclude(application=app).select_related('application', 'created_by')
    if exclude_schedule_id:
        queryset = queryset.exclude(scheduleID=exclude_schedule_id)

    names = dict(Faculty.objects.filter(facultyID__in=faculty_ids).values_list('facultyID', 'name'))
    conflicts = []
    seen = set()
    for other in queryset:
        overlap_ids = faculty_ids & schedule_faculty_ids(other)
        if not overlap_ids:
            continue
        key = (other.scheduleID,)
        if key in seen:
            continue
        seen.add(key)
        conflicts.append({
            'schedule_id': other.scheduleID,
            'application_id': other.application_id,
            'stage': other.stage or stage_of(other.application),
            'stage_label': STAGE_LABELS.get(other.stage or stage_of(other.application), other.stage),
            'research_title': other.application.research_title or '',
            'lead_researcher': other.application.lead_researcher or '',
            'group': other.application.lead_researcher or other.application.research_title or f'Group {other.application_id}',
            'date': other.defense_date.isoformat(),
            'start_time': other.start_time.strftime('%H:%M'),
            'end_time': other.end_time.strftime('%H:%M'),
            'venue_or_link': other.venue_or_link,
            'status': other.status,
            'conflicting_panelists': [names.get(pk, str(pk)) for pk in sorted(overlap_ids)],
        })
    return conflicts


def schedule_faculty_ids_for_application(app):
    ids = set(app.panel_assignments.filter(
        attempt=app.current_attempt, is_active=True,
    ).exclude(position='adviser').values_list('panelist_id', flat=True))
    ids.update([app.adviser_id, app.panel_chair_id, app.panel1_id, app.panel2_id, app.panel3_id])
    return {pk for pk in ids if pk}


def serialize_schedule(schedule, conflicts=None):
    app = schedule.application
    panelist_names = [
        a.panelist.name for a in app.panel_assignments.filter(
            attempt=schedule.attempt, is_active=True,
        ).exclude(position='adviser').select_related('panelist') if a.panelist
    ]
    if not panelist_names:
        for field in ('panel_chair', 'panel1', 'panel2', 'panel3'):
            faculty = getattr(app, field, None)
            if faculty:
                panelist_names.append(faculty.name)
    return {
        'schedule_id': schedule.scheduleID,
        'application_id': schedule.application_id,
        'stage': schedule.stage or stage_of(app),
        'stage_label': STAGE_LABELS.get(schedule.stage or stage_of(app), schedule.stage),
        'research_title': app.research_title or '',
        'lead_researcher': app.lead_researcher or '',
        'group': app.lead_researcher or app.research_title or f'Group {app.application_id}',
        'department': app.department or '',
        'panelists': panelist_names,
        'adviser': app.adviser.name if app.adviser else '',
        'date': schedule.defense_date.isoformat(),
        'start_time': schedule.start_time.strftime('%H:%M'),
        'end_time': schedule.end_time.strftime('%H:%M'),
        'venue_or_link': schedule.venue_or_link,
        'status': schedule.status,
        'attempt': schedule.attempt,
        'conflicts': conflicts or [],
    }


def panelist_schedules(user):
    faculty = get_faculty_profile(user)
    if not faculty:
        return []
    app_ids = set(ApplicationDefense.objects.filter(
        Q(panel_assignments__panelist=faculty, panel_assignments__is_active=True)
        | Q(adviser=faculty) | Q(panel_chair=faculty)
        | Q(panel1=faculty) | Q(panel2=faculty) | Q(panel3=faculty)
    ).values_list('applicationID', flat=True))
    schedules = DefenseSchedule.objects.filter(
        application_id__in=app_ids, is_active=True, status__in=('proposed', 'confirmed'),
    ).select_related('application').order_by('defense_date', 'start_time')
    result = []
    for schedule in schedules:
        conflicts = find_schedule_conflicts(
            schedule.application, schedule.defense_date, schedule.start_time,
            schedule.end_time, exclude_schedule_id=schedule.scheduleID,
        ) if schedule.status == 'confirmed' else []
        result.append(serialize_schedule(schedule, conflicts))
    return result


@transaction.atomic
def propose_schedule(app, data, actor, schedule_id=None):
    # Adviser endorsement is required before scheduling (all paths).
    if not is_endorsed_for_attempt(app):
        raise WorkflowError('Adviser endorsement is required before scheduling.', 'endorsement_required')
    if schedule_id:
        schedule = DefenseSchedule.objects.filter(
            scheduleID=schedule_id, application=app, is_active=True,
        ).first()
        if not schedule:
            raise WorkflowError('Schedule not found.', 'invalid')
    else:
        schedule = DefenseSchedule(application=app, stage=stage_of(app),
                                   attempt=app.current_attempt, created_by=actor)
    schedule.defense_date = parse_schedule_date(data.get('date') or data.get('defense_date'))
    schedule.start_time = parse_schedule_time(data.get('start_time'))
    schedule.end_time = parse_schedule_time(data.get('end_time'))
    schedule.venue_or_link = (data.get('venue_or_link') or data.get('venue') or '').strip()
    if not schedule.venue_or_link:
        raise WorkflowError('Venue or meeting link is required.', 'invalid')
    if schedule.end_time <= schedule.start_time:
        raise WorkflowError('End time must be after start time.', 'invalid')
    if schedule.status == 'confirmed':
        schedule.status = 'proposed'
        schedule.confirmed_at = None
        schedule.confirmed_by = None
    schedule.save()
    conflicts = find_schedule_conflicts(
        app, schedule.defense_date, schedule.start_time, schedule.end_time,
        exclude_schedule_id=schedule.scheduleID,
    )
    notify_schedule_conflicts(schedule, conflicts, actor)
    return schedule, conflicts


def notify_schedule_conflicts(schedule, conflicts, actor):
    if not conflicts:
        return
    lines = '; '.join(
        f'{c["stage_label"]} {c["group"]} {c["date"]} {c["start_time"]}-{c["end_time"]}'
        for c in conflicts
    )
    message = f'Schedule conflict detected: {lines}'
    faculty_ids = schedule_faculty_ids(schedule)
    for faculty in Faculty.objects.filter(facultyID__in=faculty_ids):
        if faculty.user and getattr(faculty.user, 'is_active', False):
            notify(faculty.user, 'Defense schedule conflict', message, 'schedule_conflict',
                   '/panel/schedule', {'schedule_id': schedule.scheduleID, 'conflicts': conflicts})
    if actor and getattr(actor, 'is_authenticated', False):
        notify(actor, 'Defense schedule conflict', message, 'schedule_conflict',
               '/panel/schedule', {'schedule_id': schedule.scheduleID, 'conflicts': conflicts})
    log_audit(actor, 'schedule.conflict', target=schedule, summary=message,
              metadata={'conflicts': conflicts})


@transaction.atomic
def confirm_schedule(schedule, actor):
    """Re-check conflicts at confirmation time to prevent simultaneous bookings."""
    schedule = DefenseSchedule.objects.select_for_update().get(scheduleID=schedule.scheduleID)
    if not schedule.is_active or schedule.status == 'cancelled':
        raise WorkflowError('This schedule is no longer active.', 'invalid')
    if schedule.application.status != 'approved':
        raise WorkflowError('The application must be approved before confirmation.', 'invalid')
    conflicts = find_schedule_conflicts(
        schedule.application, schedule.defense_date, schedule.start_time,
        schedule.end_time, exclude_schedule_id=schedule.scheduleID,
    )
    if conflicts:
        notify_schedule_conflicts(schedule, conflicts, actor)
        err = WorkflowError(
            'Cannot confirm while a panelist has an overlapping confirmed defense: '
            + '; '.join(
                f'{c["stage_label"]} {c["group"]} on {c["date"]} '
                f'{c["start_time"]}-{c["end_time"]}'
                for c in conflicts
            ),
            'conflict',
        )
        err.conflicts = conflicts
        raise err
    schedule.status = 'confirmed'
    schedule.confirmed_by = actor
    schedule.confirmed_at = timezone.now()
    schedule.save(update_fields=['status', 'confirmed_by', 'confirmed_at'])
    log_audit(actor, 'schedule.confirmed', target=schedule,
              summary=f'Confirmed {schedule.stage} defense on {schedule.defense_date}.',
              metadata={'schedule_id': schedule.scheduleID})
    return schedule


# ---------------------------------------------------------------------------
# Panel Nomination Word form
# ---------------------------------------------------------------------------
def panel_nomination_context(nomination):
    """Build the official template context from the persisted nomination."""
    stored = serialize_nomination(nomination, include_history=False)
    context = {
        key: value for key, value in (nomination.form_data or {}).items()
        if isinstance(key, str)
    }
    context.update({
        'research_title': stored['research_title'],
        'lead_researcher': stored['lead_researcher'],
        'lead_contactno': stored['lead_contactno'],
        'department': stored['department'],
    })
    for index in range(1, 6):
        context[f'co_researcher{index}'] = ''
    for index, proponent in enumerate(stored['proponents']):
        name = proponent.get('name', '') if isinstance(proponent, dict) else str(proponent)
        field = f'co_researcher{index + 1}' if index < 4 else 'co_researcher5'
        if index < 4:
            context[field] = name
        else:
            context[field] = (context.get(field, '') + '; ' + name).strip('; ')

    roster = nomination_roster(nomination)
    extras = []
    for entry in roster:
        role = entry.get('role')
        name = entry.get('name', '')
        if role in SIGNATURE_SLOTS:
            context[role] = name
        else:
            extras.append(entry)
    for role in SIGNATURE_SLOTS:
        context.setdefault(role, '')
    context['faculty_roster'] = roster
    return context, extras


def render_panel_nomination_docx(user, data, nomination=None, submit=False):
    """Persist a nomination and render its official Word form without duplicates."""
    from docx import Document
    from docxtpl import DocxTemplate
    import shutil

    template = os.path.join(
        settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_panel.docx'
    )
    if not os.path.exists(template):
        raise WorkflowError('Template file not found.', 'not_found')

    if nomination is None:
        nomination = latest_nomination(user, (data or {}).get('research_title'))
    if nomination is not None and not (
        is_group_member(user, nomination)
        or can_manage_department(user, nomination.department)
    ):
        raise WorkflowError('You do not have access to this nomination.', 'forbidden')

    if nomination and nomination.status in ('rejected', 'revision_required'):
        raise WorkflowError(
            'Start a revision before generating an updated nomination form.', 'locked'
        )
    if not nomination or nomination.status == 'draft':
        nomination, _ = save_nomination(
            user, data or {}, nomination=nomination, submit=submit
        )

    context, extras = panel_nomination_context(nomination)
    output_dir = os.path.join(settings.MEDIA_ROOT, 'panel_nomination')
    os.makedirs(output_dir, exist_ok=True)
    timestamp = timezone.now().strftime('%Y%m%d_%H%M%S_%f')
    stored_name = f'Panel-Nomination_{timestamp}.docx'
    path = os.path.join(output_dir, stored_name)
    shutil.copy2(template, path)
    doc = DocxTemplate(path)
    doc.render(context)
    doc.save(path)

    if extras:
        rendered = Document(path)
        table = rendered.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text = 'Additional Panel Member'
        table.rows[0].cells[1].text = 'Role'
        for entry in extras:
            row = table.add_row()
            row.cells[0].text = entry.get('name', '')
            row.cells[1].text = entry.get('label', 'Panel Member')
        rendered.save(path)

    nomination.docx_file = f'panel_nomination/{stored_name}'
    nomination.pdf_file = ''
    nomination.save(update_fields=['docx_file', 'pdf_file'])
    return path, stored_name, nomination


# ---------------------------------------------------------------------------
# Signed Word form
# ---------------------------------------------------------------------------
TEMPLATE_CODES = {
    'concept': 'application',
    'proposal': 'proposal',
    'final': 'final',
}
BUILTIN_TEMPLATES = {
    'application': 'template_application.docx',
    'proposal': 'template_application_proposal.docx',
    'final': 'template_application_final.docx',
}


def template_path_for(stage):
    code = TEMPLATE_CODES.get((stage or '').lower(), 'application')
    record = OfficialTemplate.objects.filter(code=code, is_active=True).first()
    if record and record.file and os.path.exists(record.file.path):
        return record.file.path
    return os.path.join(settings.BASE_DIR, 'rkive', 'templates', 'word_templates', BUILTIN_TEMPLATES[code])


def _ensure_signature_rows(path):
    """Add signature placeholders to templates that predate the signed form."""
    from docx import Document
    from docx.shared import Pt

    doc = Document(path)
    if not doc.tables:
        return
    table = doc.tables[0]
    text = ' '.join(cell.text for row in table.rows for cell in row.cells)
    if '{{signature_panel_chair}}' in text:
        return

    def put(cell, value):
        cell.text = ''
        run = cell.paragraphs[0].add_run(value)
        run.font.size = Pt(8)

    header = table.add_row()
    put(header.cells[0].merge(header.cells[-1]),
        'PANELIST APPROVAL SIGNATURES (attach each approved panelist signature)')
    row = table.add_row()
    for index, (label, key) in enumerate((
        ('Panel Chair', 'panel_chair'), ('Adviser', 'adviser'),
        ('Member 1', 'panel1'), ('Member 2', 'panel2'),
    )):
        put(row.cells[index * 2], label)
        put(row.cells[index * 2 + 1], '{{signature_' + key + '}}')
    row = table.add_row()
    put(row.cells[0], 'Member 3')
    put(row.cells[1], '{{signature_panel3}}')
    put(row.cells[2], 'Additional Panelists')
    put(row.cells[3], '{{signature_extra}}')
    doc.save(path)


def _get_or_create_defense_draft(user, context, stage, roster, nomination):
    """Reuse a draft for this group/stage/title instead of duplicating rows."""
    title = (context.get('research_title') or '').strip()
    qs = ApplicationDefense.objects.filter(
        user=user, defense_type=stage, status='draft',
    ).order_by('-applicationID')
    app = qs.filter(research_title__iexact=title).first() if title else None
    created = app is None
    if created:
        app = ApplicationDefense(
            user=user, defense_type=stage, status='draft',
            department=context.get('department') or '',
            research_title=title,
        )
    apply_application_data(app, context, roster, nomination)
    app.save()
    app.group_members.add(user)
    if created:
        seed_assignments_from_roster(app, roster, user)
    return app, created


def render_application_preview(user, data, stage, application_id=None):
    """Render the student's unsigned application preview (DOCX or PDF).

    Faculty are resolved from the approved Panel Nomination on the server, so
    a modified client request cannot substitute a different roster. Submitted
    values are persisted before the file is returned.
    """
    from docxtpl import DocxTemplate
    import shutil

    template = template_path_for(stage)
    if not os.path.exists(template):
        raise WorkflowError('Official Word template is not available.', 'invalid')

    app = None
    if application_id:
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app or not can_edit_application(user, app):
            raise WorkflowError('You may not edit this application.', 'forbidden')
        if stage_of(app) != stage:
            raise WorkflowError('Application stage does not match this form.', 'invalid')

    context = dict(data or {})
    if app:
        defaults = {
            'department': app.department, 'lead_researcher': app.lead_researcher,
            'lead_contactno': app.lead_contactno, 'research_title': app.research_title,
            'datetime_defense': app.datetime_defense, 'place_defense': app.place_defense,
            'documenter': app.documenter,
        }
        for key, value in defaults.items():
            context.setdefault(key, value or '')
        if not context.get('proponents'):
            context['proponents'] = app.proponents or []

    title = (context.get('research_title') or '').strip()
    candidate = app or ApplicationDefense(
        user=user, defense_type=stage, status='draft',
        department=context.get('department') or '', research_title=title,
    )
    gate = stage_gate(candidate)
    if not gate['satisfied']:
        raise WorkflowError(gate['message'], 'stage_gate')

    nomination = nomination_for_application(app, approved_only=True) if app else (
        latest_nomination(user, title, approved_only=True)
    )
    if not nomination:
        raise WorkflowError(nomination_status_reason(None), 'stage_gate')
    roster = nomination_roster(nomination)

    if app:
        apply_application_data(app, context, roster, nomination)
        app.save()
    else:
        app, _ = _get_or_create_defense_draft(user, context, stage, roster, nomination)

    for index in range(1, 6):
        field = 'co_researcher' if index == 1 else f'co_researcher{index}'
        context[field] = getattr(app, field, '') or ''
    for entry in roster:
        role = entry.get('role')
        if role in ('adviser', 'panel_chair', 'panel1', 'panel2', 'panel3'):
            context[role] = entry.get('name', '')
            context[f'{role}_id'] = entry.get('faculty_id')

    for slot in SIGNATURE_SLOTS:
        context[f'signature_{slot}'] = '________________'
    context['signature_extra'] = '________________'
    context.setdefault('co_researcher5', '')

    output_dir = os.path.join(settings.MEDIA_ROOT, 'defense_application')
    os.makedirs(output_dir, exist_ok=True)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    docx_filename = f'Application-for-Oral-Defense_{timestamp}.docx'
    docx_path = os.path.join(output_dir, docx_filename)
    shutil.copy2(template, docx_path)
    doc = DocxTemplate(docx_path)
    doc.render(context)
    doc.save(docx_path)

    pdf_filename = docx_filename.replace('.docx', '.pdf')
    pdf_path = os.path.join(output_dir, pdf_filename)
    converted = False
    try:
        import pythoncom
        from win32com.client import Dispatch
        pythoncom.CoInitialize()
        try:
            word = Dispatch('Word.Application')
            word.Visible = False
            document = word.Documents.Open(docx_path)
            document.SaveAs(pdf_path, FileFormat=17)
            document.Close()
            word.Quit()
            converted = os.path.exists(pdf_path)
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        converted = False

    if converted:
        os.remove(docx_path)
        stored_name = pdf_filename
        serve_path = pdf_path
        content_type = 'application/pdf'
    else:
        stored_name = docx_filename
        serve_path = docx_path
        content_type = (
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        )

    app.pdf_file = f'defense_application/{stored_name}'
    app.save(update_fields=['pdf_file'])
    return serve_path, stored_name, content_type, app


def _approval_for(app, faculty):
    if not faculty:
        return None
    return PanelApproval.objects.filter(
        application=app, panelist=faculty, attempt=app.current_attempt,
        status='approved',
    ).order_by('-decided_at', '-approvalID').first()


def signed_form_gate(app):
    """Return ``(ready, message)`` for the official signed defense form.

    The document is the signed record of the defense, so it must not leave the
    system until every assigned panelist has accepted the invitation and
    approved this attempt with their own e-signature.
    """
    panel = list(active_assignments(app, include_adviser=False))
    distinct = {a.panelist_id for a in panel if a.panelist_id}
    waiting = []
    if len(distinct) < 3:
        waiting.append(
            f'{3 - len(distinct)} more distinct panelist(s) assigned and accepted'
        )
    for assignment in panel:
        name = assignment.panelist.name if assignment.panelist else 'Unknown panelist'
        if assignment.response != 'accepted':
            waiting.append(f'{name} ({assignment.response} invitation)')
            continue
        approval = _approval_for(app, assignment.panelist)
        if not approval or not approval.signature:
            waiting.append(f'{name} (approval signature)')

    # Defense approval chain must be complete before exposing signed form.
    if not is_endorsed_for_attempt(app):
        waiting.append('Adviser endorsement')
    if not app.panel_review_completed_at:
        waiting.append('Completed panel review/approvals')
    if not app.dh_recommended_at:
        waiting.append('Department Head recommendation')
    if not app.dean_approved_at or app.status != 'approved':
        waiting.append('Dean final approval')

    # Rejections and drafts must never expose the form, even when every
    # panelist has already signed. A ``pending`` status can simply mean the
    # adviser/chair review is still outstanding, which does not block the
    # panel-signed form.
    if app.status not in ('pending', 'approved'):
        waiting.append('final approval')

    waiting = list(dict.fromkeys(waiting))
    if not waiting:
        return True, ''
    return False, (
        'The official form becomes downloadable only after every panelist '
        'approves and signs. Waiting on: ' + ', '.join(waiting) + '.'
    )


def signed_download_gate(app):
    """Download gate for the official signed defense form.

    This is the explicit download check used by API views before serving the
    generated signed document.
    """
    return signed_form_gate(app)


def render_signed_form(app):
    """Render the official Application for Defense DOCX with panelist signatures."""
    ready, reason = signed_form_gate(app)
    if not ready:
        raise WorkflowError(reason, 'locked')
    from docxtpl import DocxTemplate, InlineImage
    from docx.shared import Inches
    from docx import Document
    import shutil

    stage = stage_of(app)
    source = template_path_for(stage)
    if not os.path.exists(source):
        raise WorkflowError('Official Word template is not available.', 'invalid')
    output_dir = os.path.join(settings.MEDIA_ROOT, 'generated_documents')
    os.makedirs(output_dir, exist_ok=True)
    target = os.path.join(
        output_dir, f'defense_form_{app.applicationID}_attempt_{app.current_attempt}_{uuid.uuid4().hex[:8]}.docx'
    )
    shutil.copy2(source, target)
    _ensure_signature_rows(target)

    doc = DocxTemplate(target)
    context = dict(app.form_data or {})
    context.update({
        'department': app.department or '',
        'lead_researcher': app.lead_researcher or '',
        'lead_contactno': app.lead_contactno or '',
        'research_title': app.research_title or '',
        'datetime_defense': app.datetime_defense or '',
        'place_defense': app.place_defense or '',
        'documenter': app.documenter or '',
    })
    for index in range(1, 6):
        context[f'co_researcher{index}'] = ''
    for index, proponent in enumerate(app.proponents or []):
        name = proponent.get('name', '') if isinstance(proponent, dict) else str(proponent)
        field = f'co_researcher{index + 1}'
        if index < 4:
            context[field] = name
        else:
            context['co_researcher5'] = (context.get('co_researcher5', '') + '; ' + name).strip('; ')

    # The frozen roster is authoritative. Legacy records without a snapshot
    # still fall back to their historical assignments/fields.
    roster = app.faculty_roster or nomination_roster(app.nomination)
    faculty_by_position = {}
    extra_entries = []
    if roster:
        for entry in roster:
            faculty = Faculty.objects.filter(facultyID=entry.get('faculty_id')).first()
            role = entry.get('role')
            display = entry.get('label') or _roster_label(role or 'extra')
            if role in SIGNATURE_SLOTS:
                faculty_by_position[role] = faculty
                context[role] = entry.get('name') or (faculty.name if faculty else '')
            else:
                extra_entries.append({
                    'name': entry.get('name') or (faculty.name if faculty else ''),
                    'role': display,
                    'faculty': faculty,
                })
    else:
        for assignment in active_assignments(app):
            if assignment.panelist and assignment.position not in faculty_by_position:
                faculty_by_position[assignment.position] = assignment.panelist
        for field in SIGNATURE_SLOTS:
            faculty = faculty_by_position.get(field) or getattr(app, field, None)
            context[field] = faculty.name if faculty else ''
        for assignment in active_assignments(app):
            if assignment.position in SIGNATURE_SLOTS or not assignment.panelist:
                continue
            extra_entries.append({
                'name': assignment.panelist.name,
                'role': assignment.get_position_display(),
                'faculty': assignment.panelist,
            })

    signature_count = 0
    extra_signatures = []
    for slot in SIGNATURE_SLOTS:
        faculty = faculty_by_position.get(slot)
        approval = _approval_for(app, faculty)
        if approval and approval.signature and os.path.exists(approval.signature.path):
            context[f'signature_{slot}'] = InlineImage(doc, approval.signature.path, width=Inches(1.05))
            signature_count += 1
        else:
            context[f'signature_{slot}'] = '________________'
    for entry in extra_entries:
        extra_signatures.append({
            'name': entry['name'],
            'role': entry['role'],
            'approval': _approval_for(app, entry.get('faculty')),
        })
    if any(item['approval'] and item['approval'].signature for item in extra_signatures):
        context['signature_extra'] = 'See appendix'
    else:
        context['signature_extra'] = '________________'

    doc.render(context)
    doc.save(target)

    if extra_signatures:
        rendered = Document(target)
        table = rendered.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text = 'Additional Panelist'
        table.rows[0].cells[1].text = 'Signature'
        for item in extra_signatures:
            row = table.add_row()
            row.cells[0].text = f"{item['name']} ({item['role']})"
            approval = item['approval']
            if approval and approval.signature and os.path.exists(approval.signature.path):
                row.cells[1].paragraphs[0].add_run().add_picture(
                    approval.signature.path, width=Inches(1.05)
                )
                signature_count += 1
            else:
                row.cells[1].text = '________________'
        rendered.save(target)

    return target, signature_count


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------
def serialize_assignment(assignment):
    return {
        'assignment_id': assignment.assignmentID,
        'faculty_id': assignment.panelist_id,
        'name': assignment.panelist.name if assignment.panelist else '',
        'position': assignment.position,
        'position_label': assignment.get_position_display(),
        'slot': assignment.slot,
        'response': assignment.response,
        'response_reason': assignment.response_reason,
        'responded_at': assignment.responded_at.isoformat() if assignment.responded_at else None,
        'is_active': assignment.is_active,
        'is_correction': assignment.is_correction,
        'attempt': assignment.attempt,
        'can_respond': False,  # filled by the endpoint for the current user
    }


def serialize_approval(approval, include_signature=True):
    data = {
        'approval_id': approval.approvalID,
        'faculty_id': approval.panelist_id,
        'panelist': approval.panelist.name if approval.panelist else '',
        'status': approval.status,
        'comments': approval.comments,
        'reason': approval.reason,
        'decided_at': approval.decided_at.isoformat() if approval.decided_at else None,
        'attempt': approval.attempt,
        'has_signature': bool(approval.signature),
    }
    if include_signature and approval.signature:
        data['signature_url'] = f'/api/panel/approvals/{approval.approvalID}/signature/'
    return data


def serialize_application(app, user=None, include_history=True):
    assignments = list(active_assignments(app))
    gate = stage_gate(app)
    blockers = submission_blockers(app)
    signed_ready, signed_reason = signed_form_gate(app)
    reason = (
        (app.decision_reason or '').strip()
        or ('' if gate['satisfied'] else gate['message'])
        or (blockers[0] if blockers else '')
    )
    data = {
        'application_id': app.applicationID,
        'id': app.applicationID,
        'stage': stage_of(app),
        'stage_label': STAGE_LABELS.get(stage_of(app), app.defense_type or ''),
        'department': app.department or '',
        'research_title': app.research_title or '',
        'lead_researcher': app.lead_researcher or '',
        'lead_contactno': app.lead_contactno or '',
        'proponents': app.proponents or [],
        'form_data': app.form_data or {},
        'faculty_roster': app.faculty_roster or nomination_roster(app.nomination),
        'nomination_id': getattr(app, 'nomination_id', None),
        'roster_read_only': bool(getattr(app, 'nomination_id', None) or app.faculty_roster),
        'co_researcher1': app.co_researcher1 or '',
        'co_researcher2': app.co_researcher2 or '',
        'co_researcher3': app.co_researcher3 or '',
        'co_researcher4': app.co_researcher4 or '',
        'co_researcher5': '',
        'datetime_defense': app.datetime_defense or '',
        'place_defense': app.place_defense or '',
        'adviser': app.adviser.name if app.adviser else '',
        'documenter': app.documenter or '',
        'adviser_id': app.adviser_id,
        'panel_chair_id': app.panel_chair_id,
        'panel1_id': app.panel1_id,
        'panel2_id': app.panel2_id,
        'panel3_id': app.panel3_id,
        'pdf_file': app.pdf_file.name if app.pdf_file else '',
        'status': app.status,
        'decision_reason': app.decision_reason or '',
        'submitted_at': app.submitted_at.isoformat() if app.submitted_at else None,
        'approved_at': app.approved_at.isoformat() if app.approved_at else None,
        # Explicit approval chain (adviser endorsement -> panel review ->
        # Department Head recommendation -> Dean final approval). All fields
        # already exist on the model; this only exposes them to clients.
        'adviser_endorsed_at': app.adviser_endorsed_at.isoformat() if app.adviser_endorsed_at else None,
        'adviser_endorsed_by': getattr(app.adviser_endorsed_by, 'email', None) if app.adviser_endorsed_by_id else None,
        'panel_review_completed_at': app.panel_review_completed_at.isoformat() if app.panel_review_completed_at else None,
        'dh_recommended_at': app.dh_recommended_at.isoformat() if app.dh_recommended_at else None,
        'dh_recommended_by': getattr(app.dh_recommended_by, 'email', None) if app.dh_recommended_by_id else None,
        'dean_approved_at': app.dean_approved_at.isoformat() if app.dean_approved_at else None,
        'dean_approved_by': getattr(app.dean_approved_by, 'email', None) if app.dean_approved_by_id else None,
        'has_final_signature': bool(app.final_approval_signature),
        'attempt': app.current_attempt,
        'panel_locked': app.panel_locked,
        'created_at': app.created_at.isoformat() if app.created_at else None,
        'panel': [serialize_assignment(a) for a in assignments],
        'panel_readiness': panel_readiness(app),
        'panel_confirmations': panel_confirmations(app),
        'stage_gate': gate,
        'submit_blockers': blockers,
        'reason': reason,
        'other_reviewers': other_reviewers_complete(app),
        'form_url': f'/api/applications/{app.applicationID}/form/',
        'signed_form_ready': signed_ready,
        'signed_form_reason': signed_reason,
    }
    faculty = get_faculty_profile(user) if user else None
    for item, assignment in zip(data['panel'], assignments):
        is_mine = bool(
            (faculty and assignment.panelist_id == faculty.facultyID)
            or (getattr(user, 'userID', None) and getattr(assignment.panelist, 'user_id', None) == user.userID)
        )
        item['is_mine'] = is_mine
        item['can_respond'] = bool(
            is_mine and assignment.response == 'pending' and assignment.is_active
        )
    if include_history:
        data['panel_history'] = [
            serialize_assignment(a) for a in app.panel_assignments.exclude(
                assignmentID__in=[a.assignmentID for a in assignments]
            ).order_by('-attempt', '-assignmentID')
        ]
        data['approvals'] = [
            serialize_approval(a) for a in PanelApproval.objects.filter(
                application=app,
            ).select_related('panelist').order_by('-attempt', '-created_at')
        ]
        data['reviews'] = [
            {
                'review_id': r.reviewID,
                'reviewer': r.reviewer.name if r.reviewer else '',
                'status': r.status,
                'comments': r.comments,
                'reviewed_at': r.reviewed_at.isoformat() if r.reviewed_at else None,
            }
            for r in panel_reviews(app)
        ]
        data['approval_records'] = [
            {
                'record_id': rec.recordID,
                'actor': getattr(rec.actor, 'email', None) if rec.actor_id else None,
                'actor_name': full_name(rec.actor) if rec.actor_id else '',
                'role': rec.role or '',
                'action': rec.action,
                'attempt': rec.attempt,
                'comments': rec.comments or '',
                'has_signature': bool(rec.signature),
                'created_at': rec.created_at.isoformat() if rec.created_at else None,
            }
            for rec in app.approval_records.all()
        ]
    schedule = app.schedules.filter(is_active=True).order_by('-scheduleID').first()
    if schedule:
        data['schedule'] = serialize_schedule(
            schedule,
            find_schedule_conflicts(
                app, schedule.defense_date, schedule.start_time, schedule.end_time,
                exclude_schedule_id=schedule.scheduleID,
            ) if schedule.status == 'confirmed' else [],
        )
    else:
        data['schedule'] = None
    if user:
        data['permissions'] = {
            'can_view': can_view_application(user, app),
            'can_edit': can_edit_application(user, app),
            'can_submit': can_submit_for_group(user, app),
            'can_assign_panels': can_assign_panels(user, app),
        }
    return data