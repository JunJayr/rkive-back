"""Stateful defense-workflow services.

This module layers the sequential Concept -> Proposal -> Final -> Manuscript
workflow, panel assignment/acceptance, signed approvals and schedule conflict
checks on top of the original document-generation records.
"""
import os
import uuid
from datetime import date, datetime, time, timedelta
from io import BytesIO

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.core import signing
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from .models import (
    ApplicationDefense, AuditLog, DefenseApprovalRecord, DefenseEndorsement, DefenseSchedule, Department, Faculty,
    NominationDecision, Notification, OfficialTemplate, PanelApplication, PanelApproval, PanelAssignment, PanelRegistration,
    PendingRegistration, StudentProponent, SubmissionReview, SystemSetting, UserAccount,
    DefenseVenue, UnavailableSlot,
)
from .services import (
    get_account_type, get_faculty_profile, is_admin, is_dean, is_research_admin, is_superadmin,
    has_role, has_any_role,
    log_audit, paginate_queryset, record_application_review,
)
from .workflow import DEFAULT_DEFENSE_STAGES
from .periods import includes, in_period, period_ranges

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
    'documenter',
)


class WorkflowError(Exception):
    """A user-facing workflow rule violation (mapped to HTTP 400/403/409)."""

    def __init__(self, message, code='invalid'):
        super().__init__(message)
        self.message = message
        self.code = code


def _normalize(value):
    return (value or '').strip().casefold()


# Legacy program codes stored on older Faculty/user rows (for example
# ``BSIT``) refer to the same department as the canonical Department record
# name (``Information Technology``). Map them to the canonical name key so
# department matching works across naming conventions without creating
# duplicate Department records.
LEGACY_DEPARTMENT_ALIASES = {
    'cs': 'computer science',
    'it': 'information technology',
    'tcm': 'technology communication management',
    'bsit': 'information technology',
    'bscs': 'computer science',
    'bsds': 'data science',
    'ds': 'data science',
}


def canonical_department_key(value, departments=None):
    """Canonical comparison key for a department label.

    Resolves legacy program codes to their Department record name and, when
    ``departments`` (Department records) are supplied, resolves a record's
    ``code`` to its ``name`` as well. Without records only the legacy alias
    map applies, which keeps hot per-object checks query-free.
    """
    key = ' '.join((value or '').strip().casefold().split())
    if not key:
        return ''
    key = LEGACY_DEPARTMENT_ALIASES.get(key, key)
    if departments:
        for department in departments:
            name_key = ' '.join((department.name or '').strip().casefold().split())
            name_key = LEGACY_DEPARTMENT_ALIASES.get(name_key, name_key)
            code_key = ' '.join((department.code or '').strip().casefold().split())
            code_key = LEGACY_DEPARTMENT_ALIASES.get(code_key, code_key)
            if key in {name_key, code_key} and name_key:
                return name_key
    return key


def departments_match(left, right, departments=None):
    """True when two department labels refer to the same department."""
    left_key = canonical_department_key(left, departments)
    return bool(left_key) and left_key == canonical_department_key(right, departments)


def matching_department_values(value, departments=None):
    """Raw department strings that refer to the same department as ``value``.

    Used to filter rows whose department column may hold the canonical name,
    its code, or a legacy program code (e.g. ``Information Technology``,
    ``BSIT``).
    """
    target = canonical_department_key(value, departments)
    values = {(value or '').strip()}
    if departments:
        for department in departments:
            for raw in (department.name, department.code):
                if raw and canonical_department_key(raw, departments) == target:
                    values.add(raw.strip())
    for alias, canonical in LEGACY_DEPARTMENT_ALIASES.items():
        if canonical == target:
            values.add(alias)
    values.update({alias.upper() for alias, canonical in LEGACY_DEPARTMENT_ALIASES.items() if canonical == target})
    if target:
        values.add(target)
    return {item for item in values if item}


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
    if not user or not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_active', False):
        return False
    if is_admin(user):
        return False
    return has_role(user, 'department_head')


def can_manage_settings(user):
    """Admin manages shared ISO numbers/templates (system administration)."""
    return is_admin(user)


def can_create_department_accounts(user):
    return is_admin(user) or is_department_head(user)


def can_manage_department(user, department):
    """Academic department scope: Department Heads only.

    Admin has no academic department authority and cannot use this scope
    to perform Department Head academic actions.
    """
    if not is_department_head(user) or not user_department(user):
        return False
    if departments_match(department, user_department(user)):
        return True
    # A Department Head may also manage records explicitly scoped to one of
    # their assigned programs when the department field is a broader unit.
    return any(
        departments_match(department, value)
        for value in (getattr(user, 'program_scope', None) or [])
    )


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
    """Group ownership by identity only: creator, explicit member relation,
    or a proponent entry linked to this user's ID. Name/email string
    matching is deliberately not accepted as proof of membership."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if app.user_id == user.userID:
        return True
    if app.group_members.filter(userID=user.userID).exists():
        return True
    for item in (getattr(app, 'proponents', None) or []):
        if isinstance(item, dict) and item.get('user') in (user.userID, str(user.userID)):
            return True
    return False


def dean_covers(user, department):
    # RKIVE defaults to a single college. Multi-college deployments can
    # restrict each Dean to an explicit set of department names or codes.
    scopes = getattr(settings, 'DEAN_DEPARTMENTS', None)
    return is_dean(user) and (scopes is None or any(
        departments_match(department, name) for name in scopes.get(user.email, [])
    ))


def can_view_application(user, app):
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    # Admin may monitor/view for system administration and reports, but
    # viewing never grants any academic approval action.
    if is_admin(user):
        return True
    if dean_covers(user, app.department):
        # The Dean gives final approval and must be able to review the
        # complete record (panel signatures, endorsements, recommendations).
        return True
    if is_group_member(user, app):
        return True
    if can_manage_department(user, app.department):
        return True
    faculty = get_faculty_profile(user)
    if faculty and (_can_act_as_adviser_for_app(user, app) or active_assignment_for_panelist(app, faculty)):
        return True
    if app.panel_assignments.filter(
        panelist__user=user, is_active=True, attempt=app.current_attempt,
    ).exists():
        return True
    # Legacy adviser/chair/panel FKs are honoured only when the record has
    # no formal PanelAssignment roster; once formal assignments exist they
    # are authoritative, so replaced panelists lose legacy-field access.
    if not app.panel_assignments.exists():
        ids = {
            app.adviser_id, app.panel_chair_id, app.panel1_id,
            app.panel2_id, app.panel3_id,
        }
        if faculty and faculty.facultyID in ids:
            return True
    return False


def can_edit_application(user, app):
    # No field edits during any protected approval stage.
    if app.status in ('submitted', 'pending', 'adviser_endorsed', 'panel_review', 'recommended', 'approved'):
        return False
    if is_group_member(user, app):
        return True
    return can_manage_department(user, app.department)


def can_submit_for_group(user, app):
    return has_role(user, 'student') and is_group_member(user, app)


def can_assign_panels(user, app):
    """Department Head panel assignment permission.

    Allowed on drafts and, critically, on a submitted application whose
    endorsement was invalidated for panel reselection (status returns to
    'submitted' with panel_locked=False and no current endorsement).
    Locked/endorsed/in-review applications stay closed.
    """
    if nomination_in_progress(app) or not can_manage_department(user, app.department):
        return False
    if app.status in ('approved', 'adviser_endorsed', 'panel_review', 'recommended'):
        return False
    if app.panel_review_completed_at or app.dh_recommended_at:
        return False
    if app.status == 'submitted':
        return not is_endorsed_for_attempt(app) and not app.panel_locked
    return app.status in ('draft', 'rejected', 'revision_required')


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


def defense_prefill(nomination, stage):
    """Only copy editable research fields. Resolve membership independently."""
    if not nomination or stage not in ('concept', 'proposal', 'final'):
        return {}
    if stage != 'concept':
        previous = 'concept' if stage == 'proposal' else 'proposal'
        source = ApplicationDefense.objects.filter(
            user=nomination.user, defense_type=previous, status='approved',
        ).filter(Q(nomination=nomination) | Q(nomination=None, research_title__iexact=nomination.research_title)
                 ).order_by(F('approved_at').desc(nulls_last=True), '-created_at', '-pk').first()
        if not source:
            return {}
        return {**{key: getattr(source, key) or '' for key in NOMINATION_FIELDS + ('lead_contactno',)},
                'proponents': normalize_proponents(source.proponents)}
    registration = serialize_student_registration(nomination.user)
    people = registration['proponents']
    lead = next((p['name'] for p in people if p['is_lead']), full_name(nomination.user))
    emails = {p['name'].strip().casefold(): p['email'] for p in people}
    if not emails.get(lead.strip().casefold()):
        emails[lead.strip().casefold()] = registration['email']
    proponents = normalize_proponents(nomination.proponents or people)
    for person in proponents:
        if not person['email']:
            person['email'] = emails.get(person['name'].casefold(), '')
    return {'research_title': nomination.research_title or '',
            'department': nomination.department or registration['department'],
            'lead_researcher': nomination.lead_researcher or lead,
            'lead_contactno': (nomination.form_data or {}).get('lead_contactno', ''),
            'proponents': proponents}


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


def roster_with_departments(roster):
    """Add directory information for display without modifying signed snapshots."""
    departments = {
        pk: department or account_department
        for pk, department, account_department in Faculty.objects.filter(
            pk__in=[member.get('faculty_id') for member in roster]
        ).values_list('pk', 'department', 'user__department')
    }
    return [{**member, 'department': member.get('department') or departments.get(member.get('faculty_id')) or ''}
            for member in roster]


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


def _nomination_form_data(data):
    # Legacy drafts can contain a whole serialized submission, including reviews.
    fields = (*NOMINATION_FIELDS, 'lead_contactno', 'proponents', 'faculty_roster')
    return {key: value for key, value in (data or {}).items() if key in fields}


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
    # Never copy serialized decisions, files or invitation history into a new form.
    nomination.form_data = _nomination_form_data(data)
    nomination.form_data.update(faculty_roster=nomination.faculty_roster, proponents=nomination.proponents)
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
    if status == 'replacement_required':
        reasons.append(nomination_status_reason(nomination))
    elif status in ('submitted', 'pending'):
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
    if not normalize_proponents(nomination.proponents):
        reasons.append('At least one research proponent is required.')
    roles = {entry.get('role') for entry in (nomination.faculty_roster or [])}
    for role in ('adviser', 'panel_chair', 'panel1', 'panel2'):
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
    # Panel registration is a defense-participation requirement enforced when
    # panelists are assigned (assign_panelist) and when a defense application
    # is submitted. It must not block the student from submitting the
    # nomination itself: the student cannot register on another faculty
    # member's behalf. Nominees must qualify before accepting an invitation.
    return reasons


def nomination_status_reason(nomination):
    if not nomination:
        return 'No approved Panel Nomination was found for this research group.'
    status = nomination.status
    if status == 'replacement_required':
        return 'Your adviser must replace declined nominees before you can resubmit.'
    if status == 'approved':
        return ''
    if status in ('rejected', 'revision_required'):
        return 'Panel Nomination requires revision: ' + (nomination.decision_reason or 'See review comments.')
    if status in ('submitted', 'pending'):
        return 'Pending Adviser Endorsement'
    if status == 'adviser_approved':
        return 'Panel Nomination was approved by the Adviser. Panel invitations must be sent and completed before Department Head approval.'
    if status == 'panel_invited':
        return 'Panel invitations were sent. Waiting for panel responses and Department Head approval.'
    return 'Panel Nomination has not been approved yet.'


def _assigned_adviser_approved(user):
    """True when an approved registration was decided by the assigned Adviser.

    The status string alone is never sufficient: the recorded reviewer must
    be the Faculty record the student selected as assigned Adviser (linked
    login account match, or faculty-profile match for unlinked records).
    """
    try:
        adviser_id = getattr(user, 'registration_adviser_id', None)
        reviewer_id = getattr(user, 'registration_reviewed_by_id', None)
        if not adviser_id or not reviewer_id:
            return False
        adviser = Faculty.objects.filter(facultyID=adviser_id).select_related('user').first()
        if not adviser:
            return False
        if adviser.user_id:
            return adviser.user_id == reviewer_id
        reviewer = UserAccount.objects.filter(userID=reviewer_id).first()
        faculty = get_faculty_profile(reviewer) if reviewer else None
        return bool(faculty and faculty.facultyID == adviser.facultyID)
    except Exception:
        return False


def validate_registration_adviser(adviser_id):
    """Resolve an eligible assigned Adviser Faculty record.

    The Faculty must have a linked login account that is an active
    canonical Panel/Adviser account (stale is_faculty flags on
    Admin/DH/Dean accounts do not qualify). Cross-department assignments
    are legitimate (e.g. an IT student advised by TCM faculty):
    department grouping in the selector is for organisation, not a
    same-department restriction.
    """
    if not str(adviser_id).isascii() or not str(adviser_id).isdigit() or len(str(adviser_id)) > 10:
        raise WorkflowError('Select a valid Adviser account for registration approval.', 'invalid')
    adviser = Faculty.objects.filter(facultyID=adviser_id).select_related('user').first()
    if not adviser or not adviser.user_id:
        raise WorkflowError('Select a valid Adviser account for registration approval.', 'invalid')
    if not adviser.user.is_active:
        raise WorkflowError('Selected adviser account is inactive.', 'invalid')
    if not has_role(adviser.user, 'panel') or is_admin(adviser.user):
        raise WorkflowError('Selected adviser must be a Panel/Adviser account.', 'invalid')
    return adviser


def _student_registration_approved(user):
    """True only for Adviser-approved registration or explicit legacy exemption."""
    if not user:
        return False
    if getattr(user, 'registration_legacy_exempt', False):
        return True
    if (getattr(user, 'registration_status', '') or 'draft') != 'approved':
        return False
    return _assigned_adviser_approved(user)


def student_registration_gate(user):
    """Return ``(approved, message)`` for the student's registration gate.

    Non-student accounts are not gated by student registration and report
    approved with an empty message.
    """
    if not user or not has_role(user, 'student'):
        return True, ''
    if _student_registration_approved(user):
        return True, ''
    status = getattr(user, 'registration_status', '') or 'draft'
    if status == 'submitted':
        message = (
            'Your Academic Registration is currently awaiting approval from your '
            'assigned Adviser. You can proceed to Panel Nomination once your '
            'registration has been approved.'
        )
    elif status in ('rejected', 'revision_required'):
        reason = (getattr(user, 'registration_reason', '') or '').strip()
        message = (
            'Your Academic Registration was rejected by your Adviser. Please review '
            'the feedback, make the necessary corrections, and resubmit your registration.'
            + (f' Adviser reason: {reason}' if reason else '')
        )
    elif status == 'approved':
        message = (
            'Your Academic Registration is not recorded as approved by your assigned '
            'Adviser. Please complete Academic Registration and obtain your Adviser\'s '
            'approval before proceeding to Panel Nomination.'
        )
    else:
        message = (
            'Please complete your Academic Registration and obtain your Adviser\'s '
            'approval before proceeding to Panel Nomination.'
        )
    return False, message


def ensure_student_registration_approved(user):
    """Gate academic workflows behind approved student registration.

    Applies to student accounts only. Grandfathered legacy students carry
    the explicit registration_legacy_exempt flag (migration 0014);
    draft status alone never waives the gate for new accounts. An
    ``approved`` status additionally requires that the assigned Adviser is
    the recorded reviewer, so a bare status value cannot bypass the gate.
    """
    approved, message = student_registration_gate(user)
    if approved:
        return
    raise WorkflowError(message, 'registration_required')


@transaction.atomic
def submit_student_registration(user, data):
    if not has_role(user, 'student'):
        raise WorkflowError('Only student accounts can submit student registration.', 'forbidden')
    current_status = getattr(user, 'registration_status', '') or 'draft'
    # A pending registration cannot be silently rewritten, and an approved
    # registration is final. Rejected / revision-required students resubmit
    # as a new attempt; history is preserved in the audit log below.
    if current_status == 'submitted':
        raise WorkflowError('This registration is already submitted and awaiting Adviser review.', 'invalid')
    # An approved registration may be corrected only by resubmitting it as a
    # new attempt: this resets the status to 'submitted' below, so Panel
    # Nomination stays locked until the (possibly new) assigned Adviser
    # reviews and re-approves it. Nothing is silently modified in place.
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
    adviser = validate_registration_adviser(adviser_id)
    # Preserve the previous attempt's proponents in the audit record before
    # replacing the working set for the new attempt.
    previous_proponents = [
        {'name': p.name, 'email': p.email, 'student_number': p.student_number, 'is_lead': p.is_lead}
        for p in StudentProponent.objects.filter(student=user).order_by('order', 'proponentID')
    ]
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
    user.registration_attempts = (getattr(user, 'registration_attempts', 0) or 0) + 1
    user.save(update_fields=[
        'registration_department', 'department', 'registration_status',
        'registration_submitted_at', 'registration_reason', 'registration_reviewed_by', 'registration_approved_at',
        'registration_adviser', 'registration_attempts',
    ])
    notify(adviser.user, 'Student registration submitted',
           f'{full_name(user) or user.email} submitted academic registration and selected you as Adviser.',
           'registration', '/panel/registrations', {'student_id': user.userID, 'department': dept, 'attempt': user.registration_attempts})
    log_audit(user, 'registration.submitted', target=user,
              summary='Submitted student academic registration.',
              metadata={
                  'department': dept, 'adviser_id': adviser.facultyID,
                  'proponent_count': len(proponents),
                  'attempt': user.registration_attempts,
                  'previous_proponents': previous_proponents,
                  'previous_status': current_status,
              })
    return user


@transaction.atomic
def review_student_registration(student_user, adviser_user, decision, reason=''):
    if not has_role(student_user, 'student'):
        raise WorkflowError('Target account is not a student.', 'invalid')
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid registration decision.', 'invalid')
    if (student_user.registration_status or 'draft') != 'submitted':
        raise WorkflowError('Student registration is not awaiting review.', 'invalid')
    # Explicit role exclusion: only a Panel/Adviser account acting as this
    # student's assigned adviser may decide. Department Head, Dean, and
    # Admin accounts are never an additional approval stage here, even if
    # stale faculty flags are present.
    if not has_role(adviser_user, 'panel') or is_admin(adviser_user):
        raise WorkflowError('Only the assigned Adviser (Panel/Adviser account) may review student registration.', 'forbidden')
    if getattr(adviser_user, 'pk', None) == getattr(student_user, 'pk', None):
        raise WorkflowError('You cannot approve your own registration.', 'forbidden')
    faculty = get_faculty_profile(adviser_user)
    if not faculty:
        raise WorkflowError('Only an Adviser/Panel account can review student registration.', 'forbidden')
    # No panel-registration (defense participation) check here: reviewing
    # an assigned student's Academic Registration is the first workflow
    # stage and requires only the assigned-Adviser relationship below.
    assigned = getattr(student_user, 'registration_adviser', None)
    if assigned is None:
        raise WorkflowError('This registration has no assigned Adviser. The student must resubmit and select an Adviser.', 'invalid')
    if assigned.facultyID != faculty.facultyID:
        raise WorkflowError('Only the assigned Adviser may review this student registration.', 'forbidden')
    # Cross-department Advisers review their assigned students regardless
    # of department; assignment (above), not department, is the authority.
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
           'registration', '/user/academic-registration', {'status': decision, 'attempt': getattr(student_user, 'registration_attempts', 0)})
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
        'legacy_exempt': bool(getattr(user, 'registration_legacy_exempt', False)),
        'attempts': int(getattr(user, 'registration_attempts', 0) or 0),
        'review_key': student_registration_review_key(user),
    }


SIGNATURE_MAX_BYTES = 5 * 1024 * 1024
SIGNATURE_FORMATS = ('png', 'jpeg', 'gif', 'webp')


def _signature_magic_format(head):
    """Identify an image by magic bytes; None when unrecognized."""
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if head.startswith(b'\xff\xd8\xff'):
        return 'jpeg'
    if head.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if len(head) >= 12 and head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'webp'
    return None


def validate_signature_image(file_obj):
    """Validate an uploaded signature by actual content, not metadata.

    Requires a non-empty file <= 5 MB whose magic bytes identify a PNG,
    JPEG, GIF, or WEBP image (client content-type/extension alone are
    never trusted). Require the same visible ink as signed form exports.
    Returns (format, bytes).
    """
    if not file_obj:
        raise WorkflowError('An e-signature image is required.', 'signature_required')
    size = getattr(file_obj, 'size', None)
    if size is not None and size > SIGNATURE_MAX_BYTES:
        raise WorkflowError('Signature image must be 5 MB or smaller.', 'invalid')
    try:
        file_obj.seek(0)
        content = file_obj.read()
    except Exception:
        raise WorkflowError('Signature image could not be read.', 'invalid')
    finally:
        try:
            file_obj.seek(0)
        except Exception:
            pass
    if not content:
        raise WorkflowError('Signature image is empty.', 'invalid')
    if len(content) > SIGNATURE_MAX_BYTES:
        raise WorkflowError('Signature image must be 5 MB or smaller.', 'invalid')
    detected = _signature_magic_format(content[:64])
    if detected is None:
        raise WorkflowError('Signature must be a PNG, JPG, GIF or WEBP image.', 'invalid')
    # Reject broken or blank images before they can become approval snapshots.
    try:
        from PIL import Image
        from .official_forms import signature_strip
        probe = Image.open(BytesIO(content))
        if probe.width * probe.height > 12_000_000:
            raise WorkflowError('Signature exceeds 12 megapixels. Resize it before uploading.', 'invalid')
        probe.verify()
        pil_format = (probe.format or '').lower()
        pil_format = 'jpeg' if pil_format == 'jpg' else pil_format
        if pil_format and pil_format != detected:
            raise WorkflowError('Signature image content does not match its format.', 'invalid')
        signature_strip(content, 120, 30)
    except WorkflowError:
        raise
    except Exception as exc:
        raise WorkflowError('Upload a readable signature with visible ink.', 'invalid') from exc
    return detected, content


@transaction.atomic
def submit_panel_registration(user, data, signature_file=None):
    if not has_role(user, 'panel'):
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
    # Approved (including Admin-provisioned ADMIN_CREATED) registrations are
    # final eligibility records and must never be downgraded by a resubmit.
    if reg.status == 'approved':
        raise WorkflowError('Your panel registration is already approved.', 'invalid')
    reg.full_name = full_name_value
    reg.email = email
    reg.department = department
    if signature_file is not None:
        # Validate by actual image content (magic bytes + decode), then
        # store under a sanitized server-side name (never the client name).
        detected, content = validate_signature_image(signature_file)
        ext = '.jpg' if detected == 'jpeg' else f'.{detected}'
        from django.core.files.base import ContentFile
        safe_name = f'panel_{user.userID}_{uuid.uuid4().hex[:12]}{ext}'
        reg.signature.save(safe_name, ContentFile(content), save=False)
    if not reg.signature:
        # Centralized profile signature is the primary source now: copy its
        # bytes onto the registration record when no file was uploaded.
        profile_signature = _profile_signature_content(user)
        if profile_signature:
            from django.core.files.base import ContentFile
            reg.signature.save(profile_signature[0], ContentFile(profile_signature[1]), save=False)
    if not reg.signature:
        raise WorkflowError(
            'No signature is saved. Add your signature on your Profile page before submitting panel registration.',
            'signature_required',
        )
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
                            '/faculty/panel-registrations', {'panel_registration_id': reg.registrationID, 'user_id': user.userID})
    log_audit(user, 'panel_registration.submitted', target=reg,
              summary='Submitted panel registration.',
              metadata={'department': department, 'has_signature': bool(reg.signature)})
    return reg


def is_panel_registration_approved(user):
    if not has_role(user, 'panel'):
        return True
    reg = PanelRegistration.objects.filter(user=user).first()
    return bool(reg and reg.status == 'approved')


def panel_registration_eligibility(user):
    """Authoritative effective panel-registration status for a user.

    Frontends must rely on this instead of guessing from activation/role
    flags. Admin-created accounts receive an approved ADMIN_CREATED record;
    self-registered panel accounts stay pending Department Head approval.
    """
    if user is None:
        return {
            'applicable': False, 'eligible': False, 'state': 'not_applicable',
            'has_registration': False, 'registration_status': None,
            'registration_source': None, 'is_admin_created': False,
            'requires_approval': False, 'message': '',
        }
    from . import rbac as _rbac
    if 'panel' not in _rbac.get_assigned_roles(user):
        return {
            'applicable': False, 'eligible': True, 'state': 'not_applicable',
            'has_registration': False, 'registration_status': None,
            'registration_source': None, 'is_admin_created': False,
            'requires_approval': False, 'message': '',
        }
    if not getattr(user, 'is_active', False):
        # Deactivated/suspended accounts cannot sign in or participate. This
        # is an account-state fact, not a registration decision: never
        # report an inactive account as approved/eligible.
        reg = PanelRegistration.objects.filter(user=user).first()
        return {
            'applicable': True, 'eligible': False, 'state': 'suspended',
            'has_registration': bool(reg),
            'registration_id': reg.registrationID if reg else None,
            'registration_status': reg.status if reg else None,
            'registration_source': (reg.registration_source or 'SELF_REGISTERED') if reg else None,
            'is_admin_created': False, 'requires_approval': False,
            'decision_reason': (reg.decision_reason or '') if reg else '',
            'message': 'Your account is inactive. Contact your Department Head or the administrator before accepting panel invitations.',
        }
    reg = PanelRegistration.objects.filter(user=user).first()
    if not reg:
        return {
            'applicable': True, 'eligible': False, 'state': 'incomplete',
            'has_registration': False, 'registration_status': None,
            'registration_source': None, 'is_admin_created': False,
            'requires_approval': True,
            'message': 'Your panel registration is incomplete. Complete and submit it for Department Head approval.',
        }
    source = reg.registration_source or 'SELF_REGISTERED'
    approved = reg.status == 'approved'
    admin_created = approved and source == 'ADMIN_CREATED'
    messages = {
        'approved': 'Your panel registration is approved. You may accept panel invitations and review defenses.',
        'submitted': 'Your panel registration is awaiting Department Head approval. You can decline invitations with a reason, but cannot accept them yet.',
        'pending': 'Your panel registration is awaiting Department Head approval. You can decline invitations with a reason, but cannot accept them yet.',
        'draft': 'Your panel registration is incomplete. Submit it for Department Head approval before accepting invitations.',
        'rejected': 'Your panel registration was rejected by the Department Head. Contact your Department Head for guidance.',
        'revision_required': 'Your panel registration was returned for revision. Update and resubmit it for Department Head approval.',
    }
    return {
        'applicable': True,
        'eligible': approved,
        'state': 'approved' if approved else (reg.status or 'draft'),
        'has_registration': True,
        'registration_id': reg.registrationID,
        'registration_status': reg.status,
        'registration_source': source,
        'is_admin_created': admin_created,
        'requires_approval': not approved,
        'decision_reason': reg.decision_reason or '',
        'message': messages.get(reg.status, 'Your panel registration must be approved by the Department Head.'),
    }


def ensure_panel_registration_approved(user):
    if not is_panel_registration_approved(user):
        raise WorkflowError('Panel registration must be approved by the Department Head before participating in defenses.', 'panel_registration_required')


@transaction.atomic
def review_panel_registration(registration, actor, decision, reason=''):
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid decision.', 'invalid')
    if is_admin(actor) or not can_manage_department(actor, registration.department):
        raise WorkflowError('You cannot review panel registrations outside your department scope.', 'forbidden')
    if registration.status != 'submitted':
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
           'panel_registration', '/panel/dashboard', {'status': decision})
    log_audit(actor, f'panel_registration.{decision}', target=registration,
              summary=f'Panel registration {decision}.',
              metadata={'user_id': registration.user_id, 'reason': registration.decision_reason})
    return registration


# ---------------------------------------------------------------------------
# Reconciliation of pre-existing Admin-created Panel accounts
#
# Older Admin-provisioned Panel/Adviser accounts may have been created before
# PanelRegistration records were provisioned with the account. Eligibility is
# never inferred from role/activation flags: only the recorded account-creation
# audit evidence (Admin actor + panel account type + linked Faculty identity)
# can mark such an account as approved. Public/self-registered applicants,
# declined/suspended/revoked accounts and unrelated accounts are never
# approved by this reconciliation.
# ---------------------------------------------------------------------------

def _audit_actor_was_admin(actor):
    """Whether the recorded actor held the Admin role when it acted.

    Deliberately ignores the actor's *current* activation state: the audit
    row is historical evidence, and a later deactivation must not erase it.
    """
    if actor is None:
        return False
    if has_role(actor, 'admin'):
        return True
    return bool(getattr(actor, 'is_staff', False) or getattr(actor, 'is_superuser', False))


def _panel_account_creation_evidence(user):
    """Latest Admin ``user.create`` audit row that provisioned this account.

    Returns ``(row, reason)``. ``row`` is only returned when the evidence is
    reliable: an Admin actor, ``account_type=panel`` metadata and a Faculty
    roster identity that matches the Faculty record currently linked to the
    account. UserAccount IDs are reused after deletion, so the Faculty link is
    required to prove the audit row refers to this account and not an
    unrelated predecessor.
    """
    rows = list(
        AuditLog.objects.filter(
            action='user.create', target_type='users.useraccount',
            target_id=str(user.userID),
        ).select_related('actor').order_by('logID')
    )
    panel_rows = [
        row for row in rows
        if ((row.metadata or {}).get('account_type') or '').strip().lower() == 'panel'
    ]
    if not panel_rows:
        return None, 'No recorded Admin creation of a panel account.'
    latest = panel_rows[-1]
    if not _audit_actor_was_admin(latest.actor):
        return None, 'The recorded creator of this panel account was not an Admin.'
    roster_id = (latest.metadata or {}).get('faculty_roster_id')
    linked = get_faculty_profile(user)
    if not roster_id or not linked or int(linked.facultyID) != int(roster_id):
        return None, 'The creation audit cannot be tied to this account\'s current Faculty profile.'
    return latest, ''


def reconcile_admin_created_panel_registrations(actor=None, apply=False, user_ids=None):
    """Provision approved ADMIN_CREATED PanelRegistrations for legacy accounts.

    Idempotent and safe to rerun. Only accounts with reliable audit evidence
    are reconciled. Ambiguous or unverifiable accounts are reported and left
    untouched for an Admin to review. Never performs academic approvals and
    never alters existing registrations, profiles, signatures, assignments,
    invitations or decisions.
    """
    if actor is not None and not is_admin(actor):
        raise WorkflowError('Only an Admin may reconcile panel registrations.', 'forbidden')
    wanted = None
    if user_ids:
        try:
            wanted = {int(value) for value in user_ids}
        except (TypeError, ValueError):
            raise WorkflowError('user_ids must be a list of account IDs.', 'invalid')
    result = {
        'dry_run': not apply,
        'summary': {
            'would_create': 0, 'created': 0, 'already_registered': 0,
            'skipped': 0, 'ambiguous': 0,
        },
        'candidates': [], 'skipped': [], 'ambiguous': [],
    }
    panel_users = UserAccount.objects.filter(
        Q(account_type='panel') | Q(is_faculty=True)
        | Q(role_assignments__role='panel', role_assignments__revoked_at__isnull=True),
    ).select_related('faculty_profile').order_by('userID')
    from . import rbac as _rbac
    for user in panel_users:
        if 'panel' not in _rbac.get_assigned_roles(user):
            continue
        if wanted is not None and user.userID not in wanted:
            continue
        existing = PanelRegistration.objects.filter(user=user).first()
        if existing is not None:
            result['summary']['already_registered'] += 1
            continue
        entry = {
            'user_id': user.userID, 'email': user.email,
            'department': user.department or '',
        }
        if not user.is_active:
            entry['reason'] = 'Account is inactive/suspended.'
            result['skipped'].append(entry)
            continue
        pending = PendingRegistration.objects.filter(email__iexact=user.email).order_by('-created_at').first()
        if pending is not None:
            # A public application (including a declined one) owns this email:
            # never turn it into an approved panel registration here.
            entry['reason'] = f'Public registration history exists ({pending.status}).'
            entry['pending_id'] = pending.pendingID
            result['skipped'].append(entry)
            continue
        # A submitted or returned registration that no longer exists must not
        # be silently re-approved (revoked/withdrawn history is preserved).
        if AuditLog.objects.filter(
            action__in=(
                'panel_registration.submitted', 'panel_registration.rejected',
                'panel_registration.revision_required',
            ),
            metadata__user_id=user.userID,
        ).exists():
            entry['reason'] = 'Prior panel registration submission or return history exists.'
            result['skipped'].append(entry)
            continue
        evidence, reason = _panel_account_creation_evidence(user)
        if evidence is None:
            entry['reason'] = reason
            result['ambiguous'].append(entry)
            continue
        faculty = get_faculty_profile(user)
        entry['faculty_id'] = faculty.facultyID if faculty else None
        entry['evidence_log_id'] = evidence.logID
        if not apply:
            result['summary']['would_create'] += 1
            result['candidates'].append(entry)
            continue
        now = timezone.now()
        registration = PanelRegistration.objects.create(
            user=user,
            faculty=faculty,
            full_name=full_name(user) or user.email,
            email=user.email,
            department=user.department or getattr(faculty, 'department', '') or '',
            status='approved',
            registration_source='ADMIN_CREATED',
            submitted_at=evidence.created_at,
            reviewed_by=actor,
            reviewed_at=now,
            decision_reason='',
        )
        log_audit(
            actor, 'panel_registration.reconciled', target=registration,
            summary=f'Reconciled legacy Admin-created panel account {user.email}.',
            metadata={
                'user_id': user.userID, 'registration_id': registration.registrationID,
                'registration_source': 'ADMIN_CREATED',
                'evidence_audit_id': evidence.logID,
                'evidence_actor_id': evidence.actor_id,
                'evidence_faculty_roster_id': (evidence.metadata or {}).get('faculty_roster_id'),
                'method': 'admin_created_account_reconciliation',
            },
        )
        log_audit(
            actor, 'panel_registration.approved', target=registration,
            summary=f'PanelRegistration approved by Admin-account reconciliation for {user.email}.',
            metadata={
                'user_id': user.userID, 'registration_id': registration.registrationID,
                'registration_source': 'ADMIN_CREATED',
                'approval_method': 'admin_created_account_reconciliation',
                'academic_approval': False,
            },
        )
        entry['registration_id'] = registration.registrationID
        result['summary']['created'] += 1
        result['candidates'].append(entry)
    result['summary']['skipped'] = len(result['skipped'])
    result['summary']['ambiguous'] = len(result['ambiguous'])
    return result


# ---------------------------------------------------------------------------
# Pre-account pending registrations (public student / panel applications)
#
# New student and panel applicants submit through the public registration
# pages *before* any UserAccount exists. Approval by the assigned Adviser
# (student) or the Department Head of the selected department (panel)
# creates the real account — with the password hash captured at submission,
# the linked proponent / PanelRegistration records and the e-signature —
# inside one transaction. Rejection / revision requests never create an
# account. Applicants use their original credentials for restricted access.
# ---------------------------------------------------------------------------

PENDING_DECISIONS = {
    'approve': 'approved', 'approved': 'approved',
    'reject': 'rejected', 'rejected': 'rejected',
    'revision': 'revision_required', 'revision_required': 'revision_required',
    'request_revision': 'revision_required', 'revise': 'revision_required',
}


def _normalize_pending_decision(decision):
    normalized = PENDING_DECISIONS.get((decision or '').strip().lower())
    if not normalized:
        raise WorkflowError('Invalid registration decision.', 'invalid')
    return normalized


def _validate_pending_credentials(data, require=True):
    password = data.get('password') or ''
    if not isinstance(password, str) or len(password) > 4096:
        raise WorkflowError('Enter a valid password.', 'invalid')
    if not password:
        if require:
            raise WorkflowError('Password is required.', 'invalid')
        return None
    re_password = (
        data.get('re_password') or data.get('password_confirm')
        or data.get('confirm_password') or ''
    )
    if (re_password or '') != password:
        raise WorkflowError('Passwords do not match.', 'invalid')
    try:
        validate_password(password)
    except ValidationError as exc:
        raise WorkflowError(' '.join(exc.messages), 'invalid')
    return password


def _resolve_pending_department(value):
    value = (value or '').strip()
    if not value:
        raise WorkflowError('Department is required.', 'invalid')
    departments = list(Department.objects.all())
    for department in departments:
        if departments_match(value, department.name, departments) or departments_match(value, department.code, departments):
            return department
    raise WorkflowError('Select a valid department.', 'invalid')


def _validate_pending_email(email):
    email = (email or '').strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        raise WorkflowError('A valid email address is required.', 'invalid')
    return email


def _pending_email_available(email, exclude_pending_id=None):
    # Historical declines for the same email must not block the current
    # application's own resubmission, or allow an anonymous replacement.
    current = PendingRegistration.for_sign_in(email)
    if (current and current.pk != exclude_pending_id) or UserAccount.objects.filter(email__iexact=email).exists():
        raise WorkflowError('Unable to use this email address.', 'conflict')


def _normalize_pending_proponents(value, lead_name, lead_email):
    rows = []
    if isinstance(value, str):
        value = [value]
    for item in value or []:
        if isinstance(item, dict):
            name = (item.get('name') or '').strip()
            email = (item.get('email') or '').strip()
            student_number = (item.get('student_number') or '').strip()
            is_lead = bool(item.get('is_lead'))
        else:
            name, email, student_number, is_lead = str(item or '').strip(), '', '', False
        if not name:
            continue
        if email and '@' not in email:
            raise WorkflowError('A proponent email address is invalid.', 'invalid')
        rows.append({'name': name, 'email': email, 'student_number': student_number, 'is_lead': is_lead})
    lead_name = (lead_name or '').strip()
    if lead_name and not any(_normalize(r['name']) == _normalize(lead_name) for r in rows):
        rows.insert(0, {'name': lead_name, 'email': lead_email or '', 'student_number': '', 'is_lead': True})
    if not rows:
        raise WorkflowError('At least one proponent is required.', 'invalid')
    # Exactly one lead: the first flagged proponent wins; otherwise the
    # registering student (matched by name), falling back to the first row.
    lead_index = next((i for i, r in enumerate(rows) if r['is_lead']), None)
    if lead_index is None:
        lead_index = next(
            (i for i, r in enumerate(rows) if _normalize(r['name']) == _normalize(lead_name)), 0,
        )
    for i, row in enumerate(rows):
        row['is_lead'] = (i == lead_index)
    return rows


def _split_full_name(full_name):
    parts = (full_name or '').strip().split()
    if not parts:
        return '', ''
    if len(parts) == 1:
        return parts[0], ''
    return parts[0], ' '.join(parts[1:])


def serialize_pending_registration(pending):
    if not pending:
        return None
    adviser = getattr(pending, 'adviser', None) if pending.adviser_id else None
    return {
        'pending_id': pending.pendingID,
        'id': pending.pendingID,
        'kind': pending.kind,
        'status': pending.status,
        'first_name': pending.first_name or '',
        'last_name': pending.last_name or '',
        'full_name': pending.full_name or f'{pending.first_name} {pending.last_name}'.strip(),
        'email': pending.email or '',
        'department': pending.department or '',
        'adviser_id': adviser.facultyID if adviser else None,
        'adviser_name': adviser.name if adviser else '',
        'proponents': pending.proponents or [],
        'proponent_count': len(pending.proponents or []),
        'has_signature': bool(pending.signature),
        'signature_url': (
            f'/api/registration/public/panel/{pending.pendingID}/signature/'
            if pending.kind == 'panel' and pending.signature else None
        ),
        'submitted_at': pending.submitted_at.isoformat() if pending.submitted_at else None,
        'reviewed_at': pending.reviewed_at.isoformat() if pending.reviewed_at else None,
        'reviewed_by_id': pending.reviewed_by_id,
        'decision_reason': pending.decision_reason or '',
        'reason': pending.decision_reason or '',
        'attempts': int(pending.attempts or 0),
        'created_user_id': pending.created_user_id,
        'created_at': pending.created_at.isoformat() if pending.created_at else None,
        'updated_at': pending.updated_at.isoformat() if pending.updated_at else None,
        'review_key': pending_registration_review_key(pending),
    }


@transaction.atomic
def submit_pending_student_registration(data):
    """Create a pending student application. Creates NO UserAccount."""
    data = data or {}
    first_name = (data.get('first_name') or '').strip()
    last_name = (data.get('last_name') or '').strip()
    if not first_name or not last_name:
        raise WorkflowError('First and last name are required.', 'invalid')
    email = _validate_pending_email(data.get('email'))
    password = _validate_pending_credentials(data, require=True)
    department = _resolve_pending_department(
        data.get('department') or data.get('registration_department'),
    )
    adviser = validate_registration_adviser(
        data.get('adviser_id') or data.get('faculty_id') or data.get('registration_adviser_id'),
    )
    proponents = _normalize_pending_proponents(
        data.get('proponents') or [], f'{first_name} {last_name}', email,
    )
    password_hash = make_password(password)
    _pending_email_available(email)
    try:
        with transaction.atomic():
            pending = PendingRegistration.objects.create(
                kind='student', first_name=first_name, last_name=last_name,
                full_name=f'{first_name} {last_name}'.strip(), email=email,
                password_hash=password_hash,
                department=department.name, adviser=adviser, proponents=proponents,
                status='submitted', submitted_at=timezone.now(), attempts=1,
            )
    except IntegrityError:
        raise WorkflowError(
            'This email address is already reserved by a pending registration.', 'conflict',
        )
    notify(adviser.user, 'Student registration submitted',
           f'{pending.full_name or email} submitted a registration and selected you as Adviser.',
           'registration', '/panel/registrations', {'pending_registration_id': pending.pendingID, 'kind': 'student'})
    log_audit(None, 'pending_registration.submitted', target=pending,
              summary='Submitted pending student registration.',
              metadata={'kind': 'student', 'department': department.name,
                        'adviser_id': adviser.facultyID, 'proponent_count': len(proponents), 'attempt': 1})
    return pending


@transaction.atomic
def submit_pending_panel_registration(data, signature_file=None):
    """Create a pending panel application. Creates NO UserAccount."""
    data = data or {}
    full_name_value = (data.get('full_name') or '').strip()
    first_name = (data.get('first_name') or '').strip()
    last_name = (data.get('last_name') or '').strip()
    if full_name_value and not first_name:
        first_name, derived_last = _split_full_name(full_name_value)
        last_name = last_name or derived_last
    if not full_name_value:
        full_name_value = f'{first_name} {last_name}'.strip()
    if not full_name_value:
        raise WorkflowError('Full name is required.', 'invalid')
    email = _validate_pending_email(data.get('email'))
    password = _validate_pending_credentials(data, require=True)
    department = _resolve_pending_department(data.get('department'))
    # Signature is required pre-account (no profile signature exists yet);
    # validate by content before persisting anything.
    detected, content = validate_signature_image(signature_file)
    password_hash = make_password(password)
    _pending_email_available(email)
    try:
        with transaction.atomic():
            pending = PendingRegistration.objects.create(
                kind='panel', first_name=first_name, last_name=last_name,
                full_name=full_name_value, email=email,
                password_hash=password_hash,
                department=department.name, proponents=[],
                status='submitted', submitted_at=timezone.now(), attempts=1,
            )
            from django.core.files.base import ContentFile
            ext = '.jpg' if detected == 'jpeg' else f'.{detected}'
            pending.signature.save(
                f'pending_{pending.pendingID}_{uuid.uuid4().hex[:12]}{ext}',
                ContentFile(content), save=False,
            )
            pending.save(update_fields=['signature'])
    except IntegrityError:
        raise WorkflowError(
            'This email address is already reserved by a pending registration.', 'conflict',
        )
    notify_registration_heads(department.name, 'Panel registration submitted',
                            f'{full_name_value} submitted a panel registration for {department.name}.',
                            '/faculty/pending-panel-registrations', {'pending_registration_id': pending.pendingID, 'kind': 'panel'})
    log_audit(None, 'pending_registration.submitted', target=pending,
              summary='Submitted pending panel registration.',
              metadata={'kind': 'panel', 'department': department.name, 'attempt': 1})
    return pending


@transaction.atomic
def resubmit_pending_registration(pending, data, signature_file=None):
    """Correct a revision-required / rejected application and resubmit it.

    The pending row (and its history via audit) is preserved; the assigned
    Adviser relationship for students is unchanged.
    """
    data = data or {}
    if pending.status not in ('revision_required', 'rejected'):
        raise WorkflowError(
            'Only a revision-required or rejected registration can be corrected and resubmitted.',
            'invalid',
        )
    previous_status = pending.status
    email = _validate_pending_email(data.get('email') or pending.email)
    password = _validate_pending_credentials(data, require=False)
    _pending_email_available(email, exclude_pending_id=pending.pk)
    if pending.kind == 'student':
        first_name = (data.get('first_name') or pending.first_name or '').strip()
        last_name = (data.get('last_name') or pending.last_name or '').strip()
        if not first_name or not last_name:
            raise WorkflowError('First and last name are required.', 'invalid')
        if data.get('department') or data.get('registration_department'):
            department = _resolve_pending_department(
                data.get('department') or data.get('registration_department'),
            )
            pending.department = department.name
        if data.get('proponents'):
            pending.proponents = _normalize_pending_proponents(
                data.get('proponents'), f'{first_name} {last_name}', email,
            )
        pending.first_name, pending.last_name = first_name, last_name
        pending.full_name = f'{first_name} {last_name}'.strip()
        pending.email = email
    else:
        full_name_value = (data.get('full_name') or pending.full_name or '').strip()
        first_name = (data.get('first_name') or pending.first_name or '').strip()
        last_name = (data.get('last_name') or pending.last_name or '').strip()
        if full_name_value and not (data.get('first_name') or ''):
            first_name, derived_last = _split_full_name(full_name_value)
            last_name = (data.get('last_name') or derived_last or '').strip()
        if not full_name_value:
            full_name_value = f'{first_name} {last_name}'.strip()
        if not full_name_value:
            raise WorkflowError('Full name is required.', 'invalid')
        if data.get('department'):
            pending.department = _resolve_pending_department(data.get('department')).name
        if signature_file is not None:
            detected, content = validate_signature_image(signature_file)
            from django.core.files.base import ContentFile
            ext = '.jpg' if detected == 'jpeg' else f'.{detected}'
            pending.signature.save(
                f'pending_{pending.pendingID}_{uuid.uuid4().hex[:12]}{ext}',
                ContentFile(content), save=False,
            )
        if not pending.signature:
            raise WorkflowError('An e-signature image is required.', 'signature_required')
        pending.first_name, pending.last_name = first_name, last_name
        pending.full_name, pending.email = full_name_value, email
    if password:
        pending.password_hash = make_password(password)
    pending.attempts = (pending.attempts or 0) + 1
    pending.status = 'submitted'
    pending.submitted_at = timezone.now()
    pending.reviewed_by = None
    pending.reviewed_at = None
    pending.decision_reason = ''
    pending.save()
    if pending.kind == 'student' and pending.adviser_id and pending.adviser.user:
        notify(pending.adviser.user, 'Student registration resubmitted',
               f'{pending.full_name or pending.email} corrected and resubmitted their registration.',
               'registration', '/panel/registrations', {'pending_registration_id': pending.pendingID, 'kind': 'student'})
    elif pending.kind == 'panel':
        notify_registration_heads(pending.department, 'Panel registration resubmitted',
                                f'{pending.full_name or pending.email} corrected and resubmitted their panel registration.',
                                '/faculty/pending-panel-registrations', {'pending_registration_id': pending.pendingID, 'kind': 'panel'})
    log_audit(None, 'pending_registration.resubmitted', target=pending,
              summary='Resubmitted pending registration after revision request.',
              metadata={'kind': pending.kind, 'attempt': pending.attempts, 'previous_status': previous_status})
    return pending


def pending_student_queue(adviser_user):
    """Pending student applications assigned to this Adviser only."""
    if not has_role(adviser_user, 'panel'):
        raise WorkflowError('Only an assigned Adviser (Panel/Adviser account) may view student registrations.', 'forbidden')
    faculty = get_faculty_profile(adviser_user)
    if not faculty:
        raise WorkflowError('Only an Adviser/Panel account can view student registrations.', 'forbidden')
    return PendingRegistration.objects.filter(
        kind='student', adviser=faculty,
    ).select_related('adviser', 'reviewed_by', 'created_user')


def registration_heads(department):
    """Use the same department aliases and program scope as the review check."""
    heads = UserAccount.objects.filter(is_active=True).filter(
        Q(account_type='department_head') | Q(is_headdept=True) | Q(is_department_head=True)
        | Q(role_assignments__role='department_head', role_assignments__revoked_at__isnull=True)
    ).distinct()
    return [head for head in heads if not is_admin(head) and can_manage_department(head, department)]


def notify_registration_heads(department, title, message, link, metadata):
    for head in registration_heads(department):
        notify(head, title, message, 'registration', link, metadata)


def pending_panel_queue(actor):
    """Pending panel applications for the actor's Department Head scope.

    Admin may monitor the full queue but cannot decide applications (see
    ``review_pending_registration``); Department Heads see only their own
    department's applications.
    """
    qs = PendingRegistration.objects.filter(kind='panel').select_related(
        'reviewed_by', 'created_user',
    )
    if is_admin(actor):
        return qs
    if not is_department_head(actor):
        raise WorkflowError('Department scope is restricted to Department Heads.', 'forbidden')
    departments = list(Department.objects.all())
    values = set()
    for scope in [user_department(actor)] + list(getattr(actor, 'program_scope', None) or []):
        values.update(matching_department_values(scope, departments))
    return qs.filter(department__in=values)


def _create_student_account_from_pending(pending, reviewer):
    if UserAccount.objects.filter(email__iexact=pending.email).exists():
        raise WorkflowError('An account with this email already exists.', 'conflict')
    now = timezone.now()
    user = UserAccount(
        email=pending.email.lower(), password=pending.password_hash,
        first_name=pending.first_name, last_name=pending.last_name,
        account_type='student', is_student=True, is_faculty=False,
        is_department_head=False, is_headdept=False, is_dean=False,
        is_staff=False, is_superuser=False, is_active=True,
        department=pending.department,
        registration_status='approved',
        registration_legacy_exempt=False,
        registration_department=pending.department,
        registration_submitted_at=pending.submitted_at or pending.created_at,
        registration_approved_at=now, registration_reviewed_by=reviewer,
        registration_reason='', registration_adviser=pending.adviser,
        registration_attempts=pending.attempts or 1,
    )
    user.save()
    for idx, proponent in enumerate(pending.proponents or []):
        StudentProponent.objects.create(
            student=user, name=proponent.get('name', ''),
            email=proponent.get('email', '') or '',
            student_number=proponent.get('student_number', '') or '',
            is_lead=bool(proponent.get('is_lead')), order=idx,
        )
    return user


def _create_panel_account_from_pending(pending, reviewer):
    if UserAccount.objects.filter(email__iexact=pending.email).exists():
        raise WorkflowError('An account with this email already exists.', 'conflict')
    if not pending.signature:
        raise WorkflowError('An e-signature image is required.', 'signature_required')
    first_name = pending.first_name or ''
    last_name = pending.last_name or ''
    if not first_name or not last_name:
        derived_first, derived_last = _split_full_name(pending.full_name)
        first_name = first_name or derived_first
        last_name = last_name or derived_last
    full_name_value = pending.full_name or f'{first_name} {last_name}'.strip()
    try:
        pending.signature.seek(0)
        content = pending.signature.read()
    except Exception:
        raise WorkflowError('The submitted signature could not be read.', 'invalid')
    if not content:
        raise WorkflowError('The submitted signature could not be read.', 'invalid')
    user = UserAccount(
        email=pending.email.lower(), password=pending.password_hash,
        first_name=first_name, last_name=last_name,
        account_type='panel', is_student=False, is_faculty=True,
        is_department_head=False, is_headdept=False, is_dean=False,
        is_staff=False, is_superuser=False, is_active=True,
        department=pending.department,
    )
    user.save()
    from django.core.files.base import ContentFile
    ext = os.path.splitext(pending.signature.name or '')[1].lower() or '.png'
    if ext not in ('.png', '.jpg', '.jpeg', '.gif', '.webp'):
        ext = '.png'
    reg = PanelRegistration(
        user=user, full_name=full_name_value, email=pending.email.lower(),
        department=pending.department, status='approved',
        registration_source='SELF_REGISTERED',
        submitted_at=pending.submitted_at or pending.created_at,
        reviewed_by=reviewer, reviewed_at=timezone.now(), decision_reason='',
    )
    reg.signature.save(
        f'panel_{user.userID}_{uuid.uuid4().hex[:12]}{ext}',
        ContentFile(content), save=False,
    )
    reg.save()
    # Link an existing unlinked Faculty record of the same name when one
    # exists; otherwise create/link the panel account's Faculty profile.
    # The post_save signal already created a linked Faculty profile for this
    # new panel account, so remove that placeholder before linking the
    # pre-existing record (Faculty.user is OneToOne).
    faculty = Faculty.objects.filter(name__iexact=full_name_value, user__isnull=True).first()
    if faculty:
        Faculty.objects.filter(user=user).delete()
        faculty.user = user
        faculty.department = pending.department or faculty.department
        faculty.save(update_fields=['user', 'department'])
    faculty = ensure_faculty_profile_for_registration(reg)
    if faculty and reg.faculty_id != faculty.facultyID:
        reg.faculty = faculty
        reg.save(update_fields=['faculty'])
    # Keep the centralized profile signature in sync so profile/approval
    # signature snapshots use the registered e-signature.
    user.signature.save(
        f'profile_{user.userID}_{uuid.uuid4().hex[:12]}{ext}',
        ContentFile(content), save=False,
    )
    user.save(update_fields=['signature'])
    return user


@transaction.atomic
def review_pending_registration(pending, actor, decision, reason=''):
    """Approve / reject / request revision for a pending registration.

    Approval atomically creates the UserAccount (and linked records);
    rejection and revision requests never create an account. Only the
    assigned Adviser (student) or the Department Head of the selected
    department (panel) may decide.
    """
    decision = _normalize_pending_decision(decision)
    pending = PendingRegistration.objects.select_for_update().get(pk=pending.pk)
    if (is_admin(actor) or getattr(actor, 'is_staff', False)
            or getattr(actor, 'is_superuser', False) or not actor.is_active):
        raise WorkflowError('Only the assigned academic reviewer may decide.', 'forbidden')
    if pending.status != 'submitted':
        raise WorkflowError('This registration is not awaiting review.', 'invalid')
    if pending.kind == 'student':
        if not has_role(actor, 'panel'):
            raise WorkflowError('Only the assigned Adviser (Panel/Adviser account) may review student registrations.', 'forbidden')
        faculty = get_faculty_profile(actor)
        if not faculty:
            raise WorkflowError('Only an Adviser/Panel account can review student registrations.', 'forbidden')
        if not pending.adviser_id or pending.adviser_id != faculty.facultyID:
            raise WorkflowError('Only the assigned Adviser may review this student registration.', 'forbidden')
    else:
        if not can_manage_department(actor, pending.department):
            raise WorkflowError('You cannot review panel registrations outside your department scope.', 'forbidden')
    if decision != 'approved' and not (reason or '').strip():
        raise WorkflowError('A reason is required when returning a registration.', 'reason_required')
    created_user = None
    if decision == 'approved':
        if pending.kind == 'student':
            created_user = _create_student_account_from_pending(pending, actor)
        else:
            created_user = _create_panel_account_from_pending(pending, actor)
    pending.status = decision
    pending.decision_reason = '' if decision == 'approved' else reason.strip()
    pending.reviewed_by = actor
    pending.reviewed_at = timezone.now()
    if created_user is not None:
        pending.created_user = created_user
    pending.save(update_fields=[
        'status', 'decision_reason', 'reviewed_by', 'reviewed_at', 'created_user',
    ])
    log_audit(actor, f'pending_registration.{decision}', target=pending,
              summary=f'Pending {pending.kind} registration {decision}.',
              metadata={'kind': pending.kind, 'reason': pending.decision_reason,
                        'user_id': created_user.userID if created_user else None})
    if created_user is not None:
        link = '/user' if pending.kind == 'student' else '/panel/dashboard'
        notify(created_user, 'Registration approved',
               f'Your RKIVE {pending.kind} registration was approved. You can now sign in.',
               'registration', link, {'pending_registration_id': pending.pendingID, 'kind': pending.kind})
    return pending


def ensure_faculty_profile_for_registration(registration):
    # ensure Faculty exists and is linked for approved panel accounts
    user = registration.user
    if not user:
        return None
    from .services import ensure_faculty_profile
    if not has_role(user, 'panel'):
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
    eligibility = panel_registration_eligibility(reg.user)
    return {
        'registration_id': reg.registrationID,
        'user_id': reg.user_id,
        'full_name': reg.full_name,
        'email': reg.email,
        'department': reg.department,
        'status': reg.status,
        'registration_source': reg.registration_source or 'SELF_REGISTERED',
        'effective_status': eligibility['state'],
        'eligible': eligibility['eligible'],
        'is_admin_created': eligibility['is_admin_created'],
        'requires_approval': eligibility['requires_approval'],
        'eligibility_message': eligibility['message'],
        'submitted_at': reg.submitted_at.isoformat() if reg.submitted_at else None,
        'reviewed_at': reg.reviewed_at.isoformat() if reg.reviewed_at else None,
        'decision_reason': reg.decision_reason or '',
        'has_signature': bool(reg.signature) or bool(getattr(reg.user, 'signature', None)),
        'signature_url': f'/api/registration/panel/{reg.registrationID}/signature/' if reg.signature else None,
        'review_key': None,
    }


def _queue_iso(value):
    return value.isoformat() if value else ''


def pending_registration_review_key(pending):
    if not pending or pending.status not in ('approved', 'rejected', 'revision_required'):
        return None
    return (
        f'pending:{pending.pendingID}:{int(pending.attempts or 0)}:'
        f'{pending.status}:{_queue_iso(pending.reviewed_at or pending.submitted_at)}'
    )


def student_registration_review_key(user):
    status = getattr(user, 'registration_status', '') or ''
    if not user or status not in ('approved', 'rejected', 'revision_required'):
        return None
    return (
        f'student:{user.userID}:{int(getattr(user, "registration_attempts", 0) or 0)}:'
        f'{status}:{_queue_iso(getattr(user, "registration_approved_at", None) or getattr(user, "registration_submitted_at", None))}'
    )


def nomination_review_key(nomination, user=None):
    """Per-reviewer key for a nomination once this reviewer has decided.

    Adviser and Department Head decisions are distinct contributions to the
    same nomination, so the key is role-aware. A pending/actionable item
    (awaiting that reviewer) returns ``None``.
    """
    if not nomination or not user or not getattr(user, 'is_authenticated', False):
        return None
    role = get_account_type(user) or ''
    status = nomination.status
    if status in ('draft', 'submitted', 'pending'):
        return None
    adviser_reviewed = bool(getattr(nomination, 'adviser_approved_at', None)) or (
        status in ('rejected', 'revision_required')
        and not getattr(nomination, 'adviser_approved_at', None)
    )
    dh_reviewed = status == 'approved' or (
        status in ('rejected', 'revision_required')
        and bool(getattr(nomination, 'adviser_approved_at', None))
    )
    base = f'nomination:{nomination.panelID}:{int(nomination.current_attempt or 1)}'
    if role == 'panel':
        if not is_nomination_adviser(user, nomination):
            return None
        if status in ('adviser_approved', 'panel_invited', 'replacement_required', 'approved') or (
            status in ('rejected', 'revision_required') and adviser_reviewed
        ):
            return (
                f'{base}:adviser:{status}:'
                f'{_queue_iso(nomination.adviser_approved_at or nomination.submitted_at or nomination.created_at)}'
            )
        return None
    if role == 'department_head':
        if not can_manage_department(user, nomination.department):
            return None
        if dh_reviewed:
            return (
                f'{base}:department_head:{status}:'
                f'{_queue_iso(nomination.department_head_approved_at or nomination.approved_at or nomination.submitted_at or nomination.created_at)}'
            )
    return None


def _user_approval_record(app, user_id, roles, actions=None):
    qs = DefenseApprovalRecord.objects.filter(
        application=app, actor_id=user_id, attempt=app.current_attempt,
        role__in=roles,
    )
    if actions:
        qs = qs.filter(action__in=actions)
    return qs.order_by('-created_at', '-recordID').first()


def application_review_key(app, user):
    """Stable per-reviewer key for reviewed/decided defense items.

    Pending/actionable work returns None.
    Keys change when a revision starts a new attempt so resubmitted items
    return to the active queue.
    """
    if not app or not user or not getattr(user, 'is_authenticated', False):
        return None
    role = get_account_type(user) or ''
    queue = f'{stage_of(app)}_defense'
    actor_id = user.userID
    if role == 'panel':
        faculty = get_faculty_profile(user)
        if not faculty:
            return None
        approval = PanelApproval.objects.filter(
            application=app, panelist=faculty, attempt=app.current_attempt,
            status__in=PANEL_DECIDED_STATUSES,
        ).order_by('-approvalID').first()
        if approval:
            return (
                f'application:{queue}:{app.applicationID}:{app.current_attempt}:panel:'
                f'{faculty.facultyID}:{approval.approvalID}:{_queue_iso(approval.decided_at)}'
            )
        if _can_act_as_adviser_for_app(user, app):
            rec = _user_approval_record(
                app, actor_id, ('panel',),
                actions=('adviser_endorsed', 'adviser_returned'),
            )
            if rec:
                return f'application:{queue}:{app.applicationID}:{app.current_attempt}:adviser:{rec.recordID}'
        return None
    if role == 'department_head':
        if not can_manage_department(user, app.department):
            return None
        rec = _user_approval_record(
            app, actor_id, ('department_head',),
            actions=('dh_recommended', 'dh_returned'),
        )
        if not rec:
            return None
        return f'application:{queue}:{app.applicationID}:{app.current_attempt}:dh:{rec.recordID}'
    if role == 'dean':
        rec = _user_approval_record(
            app, actor_id, ('dean',), actions=('dean_approved', 'dean_returned'),
        )
        if not rec:
            return None
        return f'application:{queue}:{app.applicationID}:{app.current_attempt}:dean:{rec.recordID}'
    return None


APPROVAL_STAGE_LABELS = {
    'draft': 'Draft',
    'student_submission': 'Student Submission',
    'adviser_endorsement': 'Adviser Endorsement',
    'panel_review': 'Panel Review / Approval',
    'department_head_recommendation': 'Department Head Recommendation',
    'dean_final_approval': 'Dean Final Approval',
    'approved': 'Approved - Dean Final Approval',
    'revision_required': 'Revision Required',
    'rejected': 'Rejected',
}


def application_approval_stage(app):
    """Current step in the immutable academic approval chain."""
    status = (getattr(app, 'status', '') or 'draft').lower()
    if status == 'draft':
        return 'draft'
    if status in ('submitted', 'pending'):
        return 'student_submission'
    if status == 'adviser_endorsed':
        return 'adviser_endorsement'
    if status == 'panel_review':
        if getattr(app, 'panel_review_completed_at', None):
            return 'department_head_recommendation'
        return 'panel_review'
    if status == 'recommended':
        return 'dean_final_approval'
    if status == 'approved':
        return 'approved'
    if status == 'rejected':
        return 'rejected'
    return 'revision_required'


def application_queue_meta(app, user):
    """Approval stage plus this reviewer's responsibility/action for cards."""
    stage = application_approval_stage(app)
    stage_label = APPROVAL_STAGE_LABELS.get(stage, stage.replace('_', ' ').title())
    status = (getattr(app, 'status', '') or 'draft').lower()
    meta = {
        'approval_stage': stage,
        'approval_stage_label': stage_label,
        'stage_chain': [
            'student_submission', 'adviser_endorsement', 'panel_review',
            'department_head_recommendation', 'dean_final_approval',
        ],
        'responsibility': '',
        'action': 'view',
        'action_label': 'View application',
    }
    if not user or not getattr(user, 'is_authenticated', False):
        return meta
    role = get_account_type(user) or ''
    faculty = get_faculty_profile(user)
    # A faculty member can also hold a department or dean role. Surface
    # their assigned task while it is still at the adviser or panel stage.
    assigned_task = (
        faculty and has_role(user, 'panel') and not is_admin(user) and (
            (status in ('submitted', 'pending') and _can_act_as_adviser_for_app(user, app))
            or (status == 'panel_review' and not app.panel_review_completed_at
                and _my_panelist_assignment(app, faculty))
        )
    ) if role != 'panel' else False
    if role == 'panel' or assigned_task:
        is_adviser = _can_act_as_adviser_for_app(user, app)
        assignment = None
        if faculty:
            assignment = PanelAssignment.objects.filter(
                application=app, panelist=faculty, attempt=app.current_attempt,
                is_active=True,
            ).order_by('-assignmentID').first()
        if is_adviser:
            if status in ('submitted', 'pending'):
                confirmations = panel_confirmations(app)
                if confirmations['pending'] or confirmations['declined']:
                    return {**meta, 'responsibility': 'Awaiting panel confirmations'}
                return {**meta, 'responsibility': 'Awaiting your Adviser endorsement',
                        'action': 'adviser_endorse', 'action_label': 'Review and endorse'}
            if status in ('draft',):
                return {**meta, 'responsibility': 'Draft application',
                        'action': 'student_edit', 'action_label': 'Awaiting student submission'}
            if status in ('revision_required', 'rejected'):
                rec = _user_approval_record(
                    app, getattr(user, 'userID', None), ('panel',),
                    actions=('adviser_returned',),
                )
                if rec:
                    return {**meta, 'responsibility': 'You returned this application for revision',
                            'action': 'awaiting_student', 'action_label': 'Awaiting student resubmission'}
            return {**meta, 'responsibility': 'Adviser endorsement recorded',
                    'action': 'view', 'action_label': 'View application'}
        if assignment is not None and assignment.position != 'adviser':
            if assignment.response == 'pending':
                return {**meta, 'responsibility': 'Respond to your panel invitation',
                        'action': 'respond_invitation', 'action_label': 'Respond to invitation'}
            if assignment.response == 'declined':
                return {**meta, 'responsibility': 'You declined this panel invitation',
                        'action': 'declined', 'action_label': 'Invitation declined'}
            if assignment.response == 'accepted':
                approval = PanelApproval.objects.filter(
                    application=app, panelist=faculty, attempt=app.current_attempt,
                ).first()
                if status == 'panel_review' and (not approval or approval.status == 'pending'):
                    return {**meta, 'responsibility': 'Review and record your panel decision',
                            'action': 'panel_evaluate', 'action_label': 'Review application'}
                if approval and approval.status in PANEL_DECIDED_STATUSES:
                    return {**meta, 'responsibility': 'Your panel decision is recorded',
                            'action': 'view', 'action_label': 'View application'}
                if status in ('submitted', 'pending'):
                    return {**meta, 'responsibility': 'Accepted - awaiting Adviser endorsement',
                            'action': 'view', 'action_label': 'View application'}
                if status in ('revision_required', 'rejected'):
                    return {**meta, 'responsibility': 'Application returned for revision',
                            'action': 'view', 'action_label': 'View application'}
                return {**meta, 'responsibility': 'Panel review pending',
                        'action': 'view', 'action_label': 'View application'}
        return {**meta, 'responsibility': 'No action required from you',
                'action': 'view', 'action_label': 'View application'}
    if role == 'department_head':
        if not can_manage_department(user, app.department or ''):
            return meta
        rec = _user_approval_record(
            app, getattr(user, 'userID', None), ('department_head',),
            actions=('dh_recommended', 'dh_returned'),
        )
        if stage == 'department_head_recommendation':
            return {**meta, 'responsibility': 'Record your Department Head recommendation',
                    'action': 'dh_recommend', 'action_label': 'Review and recommend'}
        if stage == 'dean_final_approval' and rec and rec.action == 'dh_returned':
            return {**meta, 'responsibility': 'You returned this application for revision',
                    'action': 'awaiting_student', 'action_label': 'Awaiting student resubmission'}
        if stage == 'dean_final_approval':
            return {**meta, 'responsibility': 'Recommendation recorded - awaiting Dean final approval',
                    'action': 'view', 'action_label': 'View application'}
        if stage == 'approved':
            return {**meta, 'responsibility': 'Final approval recorded',
                    'action': 'view', 'action_label': 'View application'}
        return {**meta, 'responsibility': 'Awaiting earlier approval steps',
                'action': 'view', 'action_label': 'View application'}
    if role == 'dean':
        if stage == 'dean_final_approval':
            return {**meta, 'responsibility': 'Record Dean final approval',
                    'action': 'dean_approve', 'action_label': 'Review and approve'}
        if stage == 'approved':
            return {**meta, 'responsibility': 'Final approval recorded',
                    'action': 'view', 'action_label': 'View application'}
        return {**meta, 'responsibility': 'Awaiting Department Head recommendation',
                'action': 'view', 'action_label': 'View application'}
    if role == 'student':
        if status in ('revision_required', 'rejected'):
            return {**meta, 'responsibility': 'Revise and resubmit your application',
                    'action': 'student_revise', 'action_label': 'Revise application'}
        if status == 'approved':
            return {**meta, 'responsibility': 'Your defense is fully approved',
                    'action': 'view', 'action_label': 'View approval'}
        if status == 'draft':
            return {**meta, 'responsibility': 'Complete and submit your defense application',
                    'action': 'student_submit', 'action_label': 'Continue application'}
        return {**meta, 'responsibility': f'Awaiting: {stage_label}',
                'action': 'view', 'action_label': 'View application'}
    return meta


def invitation_review_key(assignment):
    if (not assignment or assignment.position == 'adviser' or assignment.source not in ('nomination', 'direct')
            or assignment.response == 'pending'):
        return None
    app = assignment.application
    if not app or assignment.attempt != app.current_attempt:
        return None
    queue = f'{stage_of(app)}_defense'
    return (
        f'invitation:{queue}:{assignment.assignmentID}:{app.current_attempt}:'
        f'{assignment.response}:{_queue_iso(assignment.responded_at)}'
    )


def pending_evaluations(faculty):
    # All three predicates must match the same approval on this attempt.
    decided = PanelApproval.objects.filter(
        application_id=OuterRef('pk'), panelist=faculty,
        attempt=F('application__current_attempt'), status__in=PANEL_DECIDED_STATUSES,
    )
    return ApplicationDefense.objects.filter(
        _panelist_assignment_q(faculty.pk), status='panel_review',
    ).exclude(Q(adviser=faculty) | Q(adviser__isnull=True, nomination__adviser=faculty)).filter(~Exists(decided)).distinct()


def assigned_registrations(faculty):
    created = PendingRegistration.objects.exclude(created_user=None).values('created_user_id')
    return UserAccount.objects.filter(
        registration_adviser=faculty,
        registration_status__in=('submitted', 'approved', 'rejected', 'revision_required'),
    ).exclude(pk__in=created)


def adviser_applications(qs, faculty):
    return qs.exclude(status='draft').filter(
        Q(adviser=faculty) | Q(adviser__isnull=True, nomination__adviser=faculty)
    )


def adviser_nominations(qs, faculty):
    """Use the same roster and legacy adviser lookup for the list and badge."""
    for nomination in qs.exclude(status='draft'):
        roster = nomination.faculty_roster or []
        if nomination.adviser_id == faculty.pk or any(
            entry.get('role') == 'adviser' and str(entry.get('faculty_id')) == str(faculty.pk)
            for entry in roster
        ):
            if is_nomination_adviser(faculty.user, nomination):
                yield nomination


def panel_invitations(user):
    """Keep real invitation history separate from inherited roster membership."""
    return PanelAssignment.objects.filter(
        panelist__user=user, source__in=('direct', 'nomination'),
    ).exclude(position='adviser').exclude(
        Q(panelist_id=F('application__adviser_id')) |
        Q(application__adviser__isnull=True, panelist_id=F('application__nomination__adviser_id'))
    )


def open_invitations(user):
    return panel_invitations(user).filter(
        attempt=F('application__current_attempt'),
        response='pending', is_active=True,
    ).exclude(application__status='approved').filter(
        Q(application__nomination__isnull=True)
        | Q(application__nomination__status='approved')
        | Q(application__nomination__status__in=('panel_invited', 'adviser_approved', 'replacement_required'),
            created_at__gte=F('application__nomination__adviser_approved_at'))
    )


def review_counts(user):
    counts = dict.fromkeys(('registrations', 'nominations', 'concept', 'proposal', 'final'), 0)
    faculty = get_faculty_profile(user)
    if not faculty or not has_role(user, 'panel') or is_admin(user):
        return counts
    counts['registrations'] = (
        assigned_registrations(faculty).filter(registration_status='submitted').count()
        + pending_student_queue(user).filter(status='submitted').count()
    )
    nominations = PanelApplication.objects.filter(status__in=('submitted', 'pending')).only('adviser', 'faculty_roster')
    counts['nominations'] = sum(1 for _ in adviser_nominations(nominations, faculty))
    counts['nominations'] += open_invitations(user).count()
    pending = adviser_applications(ApplicationDefense.objects.all(), faculty).filter(
        status__in=('submitted', 'pending'),
    )
    current = PanelAssignment.objects.filter(
        application_id=OuterRef('pk'), attempt=F('application__current_attempt'), is_active=True,
    )
    pending = pending.exclude(Exists(current.exclude(position='adviser').exclude(panelist=faculty).exclude(response='accepted')))
    for qs in (pending, pending_evaluations(faculty)):
        for stage, total in qs.values_list('defense_type').annotate(total=Count('pk', distinct=True)):
            if stage in counts:
                counts[stage] += total
    return counts


def review_token(user, queue, key):
    """Bind a personal list preference to a decided item, role and attempt."""
    return signing.Signer(salt=f'reviews:{user.pk}').sign(f'{queue}:{key}')


def with_review_history(rows, user, model, id_field, prefix):
    """Attach only the caller's decisions on rows already in their permitted scope."""
    by_id = {str(row[id_field]): row for row in rows}
    logs = AuditLog.objects.filter(
        actor=user, target_type=model._meta.label_lower, target_id__in=by_id.keys(),
        action__in=[prefix + decision for decision in PANEL_DECIDED_STATUSES],
    ).order_by('-created_at', '-pk')
    for log in logs:
        by_id[log.target_id].setdefault('my_reviews', []).append({
            'decision': log.action[len(prefix):], 'reason': log.metadata.get('reason', ''),
            'date': log.created_at.isoformat(),
        })
    for row in rows:
        if not row.get('review_key') or row.get('my_review') is False or row.get('my_approval') is False:
            continue
        if model is PanelApplication:
            # Later approval stages can change status without changing this decision.
            key = f"{prefix}{row[id_field]}:{row['attempt']}:{row.get('submitted_at')}"
            row['review_token'] = review_token(user, 'panel_nominations', key)
        else:
            row['review_token'] = review_token(user, 'student_registrations', row['review_key'])
    return rows



@transaction.atomic
def save_nomination(user, data, nomination=None, submit=False):
    ensure_student_registration_approved(user)
    owner_id = nomination.user_id if nomination else user.pk
    UserAccount.objects.select_for_update().only('pk').get(pk=owner_id)
    if nomination:
        PanelApplication.objects.select_for_update().only('pk').get(pk=nomination.pk)
        nomination.refresh_from_db()
        if not is_group_member(user, nomination) or not has_role(user, 'student'):
            raise WorkflowError('Only a student in the research group may edit this nomination.', 'forbidden')
        if nomination.status in ('revision_required', 'rejected'):
            revise_nomination(nomination, user)
        elif nomination.status != 'draft':
            raise WorkflowError('This nomination is already under review.', 'locked')
    if nomination is not None and getattr(nomination, 'user_id', None):
        # A group nomination belongs to its owner's registration as well as
        # the caller's: an approved group member cannot submit on behalf of
        # a nomination whose owner registration was never approved, and a
        # non-student editor (Adviser/Department Head) cannot bypass the
        # owner's gate either. Non-student owners are not gated here.
        if nomination.user_id != getattr(user, 'userID', None):
            ensure_student_registration_approved(nomination.user)
    if nomination is None:
        # Duplicate prevention: creating without an explicit nomination
        # reuses the caller's existing draft for the same title instead of
        # minting a second record for the same active cycle. Submitted /
        # in-review / approved nominations reject duplicate creation, and
        # returned nominations must go through the revision flow on the
        # existing record so history is preserved.
        title = ((data or {}).get('research_title') or '').strip()
        initial = PanelApplication.objects.filter(user=user, status='draft', research_title='').first()
        if initial:
            return save_nomination(user, data, nomination=initial, submit=submit)
        if title:
            existing = PanelApplication.objects.filter(
                Q(user=user) | Q(group_members=user), research_title__iexact=title,
            ).order_by('-created_at', '-panelID').first()
            if existing:
                if existing.status == 'draft':
                    return save_nomination(user, data, nomination=existing, submit=submit)
                elif existing.status in ('rejected', 'revision_required'):
                    raise WorkflowError(
                        'This nomination was returned for revision. Revise and resubmit the existing nomination instead of creating a duplicate.',
                        'blocked',
                    )
                else:
                    raise WorkflowError(
                        'This nomination has already been submitted and is awaiting review. Duplicate submissions are not allowed.',
                        'blocked',
                    )
    created = nomination is None
    nomination = nomination or PanelApplication(user=user, status='draft')
    # Students edit research data only. Ignore legacy form IDs, even in a
    # nested form_data payload. A roster is assigned through the staff service.
    roster = nomination_roster(nomination)
    if not roster and nomination.user.registration_adviser_id:
        roster = [{'role': 'adviser', 'faculty_id': nomination.user.registration_adviser_id}]
    apply_nomination_data(nomination, {
        **_nomination_form_data(nomination.form_data), **data,
        'faculty_roster': roster, 'proponents': data.get('proponents', nomination.proponents),
    }, user)
    nomination.research_title = (nomination.research_title or '').strip()
    if nomination.research_title and PanelApplication.objects.filter(
        user_id=nomination.user_id, research_title__iexact=nomination.research_title,
    ).exclude(pk=nomination.pk).exists():
        raise WorkflowError('A nomination already exists for this research title.', 'blocked')
    if submit:
        blockers = nomination_blockers(nomination)
        if blockers:
            raise WorkflowError('Panel Nomination is not ready to submit. ' + ' '.join(blockers), 'blocked')
        nomination.status = 'submitted'
        nomination.approved_at = None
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
                   'nomination', '/panel/reviews?queue=nominations', {'nomination_id': nomination.panelID})
    return nomination, created


def _record_nomination_decision(nomination, actor, role, decision, comments, decided_at, faculty=None, snapshot=None):
    NominationDecision.objects.create(
        nomination=nomination, attempt=nomination.current_attempt, actor_id=actor.pk,
        role=role, reviewer=faculty.name if faculty else actor.email, decision=decision,
        comments=comments or '', decided_at=decided_at, signature=snapshot[1] if snapshot else None,
    )


def _start_nomination_attempt(nomination, actor):
    """Called under the nomination row lock, before changing the previous roster."""
    notices = Q(metadata__nomination_id=nomination.pk)
    for app in nomination.defenses.select_for_update().filter(status='draft'):
        ids = list(app.panel_assignments.values_list('pk', flat=True))
        notices |= Q(metadata__assignment_id__in=ids)
        app.panel_assignments.filter(is_active=True).update(is_active=False)
        # Keep signed approvals and endorsements bound to their original attempt.
        cancel_schedule(app)
        app.current_attempt += 1
        app.panel_locked = False
        app.adviser_endorsed_at = app.adviser_endorsed_by = None
        app.panel_review_completed_at = app.dh_recommended_at = app.dh_recommended_by = None
        app.approved_at = app.dean_approved_at = app.dean_approved_by = None
        app.final_approval_signature = None
        app.save()
    Notification.objects.filter(notices, is_dismissed=False).update(
        is_dismissed=True, is_read=True, dismissed_at=timezone.now())
    log_audit(actor, 'nomination.revised', target=nomination,
              summary=f'Started nomination revision {nomination.current_attempt + 1}.',
              metadata={'attempt': nomination.current_attempt + 1, 'previous_status': nomination.status,
                        'reason': nomination.decision_reason, 'roster': nomination.faculty_roster,
                        'submitted_at': _queue_iso(nomination.submitted_at),
                        'adviser_approved_at': _queue_iso(nomination.adviser_approved_at),
                        'department_head_approved_at': _queue_iso(nomination.department_head_approved_at),
                        'docx': nomination.docx_file.name, 'pdf': nomination.pdf_file.name})
    nomination.status = 'draft'
    nomination.current_attempt += 1
    nomination.docx_file = nomination.pdf_file = ''
    nomination.submitted_at = None
    nomination.approved_at = None
    nomination.decision_reason = ''
    nomination.adviser_approved_at = None
    nomination.adviser_approved_by = None
    nomination.department_head_approved_at = None
    nomination.department_head_approved_by = None
    nomination.form_data = _nomination_form_data(nomination.form_data)


@transaction.atomic
def revise_nomination(nomination, actor):
    ensure_student_registration_approved(actor)
    PanelApplication.objects.select_for_update().only('pk').get(pk=nomination.pk)
    nomination.refresh_from_db()
    if not has_role(actor, 'student') or not is_group_member(actor, nomination):
        raise WorkflowError('Only a student in the research group may revise this nomination.', 'forbidden')
    if nomination.status not in ('rejected', 'revision_required'):
        raise WorkflowError('Only a returned nomination can be revised.', 'invalid')
    _start_nomination_attempt(nomination, actor)
    nomination.save()
    return nomination


@transaction.atomic
def adviser_review_nomination(nomination, actor, decision, comments='', attempt=None, *, signature_consent=False):
    # Lock the row inside the surrounding transaction while preserving the
    # caller's instance, whose status is read again after this service returns.
    PanelApplication.objects.select_for_update().only('pk').get(pk=nomination.pk)
    nomination.refresh_from_db()
    if not can_review_nomination_as_adviser(actor, nomination):
        raise WorkflowError('Only the nominated Adviser can review this nomination.', 'forbidden')
    if _is_own_submission(actor, nomination):
        raise WorkflowError('You cannot approve your own nomination submission.', 'forbidden')
    if attempt is not None and str(attempt) != str(nomination.current_attempt):
        raise WorkflowError('The roster has changed. Review the latest submission.', 'locked')
    if nomination.status not in ('submitted', 'pending'):
        raise WorkflowError('This nomination is not awaiting Adviser review.', 'invalid')
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid nomination decision.', 'invalid')
    if decision != 'approved' and not (comments or '').strip():
        raise WorkflowError('A reason is required when returning a nomination.', 'reason_required')
    faculty = get_faculty_profile(actor)
    snapshot = _consented_signature(actor, signature_consent, faculty) if decision == 'approved' else None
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
    else:
        nomination.status = decision
        nomination.decision_reason = (comments or '').strip()
        nomination.adviser_approved_at = None
        nomination.adviser_approved_by = None
        nomination.save(update_fields=['status','decision_reason','adviser_approved_at','adviser_approved_by'])
    _record_nomination_decision(nomination, actor, 'endorsement', decision, comments,
                                nomination.adviser_approved_at or timezone.now(), faculty, snapshot)
    recipients = {nomination.user_id}
    recipients.update(nomination.group_members.values_list('userID', flat=True))
    for user in UserAccount.objects.filter(userID__in=recipients, is_active=True):
        notify(user, 'Panel Nomination Adviser decision',
               f'{nomination.research_title or "Your Panel Nomination"} was {decision.replace("_"," ")} by the Adviser.' + (f' Reason: {nomination.decision_reason}' if nomination.decision_reason else ''),
               'application_decision', '/user/panel-nomination', {'nomination_id': nomination.panelID})
    log_audit(actor, f'nomination.adviser_{decision}', target=nomination,
              summary=f'Adviser {decision} panel nomination.',
              metadata={'nomination_id': nomination.panelID, 'attempt': nomination.current_attempt,
                        'reason': nomination.decision_reason, 'comments': comments})
    return nomination


def _nomination_conflict(nomination, actor):
    return (_is_own_submission(actor, nomination) or nomination.adviser_approved_by_id == actor.pk
            or NominationDecision.objects.filter(nomination=nomination, attempt=nomination.current_attempt,
                                                 actor_id=actor.pk, role='endorsement').exists())


@transaction.atomic
def department_head_review_nomination(nomination, actor, decision, comments='', attempt=None, *, signature_consent=False):
    PanelApplication.objects.select_for_update().only('pk').get(pk=nomination.pk)
    nomination.refresh_from_db()
    if not can_manage_department(actor, nomination.department):
        raise WorkflowError('You cannot review nominations outside your department scope.', 'forbidden')
    if _nomination_conflict(nomination, actor):
        raise WorkflowError('You cannot approve a nomination you submitted or endorsed.', 'forbidden')
    if attempt is not None and str(attempt) != str(nomination.current_attempt):
        raise WorkflowError('Review the latest nomination submission.', 'locked')
    if nomination.status not in ('adviser_approved', 'panel_invited'):
        raise WorkflowError('Nomination must be Adviser-approved before Department Head decision.', 'invalid')
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid nomination decision.', 'invalid')
    app = seeded_nomination_application(nomination)
    assignments = list(active_assignments(app, include_adviser=False)) if app else []
    if not nomination_ready(nomination, assignments):
        pending = [a.panelist.name for a in assignments if a.response == 'pending' and a.panelist]
        raise WorkflowError('Pending responses: ' + ', '.join(pending) if pending else
                            'Every nominated member must accept before Department Head review.', 'blocked')
    snapshot = _consented_signature(actor, signature_consent) if decision == 'approved' else None
    if decision == 'approved':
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
    _record_nomination_decision(nomination, actor, 'department_head', decision, comments,
                                nomination.department_head_approved_at or timezone.now(), snapshot=snapshot)
    recipients = {nomination.user_id}
    recipients.update(nomination.group_members.values_list('userID', flat=True))
    for user in UserAccount.objects.filter(userID__in=recipients, is_active=True):
        notify(user, 'Panel Nomination Department Head decision',
               f'{nomination.research_title or "Your Panel Nomination"} was {decision.replace("_"," ")} by the Department Head.' + (f' Reason: {nomination.decision_reason}' if nomination.decision_reason else ''),
               'application_decision', '/user/panel-nomination', {'nomination_id': nomination.panelID})
    log_audit(actor, f'nomination.department_head_{decision}', target=nomination,
              summary=f'Department Head {decision} panel nomination.',
              metadata={'nomination_id': nomination.panelID, 'attempt': nomination.current_attempt,
                        'reason': nomination.decision_reason})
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
    """Return the defense carrying the latest nomination invitations."""
    if not nomination:
        return None
    seeded_app = nomination.defenses.filter(panel_assignments__source='nomination').order_by(
        '-panel_assignments__assignmentID').first()
    if not seeded_app:
        seeded_app = nomination.defenses.filter(defense_type='concept').order_by('-applicationID').first()
    if seeded_app is None and nomination.status == 'approved':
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


def nomination_in_progress(app):
    return bool(app.nomination_id and app.status != 'approved' and app.nomination.status != 'approved')


def nomination_ready(nomination, assignments):
    roster = nomination.faculty_roster or nomination_roster(nomination)
    assignments = [a for a in assignments if a.position != 'adviser' and a.panelist_id != nomination.adviser_id]
    expected = {entry['faculty_id'] for entry in roster if entry['role'] != 'adviser'}
    return (nomination.status in ('adviser_approved', 'panel_invited')
            and bool(nomination.adviser_approved_at)
            and (not nomination.submitted_at or nomination.adviser_approved_at >= nomination.submitted_at)
            and len(expected) >= 3 and {a.panelist_id for a in assignments} == expected
            and all(a.response == 'accepted' and a.is_active
                    and a.created_at >= nomination.adviser_approved_at for a in assignments))


def serialize_nomination(nomination, user=None, include_history=True):
    nomination = sync_nomination_approval_from_invitations(nomination)
    reviews = panel_reviews(nomination)
    seeded_app = seeded_nomination_application(nomination)
    panel_invitations = []
    assignments = list(active_assignments(seeded_app, include_adviser=False)) if seeded_app and nomination.status in (
        'adviser_approved', 'panel_invited', 'replacement_required', 'approved',
    ) else []
    if nomination.status == 'approved' and seeded_app:
        # Later defense attempts must not replace the original nomination responses.
        assignments = list(seeded_app.panel_assignments.filter(
            source='nomination', response='accepted', position__in=_PANELIST_POSITIONS,
        ).select_related('panelist').order_by('assignmentID'))
        if nomination.adviser_approved_at:
            assignments = [a for a in assignments if a.created_at >= nomination.adviser_approved_at]
    for a in assignments:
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
        'status_label': ('Pending Adviser Endorsement' if nomination.status in ('submitted', 'pending')
                         else nomination.get_status_display()),
        'stage_label': STAGE_LABELS['panel_nomination'],
        'department': nomination.department or '',
        'research_title': nomination.research_title or '',
        'lead_researcher': nomination.lead_researcher or '',
        'adviser_name': nomination.adviser.name if nomination.adviser_id and nomination.adviser else '',
        'lead_contactno': (nomination.form_data or {}).get('lead_contactno', ''),
        'proponents': nomination.proponents or [],
        'faculty_roster': nomination.faculty_roster or nomination_roster(nomination),
        'form_data': _nomination_form_data(nomination.form_data),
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
        'ready_for_department_head': nomination_ready(nomination, assignments),
        'signed_form_ready': bool(_nomination_signatures(nomination)),
        'seeded_application_id': seeded_app.applicationID if seeded_app else None,
        'review_key': nomination_review_key(nomination, user),
        'stage_gate': {
            'stage': 'panel_nomination',
            'satisfied': nomination.status == 'approved',
            'missing': [] if nomination.status == 'approved' else ['panel_nomination'],
            'message': nomination_status_reason(nomination),
        },
    }
    if include_history:
        data['submission_history'] = [
            {'attempt': d.attempt, 'role': d.role, 'reviewer': d.reviewer, 'decision': d.decision,
             'comments': d.comments, 'decided_at': d.decided_at.isoformat(), 'has_signature': d.signed}
            for d in nomination.decisions.filter(attempt__lt=nomination.current_attempt)
            .defer('signature').annotate(signed=Q(signature__isnull=False)).order_by('-attempt', 'decided_at')
        ]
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
            'can_review_as_head': bool(data['ready_for_department_head']
                                       and can_manage_department(user, nomination.department)
                                       and not _nomination_conflict(nomination, user)),
            'can_edit': (
                nomination.status in ('draft', 'rejected', 'revision_required')
                and has_role(user, 'student') and is_group_member(user, nomination)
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
    app.proponents = normalize_proponents(data.get('proponents', app.proponents))
    app.form_data = {**{field: getattr(app, field) or '' for field in APPLICATION_FIELDS},
                     'proponents': app.proponents}
    app.faculty_roster = roster or []
    if nomination:
        app.nomination = nomination
    sync_legacy_roster_fields(app, app.faculty_roster)
    sync_legacy_proponent_fields(app, app.proponents)
    return app


def eligible_nominee(faculty):
    return (faculty and faculty.user_id and faculty.user.is_active
            and has_any_role(faculty.user, 'panel', 'department_head')
            and not is_admin(faculty.user))


@transaction.atomic
def seed_assignments_from_roster(app, roster, actor=None, *, nomination_invites=False):
    """Carry over membership, never a defense decision or signature."""
    if not roster:
        return []
    ApplicationDefense.objects.select_for_update().only('pk').get(pk=app.pk)
    nomination = app.nomination
    approved = set()
    if not nomination_invites and nomination and nomination.status == 'approved':
        approved = {item['faculty_id'] for item in nomination_roster(nomination) if item['role'] != 'adviser'}
    existing = active_assignments(app)
    seen = {a.panelist_id for a in existing if a.panelist_id}
    created = []
    slot = 0
    for entry in roster:
        role = entry.get('role')
        faculty_id = entry.get('faculty_id')
        if not faculty_id or faculty_id in seen:
            continue
        faculty_obj = Faculty.objects.select_related('user').filter(facultyID=faculty_id).first()
        if role == 'adviser':
            source, response = 'adviser', 'assigned'
        elif nomination_invites:
            source, response = 'nomination', 'pending'
            # A pending invitation conveys no acceptance or approval. Legacy
            # panel logins can get registered while their invitation waits.
            if not eligible_nominee(faculty_obj):
                name = faculty_obj.name if faculty_obj else _roster_label(role)
                raise WorkflowError(f'{name} needs an active linked faculty account. '
                                    'Request a revision or contact the administrator.', 'blocked')
        else:
            source, response = ('roster', 'accepted') if faculty_id in approved else ('direct', 'pending')
        if source == 'direct' and faculty_obj:
            reg_ok, reg_msg = _panel_registration_ok_for_faculty(faculty_obj)
            if not reg_ok:
                log_audit(actor, 'application.panel_assignment_skipped', target=app,
                          summary=f'Skipped unapproved panelist {faculty_obj.name}.',
                          metadata={'faculty_id': faculty_id, 'reason': reg_msg,
                                    'application_id': app.applicationID})
                continue
        if role in ('adviser', 'panel_chair', 'panel1', 'panel2', 'panel3'):
            position = role
        else:
            position = 'extra'
        if position == 'extra':
            slot += 1
        assignment = PanelAssignment.objects.create(
            application=app, panelist_id=faculty_id, position=position, slot=slot,
            attempt=app.current_attempt, assigned_by=actor, response=response, source=source,
        )
        seen.add(faculty_id)
        created.append(assignment)
        faculty = faculty_obj
        if response == 'pending' and faculty and faculty.user and getattr(faculty.user, 'is_active', False):
            notify(faculty.user, 'Panel nomination invitation' if nomination_invites else 'Defense panel assignment',
                   f'You were nominated as {_roster_label(role)} for '
                   f'{app.research_title or "a defense application"}. Please accept or decline.',
                   'panel_assignment', '/panel/reviews?queue=nominations',
                   {'assignment_id': assignment.assignmentID, 'application_id': app.applicationID})
    return created


@transaction.atomic
def seed_nomination_invitations(nomination, actor=None):
    """Invite the chair and members using the next unfinished defense draft."""
    if not nomination:
        return []
    if nomination.status not in ('adviser_approved', 'panel_invited') or not nomination.adviser_approved_at:
        raise WorkflowError('Adviser endorsement is required before sending invitations.', 'blocked')
    roster = nomination.faculty_roster or nomination_roster(nomination)
    if not roster or not any(entry.get('role') != 'adviser' and entry.get('faculty_id') for entry in roster):
        raise WorkflowError('Select panel members before approving this nomination.', 'blocked')

    title = (nomination.research_title or '').strip()
    # Reapproval after a roster change uses the next unfinished stage.
    # Completed defenses and their signatures remain untouched.
    done = set(nomination.defenses.filter(status='approved').values_list('defense_type', flat=True))
    stage = next((s for s in ('concept', 'proposal', 'final') if s not in done), None)
    if not stage:
        raise WorkflowError('All defenses have been completed.', 'locked')
    drafts = ApplicationDefense.objects.filter(
        user=nomination.user, defense_type=stage, status='draft',
    ).order_by('-applicationID')
    app = drafts.filter(nomination=nomination).first()
    if app is None:
        app = drafts.filter(nomination__isnull=True, research_title__iexact=title).first()

    if app is None:
        app = ApplicationDefense(
            user=nomination.user, defense_type=stage, status='draft',
            department=nomination.department or '',
            research_title=title,
        )

    apply_application_data(app, defense_prefill(nomination, stage) if not app.pk else {}, roster, nomination)
    app.decision_reason = ''
    app.panel_locked = False
    app.save()

    # Also retire invitations carried over by older versions of the workflow.
    app.panel_assignments.filter(is_active=True, created_at__lt=nomination.adviser_approved_at).update(is_active=False)

    app.group_members.add(nomination.user)
    app.group_members.add(*nomination.group_members.all())
    return seed_assignments_from_roster(app, roster, actor, nomination_invites=True)


def active_assignments(app, include_adviser=True):
    qs = app.panel_assignments.filter(attempt=app.current_attempt, is_active=True)
    if not include_adviser:
        qs = qs.exclude(position='adviser')
        adviser_id = app.adviser_id or (app.nomination.adviser_id if app.nomination_id else None)
        if adviser_id:
            qs = qs.exclude(panelist_id=adviser_id)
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
    if app.nomination_id:
        qs = qs.filter(Q(nomination_id=app.nomination_id) |
                       Q(nomination=None, research_title__iexact=app.nomination.research_title))
    elif title:
        qs = qs.filter(Q(research_title__iexact=title) | Q(research_title__icontains=title))
    for defense in qs.filter(status='approved'):
        approved.add(stage_of(defense))

    # The approved Panel Nomination is the mandatory first stage. Only the
    # formal nomination workflow counts: legacy SubmissionReview approvals
    # no longer satisfy any stage gate.
    if nomination_for_application(app, approved_only=True):
        approved.add('panel_nomination')

    # Groups that predate Panel Nomination have no nomination row at all. An
    # approved historical defense is enough evidence that they were allowed to
    # continue, so keep those approvals usable without weakening the gate for
    # groups that do have an explicit pending/rejected nomination.
    explicit = PanelApplication.objects.filter(user=app.user)
    explicit = explicit.filter(
        Q(research_title__iexact=title) | Q(research_title__icontains=title)
    ) if title else explicit
    if not app.nomination_id and not explicit.exists() and any(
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
    """Membership and this attempt's votes for the chair and members only."""
    assignments = list(active_assignments(app, include_adviser=False))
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
    if not has_role(user, 'panel'):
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
    # The legacy singleton carries no attempt id. Never reuse it after revision.
    if attempt != app.current_attempt or attempt > 1 and not app.adviser_endorsed_at:
        return False
    end = endorsement_for_attempt(app)
    return bool(end and end.endorsed and (end.decided_at or end.created_at) and (not app.submitted_at or end.decided_at >= app.submitted_at or end.created_at >= (app.submitted_at or end.created_at)))


def submission_blockers(app):
    """Submission blockers for Concept/Proposal/Final defense applications."""
    reasons = []
    owner = getattr(app, 'user', None)
    if owner and has_role(owner, 'student') and not _student_registration_approved(owner):
        reasons.append('Student academic registration must be approved by the assigned Adviser before submitting a defense application.')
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
    if not normalize_proponents(app.proponents):
        reasons.append('At least one research proponent is required.')
    if not (app.department or '').strip():
        reasons.append('Department is required.')

    confirmations = panel_confirmations(app)
    if not app.adviser_id and not getattr(nomination_for_application(app, approved_only=True), 'adviser_id', None):
        reasons.append('A research adviser is required.')
    if confirmations['count'] == 0:
        reasons.append('A panel has not been assigned for this application yet.')
    elif (confirmations['count'] < 3 or
          not active_assignments(app, include_adviser=False).filter(position='panel_chair').exists()):
        reasons.append('Ask your adviser to assign a chair and at least two panel members.')
    elif not confirmations['all_accepted']:
        if confirmations['pending']:
            reasons.append('Waiting for panel confirmation: ' + ', '.join(confirmations['pending']) + '.')
        if confirmations['declined']:
            reasons.append('Declined: ' + ', '.join(confirmations['declined']) + '. Ask your adviser to select a replacement.')
    reasons.extend(_ensure_panel_registration_for_assignments(list(active_assignments(app, include_adviser=False))))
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
    dept = (department or '').strip()
    if not dept:
        return
    heads = UserAccount.objects.filter(is_active=True, department__iexact=dept).filter(
        Q(is_department_head=True) | Q(is_headdept=True) | Q(account_type='department_head')
        | Q(role_assignments__role='department_head', role_assignments__revoked_at__isnull=True)
    ).distinct()
    for head in heads:
        if is_department_head(head):
            notify(head, title, message, 'panel_assignment', link, metadata)


def assignment_roster(app):
    """Snapshot the actual signers for a manually composed defense panel."""
    roster = [{'role': row.position, 'faculty_id': row.panelist_id}
              for row in active_assignments(app).order_by('slot', 'assignmentID')]
    if app.adviser_id and not any(entry['role'] == 'adviser' for entry in roster):
        roster.insert(0, {'role': 'adviser', 'faculty_id': app.adviser_id})
    return sanitize_roster(roster)


@transaction.atomic
def assign_panelist(app, faculty, position, actor, replace_assignment=None, correction=False, reason=''):
    """Assign/replace a panelist or the assigned Adviser.

    Caller must already have checked authorization. Replacements supersede
    (never delete) the previous assignment: the replacement starts
    ``pending`` and must respond independently, and any endorsement given
    for the old composition is invalidated into a new attempt with the
    previous decisions/signatures preserved as history.
    """
    _lock_attempt(app)
    if nomination_in_progress(app):
        raise WorkflowError('Use Manage Panel Roster to update an unapproved nomination.', 'locked')
    previous_status = app.status
    was_approved = app.status == 'approved'
    if was_approved and not has_role(actor, 'dean'):
        raise WorkflowError(
            'Panel assignments are fixed after final approval. Only the Dean may authorize a post-approval reassignment.',
            'locked',
        )
    if not eligible_nominee(faculty):
        raise WorkflowError('Choose an active, eligible faculty account.', 'invalid')
    if (app.nomination_id or app.status != 'draft') and not (reason or '').strip():
        raise WorkflowError('Provide a reason for changing this panel.', 'reason_required')
    ok, msg = _panel_registration_ok_for_faculty(faculty)
    if not ok:
        raise WorkflowError(msg, 'panel_registration_required')
    if position not in {choice for choice, _ in PanelAssignment.POSITION_CHOICES}:
        raise WorkflowError('Invalid panel position.', 'invalid')
    if app.panel_locked and not correction and not (replace_assignment and (reason or '').strip()):
        raise WorkflowError(
            'The panel is locked because all assigned panelists accepted. '
            'Use the Department Head correction action before changing it.',
            'locked',
        )
    old = None
    if replace_assignment is not None:
        old = PanelAssignment.objects.filter(
            assignmentID=replace_assignment, application=app,
            attempt=app.current_attempt, is_active=True,
        ).select_related('panelist').first()
        if not old:
            raise WorkflowError('The assignment to replace was not found.', 'invalid')
        if old.position != position:
            position = old.position
    if position == 'adviser':
        if not can_manage_department(actor, app.department):
            raise WorkflowError('Only the Department Head may authorize adviser transfers.', 'forbidden')
        if app.nomination_id:
            raise WorkflowError('Use Manage Panel Roster to transfer this group.', 'locked')
        validate_registration_adviser(faculty.pk)

    existing = active_assignments(app)
    considered = existing.exclude(assignmentID=old.assignmentID) if old else existing
    slot = 0
    if position == 'extra':
        slot = max([a.slot for a in considered if a.position == 'extra'] or [0]) + 1
    if considered.filter(position=position, panelist=faculty).exists():
        raise WorkflowError('That faculty member is already assigned to this position.', 'duplicate')
    if position != 'extra' and considered.filter(position=position).exists():
        raise WorkflowError('That panel position is already filled.', 'duplicate')
    if faculty.facultyID in {a.panelist_id for a in considered} or (
        position != 'adviser' and faculty.pk == app.adviser_id
    ):
        raise WorkflowError('Panelists must be distinct.', 'duplicate')
    # A panelist who declined this application must not be silently
    # re-added (Department Head corrections excepted and audited).
    if not correction and PanelAssignment.objects.filter(
        application=app, panelist=faculty, response='declined',
    ).exists():
        raise WorkflowError(
            'This panelist already declined this application and cannot be re-added to it.',
            'duplicate',
        )

    changed_after_endorsement = bool(
        was_approved
        or app.adviser_endorsed_at or is_endorsed_for_attempt(app)
        or app.status in ('adviser_endorsed', 'panel_review', 'recommended')
    )
    assignment = PanelAssignment.objects.create(
        application=app, panelist=faculty, position=position, slot=slot,
        attempt=app.current_attempt, assigned_by=actor,
        is_correction=bool(correction), response='assigned' if position == 'adviser' else 'pending',
        source='adviser' if position == 'adviser' else 'direct',
    )
    if old:
        old.is_active = False
        old.superseded_by = assignment
        old.save(update_fields=['is_active', 'superseded_by', 'updated_at'])

    if position == 'adviser':
        app.adviser = faculty
    app.panel_locked = False
    app.faculty_roster = assignment_roster(app)
    app.save(update_fields=['panel_locked', 'adviser', 'faculty_roster'])
    if changed_after_endorsement:
        # Panel/Adviser changed after endorsement: invalidate endorsement
        # and require renewed endorsement + panel review. Previous
        # decisions and signatures stay in the old attempt's history.
        invalidation_reason = 'Panel composition changed after endorsement; renewed Adviser endorsement and panel review are required.'
        if (reason or '').strip():
            invalidation_reason += f' Reason: {reason.strip()}'
        _invalidate_endorsement_for_reselection(app, actor=actor, reason=invalidation_reason)
        assignment = active_assignments(app).get(panelist=faculty)
        if was_approved:
            # Dean-authorized post-approval reassignment: the final
            # approval is superseded (history preserved in approval
            # records) and must be re-earned through the full chain.
            app.final_approval_signature = None
            app.save(update_fields=['final_approval_signature'])
    log_audit(
        actor,
        'application.panel_reassignment' if old else (
            'application.panel_correction' if correction else 'application.panel_assignment'
        ),
        target=app,
        summary=(
            f'Replaced {old.panelist.name if old and old.panelist else "previous assignee"} '
            f'with {faculty.name} as {assignment.get_position_display()}.'
            if old else f'Assigned {faculty.name} as {assignment.get_position_display()}.'
        ),
        metadata={
            'assignment_id': assignment.assignmentID,
            'replaced_assignment_id': getattr(old, 'assignmentID', None),
            'previous_faculty_id': old.panelist_id if old else None,
            'previous_faculty_name': old.panelist.name if old and old.panelist else None,
            'new_faculty_id': faculty.facultyID,
            'new_faculty_name': faculty.name,
            'position': position,
            'reason': (reason or '').strip(),
            'actor_role': get_account_type(actor) or '',
            'previous_status': previous_status,
            'new_status': app.status,
            'correction': bool(correction), 'attempt': app.current_attempt,
            'endorsement_invalidated': changed_after_endorsement,
        },
    )
    if old and old.panelist and getattr(old.panelist, 'user_id', None):
        replaced_user = old.panelist.user
        if replaced_user and getattr(replaced_user, 'is_active', False):
            notify(
                replaced_user, 'Panel reassignment',
                f'You were replaced as {assignment.get_position_display()} for '
                f'{app.research_title or "a defense application"}.'
                + (f' Reason: {reason.strip()}' if (reason or '').strip() else ''),
                'panel_assignment', '/panel/dashboard',
                {'assignment_id': old.assignmentID, 'application_id': app.applicationID},
            )
    link_user = faculty.user
    if position != 'adviser' and link_user and getattr(link_user, 'is_active', False):
        notify(
            link_user, 'Defense panel assignment',
            f'You were assigned as {assignment.get_position_display()} for '
            f'{app.research_title or "a defense application"}. Please accept or decline.',
            'panel_assignment', '/panel/reviews?queue=nominations',
            {'assignment_id': assignment.assignmentID, 'application_id': app.applicationID},
        )
    elif position == 'adviser' and not changed_after_endorsement and app.status in ('submitted', 'pending'):
        notify_adviser_review(app)
    return assignment


@transaction.atomic
def remove_panelist(app, assignment_id, actor, correction=False, reason=''):
    _lock_attempt(app)
    if nomination_in_progress(app):
        raise WorkflowError('The roster is controlled by the pending nomination.', 'locked')
    previous_status = app.status
    if app.status == 'approved' and not has_role(actor, 'dean'):
        raise WorkflowError(
            'Panel assignments are fixed after final approval. Only the Dean may authorize a post-approval reassignment.',
            'locked',
        )
    if app.panel_locked and not correction:
        raise WorkflowError('The panel is locked; use the Department Head correction action.', 'locked')
    if (app.nomination_id or app.status != 'draft') and not (reason or '').strip():
        raise WorkflowError('Provide a reason for changing this panel.', 'reason_required')
    assignment = PanelAssignment.objects.filter(
        assignmentID=assignment_id, application=app,
        attempt=app.current_attempt, is_active=True,
    ).select_related('panelist', 'panelist__user').first()
    if not assignment:
        raise WorkflowError('Assignment not found.', 'invalid')
    if assignment.position == 'adviser':
        raise WorkflowError('The Adviser assignment cannot be removed; replace it with a new Adviser instead.', 'invalid')
    changed_after_endorsement = bool(
        app.status == 'approved'
        or app.adviser_endorsed_at or is_endorsed_for_attempt(app)
        or app.status in ('adviser_endorsed', 'panel_review', 'recommended')
    )
    was_approved = app.status == 'approved'
    assignment.is_active = False
    assignment.save(update_fields=['is_active', 'updated_at'])
    app.panel_locked = False
    app.faculty_roster = assignment_roster(app)
    app.save(update_fields=['panel_locked', 'faculty_roster'])
    if changed_after_endorsement:
        invalidation_reason = 'Panel composition changed after endorsement; renewed Adviser endorsement and panel review are required.'
        if (reason or '').strip():
            invalidation_reason += f' Reason: {reason.strip()}'
        _invalidate_endorsement_for_reselection(app, actor=actor, reason=invalidation_reason)
        if was_approved:
            app.final_approval_signature = None
            app.save(update_fields=['final_approval_signature'])
    log_audit(actor, 'application.panel_removed', target=app,
              summary=f'Removed {assignment.panelist} from the panel.',
              metadata={
                  'assignment_id': assignment_id, 'correction': bool(correction),
                  'previous_faculty_id': assignment.panelist_id,
                  'previous_faculty_name': assignment.panelist.name if assignment.panelist else None,
                  'position': assignment.position,
                  'reason': (reason or '').strip(),
                  'actor_role': get_account_type(actor) or '',
                  'previous_status': previous_status,
                  'new_status': app.status,
                  'endorsement_invalidated': changed_after_endorsement,
              },
              )
    removed_user = assignment.panelist.user if assignment.panelist and assignment.panelist.user_id else None
    if removed_user and getattr(removed_user, 'is_active', False):
        notify(
            removed_user, 'Panel reassignment',
            f'You were removed as {assignment.get_position_display()} for '
            f'{app.research_title or "a defense application"}.'
            + (f' Reason: {reason.strip()}' if (reason or '').strip() else ''),
            'panel_assignment', '/panel/dashboard',
            {'assignment_id': assignment_id, 'application_id': app.applicationID},
        )
    return assignment


def reassignment_role(user, app, assignment=None):
    """Direct-reassignment authority for an application assignment.

    Adviser transfers require Department Head authorization.
    The assigned Adviser may replace panelist
    positions only — never their own Adviser assignment. Students and
    administrators have no direct authority (admin is system-only here).
    """
    if not user or not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_active', False):
        return None
    if assignment is not None and assignment.position == 'adviser':
        return 'department_head' if can_manage_department(user, app.department) else None
    if can_manage_department(user, app.department):
        return 'department_head'
    if has_role(user, 'dean'):
        return 'dean'
    if _can_act_as_adviser_for_app(user, app) and (
            not app.nomination_id or not app.nomination.adviser_id or app.nomination.adviser_id == app.adviser_id):
        return 'adviser'
    return None


@transaction.atomic
def replace_assignment(app, assignment_id, faculty, actor, reason=''):
    """Audited, reason-required reassignment of one active assignment."""
    _lock_attempt(app)
    if not (reason or '').strip():
        raise WorkflowError('A reason is required for reassignment.', 'reason_required')
    old = PanelAssignment.objects.filter(
        assignmentID=assignment_id, application=app,
        attempt=app.current_attempt, is_active=True,
    ).select_related('panelist').first()
    if not old:
        raise WorkflowError('The assignment to replace was not found.', 'invalid')
    role = reassignment_role(actor, app, old)
    if not role:
        raise WorkflowError(
            'Only the Department Head, the Dean, or (for panelist positions) the assigned Adviser may replace assignments.',
            'forbidden',
        )
    if app.status == 'approved' and role != 'dean':
        raise WorkflowError(
            'Only the Dean may authorize reassignment after final approval.',
            'locked',
        )
    return assign_panelist(
        app, faculty, old.position, actor,
        replace_assignment=old.assignmentID, correction=False, reason=reason,
    )


@transaction.atomic
def request_assignment_change(app, assignment, actor, faculty, reason=''):
    """Student/group-member reassignment request: notify, change nothing."""
    if not (reason or '').strip():
        raise WorkflowError('A reason is required to request a reassignment.', 'reason_required')
    linked_nomination = getattr(app, 'nomination', None) if getattr(app, 'nomination_id', None) else None
    if not is_group_member(actor, app) and not (linked_nomination and is_group_member(actor, linked_nomination)):
        raise WorkflowError('Only a member of the research group may request a reassignment.', 'forbidden')
    notify_department_heads(
        app.department, 'Panel reassignment requested',
        f'A reassignment was requested for {app.research_title or "a defense application"}: '
        f'{assignment.panelist.name if assignment.panelist else "the current assignee"} '
        f'({assignment.get_position_display()}) may need to be replaced by {faculty.name}. Reason: {reason.strip()}',
        f'/faculty/applications?id={app.pk}', {'application_id': app.applicationID, 'assignment_id': assignment.assignmentID},
    )
    if app.adviser_id and getattr(app.adviser, 'user_id', None):
        notify(
            app.adviser.user, 'Panel reassignment requested',
            f'A reassignment was requested for {app.research_title or "a defense application"}. Reason: {reason.strip()}',
            'workflow', '/panel/dashboard', {'application_id': app.applicationID, 'assignment_id': assignment.assignmentID},
        )
    log_audit(
        actor, 'application.reassignment_requested', target=app,
        summary=f'Reassignment requested for {assignment.get_position_display()}.',
        metadata={
            'assignment_id': assignment.assignmentID,
            'previous_faculty_id': assignment.panelist_id,
            'requested_faculty_id': faculty.facultyID if faculty else None,
            'requested_faculty_name': faculty.name if faculty else None,
            'position': assignment.position,
            'reason': reason.strip(),
            'actor_role': get_account_type(actor) or '',
            'previous_status': app.status, 'new_status': app.status,
        },
    )
    return assignment


@transaction.atomic
def replace_nomination_assignment(nomination, role_position, faculty, actor, reason=''):
    """Use the group roster rules for the single-position endpoint too."""
    from .panel_rosters import update_roster
    if is_group_member(actor, nomination):
        raise WorkflowError('Only your adviser or Department Head may manage the roster.', 'forbidden')
    roster = nomination_roster(nomination)
    entry = next((entry for entry in roster if entry['role'] == role_position), None)
    if not entry or not faculty:
        raise WorkflowError('Select a valid position and faculty member.')
    previous = [item['faculty_id'] for item in roster]
    entry['faculty_id'] = faculty.pk
    update_roster(actor, {'student_id': nomination.user_id, 'nomination_id': nomination.pk,
                          'previous_ids': previous, 'attempt': nomination.current_attempt,
                          'faculty_roster': roster, 'reason': reason})
    nomination.refresh_from_db()
    return None, False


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


def notify_adviser_review(app):
    adviser = app.adviser or (app.nomination.adviser if app.nomination_id else None)
    if not adviser or not adviser.user_id or not adviser.user.is_active:
        return
    if Notification.objects.filter(recipient=adviser.user, category='application_review',
                                   metadata__application_id=app.pk, metadata__attempt=app.current_attempt).exists():
        return
    notify(adviser.user, 'Defense application for review',
           f'{app.research_title or "A defense application"} is ready for your endorsement.',
           'application_review', f'/panel/reviews?queue={stage_of(app)}',
           {'application_id': app.pk, 'attempt': app.current_attempt})


def _invalidate_endorsement_for_reselection(app, actor=None, reason=''):
    """Invalidate prior endorsement/reviews for current attempt when panel changes.

    Preserves all previous decisions/signatures by moving to a new attempt and
    cloning assignments; old attempt retains PanelApproval/DefenseApprovalRecord history.
    """
    cancel_schedule(app)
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
    if panel_confirmations(app)['all_accepted']:
        notify_adviser_review(app)


def _clone_active_assignments_to_attempt_keeping_source_attempt(app, source_attempt, new_attempt):
    """Clone active assignments from source attempt into new attempt; mark source rows inactive.

    Declined assignments are NOT cloned into the new attempt: they remain
    as inactive history on the source attempt and must be replaced through
    fresh reselection, so the declining panelist gains no access to the
    new attempt.
    """
    current = list(PanelAssignment.objects.filter(application=app, attempt=source_attempt, is_active=True).order_by('assignmentID'))
    PanelAssignment.objects.filter(application=app, attempt=source_attempt, is_active=True).update(is_active=False)
    clones = []
    for a in current:
        if a.response == 'declined' and a.position != 'adviser':
            continue
        adviser = a.position == 'adviser'
        inherited = a.response == 'accepted' and not adviser
        clones.append(PanelAssignment(
            application=app, panelist_id=a.panelist_id, position=a.position, slot=a.slot,
            attempt=new_attempt, assigned_by_id=a.assigned_by_id,
            source='adviser' if adviser else 'roster' if inherited else a.source,
            response='assigned' if adviser else a.response,
            is_correction=a.is_correction, is_active=True,
        ))
    if clones:
        PanelAssignment.objects.bulk_create(clones)


@transaction.atomic
def respond_to_assignment(assignment, user, accept, reason='', *, signature_consent=False):
    """A panelist accepts or declines their own assignment."""
    if assignment:
        if assignment.application.nomination_id:
            PanelApplication.objects.select_for_update().get(pk=assignment.application.nomination_id)
        ApplicationDefense.objects.select_for_update().only('pk').get(pk=assignment.application_id)
        PanelAssignment.objects.select_for_update().get(pk=assignment.pk)
        assignment.refresh_from_db()
    if not assignment or not assignment.is_active or assignment.attempt != assignment.application.current_attempt:
        raise WorkflowError('This assignment is no longer active.', 'invalid')
    if (assignment.position == 'adviser' or assignment.source not in ('direct', 'nomination')
            or _can_act_as_adviser_for_app(user, assignment.application)):
        raise WorkflowError('This assignment does not require an invitation response.', 'forbidden')
    if assignment.response != 'pending':
        raise WorkflowError('You have already responded to this assignment.', 'invalid')
    faculty = get_faculty_profile(user)
    panelist = getattr(assignment, 'panelist', None)
    # Identity is membership-based only: the panelist Faculty record must be
    # linked to this login account (directly or via the user's own faculty
    # profile). Name-string matching never grants assignment access.
    is_assigned_user = bool(
        panelist
        and (
            (panelist.user_id and panelist.user_id == getattr(user, 'userID', None))
            or (faculty and assignment.panelist_id == faculty.facultyID)
        )
    )
    if not is_assigned_user:
        raise WorkflowError('Only the assigned panelist may respond to this invitation.', 'forbidden')
    if not faculty:
        faculty = panelist
    app = assignment.application
    if nomination_in_progress(app):
        if (app.nomination.status not in ('panel_invited', 'adviser_approved', 'replacement_required')
                or not app.nomination.adviser_approved_at
                or assignment.created_at < app.nomination.adviser_approved_at):
            raise WorkflowError('This invitation is no longer active.', 'locked')
    if app.status == 'approved':
        raise WorkflowError('The assignment is closed for this review attempt.', 'locked')
    reason_text = '' if reason is None else str(reason).strip()
    if not accept and not reason_text:
        raise WorkflowError('Enter a reason before declining this invitation.', 'reason_required')
    if len(reason_text) > 1000:
        raise WorkflowError('Decline reason must be 1000 characters or fewer.', 'invalid')
    # Panel registration approval is required to ACCEPT (participate).
    # Declining remains available to unapproved panelists so a pending
    # invitation can always be resolved with a recorded reason.
    if accept and faculty and faculty.user_id:
        ensure_panel_registration_approved(faculty.user)

    if accept:
        # Block acceptance when this panelist already has a confirmed
        # overlapping defense commitment. Any schedule already proposed or
        # confirmed for this application (current attempt) is checked
        # against the panelist's confirmed commitments on other defenses
        # using the half-open interval rule in find_schedule_conflicts().
        for sched in DefenseSchedule.objects.filter(
            application=app, attempt=app.current_attempt, is_active=True,
            status__in=('proposed', 'confirmed'),
        ):
            if assignment.panelist_id not in schedule_faculty_ids(sched):
                continue
            conflicts = find_schedule_conflicts(
                app, sched.defense_date, sched.start_time, sched.end_time,
                exclude_schedule_id=sched.scheduleID,
            )
            mine = [
                c for c in conflicts
                if assignment.panelist_id in (c.get('conflicting_faculty_ids') or [])
            ]
            if mine:
                detail = '; '.join(
                    f'{c["stage_label"]} {c["group"]} on {c["date"]} {c["start_time"]}'
                    for c in mine
                )
                transaction.on_commit(
                    lambda s=sched, m=mine, u=user: notify_schedule_conflicts(s, m, u)
                )
                err = WorkflowError(
                    f'Cannot accept invitation due to a confirmed schedule conflict: {detail}',
                    'conflict',
                )
                err.conflicts = mine
                raise err

    # Keep invitation history independent of subsequent edits to the application.
    snapshot = _consented_signature(user, signature_consent, faculty) if accept else None
    invitation_snapshot = {
        'research_title': app.research_title, 'lead_researcher': app.lead_researcher,
        'department': app.department, 'status': app.status,
        'adviser_name': app.adviser.name if app.adviser else '',
        'student_email': app.user.email if app.user_id else '',
    }
    assignment.response = 'accepted' if accept else 'declined'
    assignment.response_reason = '' if accept else reason_text
    assignment.responded_at = timezone.now()
    assignment.save(update_fields=['response', 'response_reason', 'responded_at', 'updated_at'])

    reviewing_nomination = nomination_in_progress(app)
    if reviewing_nomination:
        _record_nomination_decision(app.nomination, user, assignment.position, assignment.response,
                                    assignment.response_reason, assignment.responded_at, faculty, snapshot)
    if not accept and reviewing_nomination:
        app.nomination.status = 'replacement_required'
        app.nomination.save(update_fields=['status'])
    elif not accept:
        # Decline requires reselection; preserve history and invalidate prior endorsement/approvals flow.
        if app.adviser_endorsed_at or is_endorsed_for_attempt(app) or app.status in ('adviser_endorsed', 'panel_review', 'recommended'):
            _invalidate_endorsement_for_reselection(app, actor=user, reason=f'Panelist declined: {faculty.name}. {assignment.response_reason}')
        else:
            app.panel_locked = False
            if app.status not in ('submitted', 'pending'):
                app.status = 'draft'
            app.decision_reason = f'Panelist declined: {faculty.name}. Replacement is required.'
            app.save(update_fields=['panel_locked', 'status', 'decision_reason'])

    if not accept:
        adviser = app.adviser or (app.nomination.adviser if app.nomination_id else None)
        if adviser and adviser.user_id:
            notify(adviser.user, 'Panel replacement needed',
                   f'{faculty.name} declined for {app.research_title}: {reason_text}. Select a replacement.',
                   'workflow', '/panel/students', {'application_id': app.pk, 'assignment_id': assignment.pk})
    refresh_panel_lock(app)
    sync_nomination_approval_from_invitations(getattr(app, 'nomination', None))
    log_audit(
        user, 'application.panel_response', target=app,
        summary=f'{faculty.name} {assignment.response} the panel assignment.',
        metadata={'assignment_id': assignment.assignmentID, 'response': assignment.response,
                  'reason': assignment.response_reason, 'invitation': invitation_snapshot},
    )
    if reviewing_nomination:
        if accept and nomination_ready(app.nomination, list(active_assignments(app))):
            notify_department_heads(app.department, 'Panel nomination ready for final approval',
                                    f'All nominees accepted for {app.research_title}.',
                                    '/faculty/nominations', {'nomination_id': app.nomination_id})
    else:
        notify_department_heads(
            app.department, 'Panel invitation response',
            f'{faculty.name} {assignment.response} an invitation for {app.research_title or "a defense"}.'
            + (f' Reason: {assignment.response_reason}' if assignment.response_reason else ''),
            f'/faculty/applications?id={app.pk}',
            {'application_id': app.applicationID, 'assignment_id': assignment.assignmentID},
        )
    student_recipients = {app.user_id}
    student_recipients.update(app.group_members.values_list('userID', flat=True))
    for recipient in UserAccount.objects.filter(
        userID__in=[uid for uid in student_recipients if uid], is_active=True,
    ):
        link = (
            f'/user/panel-nomination?nomination_id={app.nomination_id}' if reviewing_nomination
            else f'/user/defense-application/{stage_of(app)}'
        )
        notify(
            recipient, 'Panel invitation response',
            f'{faculty.name} {assignment.response} an invitation for {app.research_title or "a defense"}.'
            + (f' Reason: {assignment.response_reason}' if assignment.response_reason else '')
            + (' Your adviser will select a replacement before you resubmit.' if reviewing_nomination and not accept else ''),
            'panel_response', link,
            {
                'application_id': app.applicationID,
                'assignment_id': assignment.assignmentID,
                'response': assignment.response,
                'reason': assignment.response_reason,
                'nomination_id': app.nomination_id,
            },
        )
    if accept and app.status in ('submitted', 'pending') and panel_confirmations(app)['all_accepted']:
        notify_adviser_review(app)
    return assignment


# ---------------------------------------------------------------------------
# Signature + panel approval
# ---------------------------------------------------------------------------
def _assigned_panelist_assignment(app, user):
    """Resolve (faculty, assignment) by linked identity only.

    The Faculty record must be linked to this login account. Name-string
    matching against unlinked faculty records is never sufficient.
    """
    if _can_act_as_adviser_for_app(user, app):
        return None, None
    faculty = get_faculty_profile(user)
    assignment = active_assignment_for_panelist(app, faculty) if faculty else None
    if not assignment:
        assignment = active_assignments(app).filter(panelist__user=user).first()
    if assignment and assignment.panelist and assignment.panelist.user_id:
        if assignment.panelist.user_id != getattr(user, 'userID', None):
            assignment = None
    if assignment and not faculty:
        faculty = assignment.panelist
    return faculty, assignment


def _profile_signature_content(user):
    """Return (name, bytes) of the user's centralized profile signature."""
    if user is not None and getattr(user, 'userID', None):
        # The DB row is authoritative (a cached instance may hold a stale
        # signature filename after the profile signature was replaced).
        try:
            user.refresh_from_db(fields=['signature'])
        except Exception:
            pass
    signature = getattr(user, 'signature', None) if user else None
    if not signature:
        return None
    try:
        path = signature.path
    except Exception:
        return None
    if not path or not os.path.exists(path):
        return None
    with open(path, 'rb') as handle:
        content = handle.read()
    if not _signature_magic_format(content[:64]):
        return None
    ext = os.path.splitext(path)[1].lower() or '.png'
    if ext not in ('.png', '.jpg', '.jpeg', '.gif', '.webp'):
        ext = '.png'
    return (f'profile_{user.userID}_{uuid.uuid4().hex[:12]}{ext}', content)


def _signature_snapshot_content(user, faculty=None):
    """Bytes to snapshot for an approval: profile signature first, then the
    legacy panel-registration signature. Returns (name, bytes, source)."""
    profile = _profile_signature_content(user)
    if profile:
        return (profile[0], profile[1], 'profile')
    registered = _registered_signature_content(faculty) if faculty else None
    if registered:
        return (registered[0], registered[1], 'panel_registration')
    return None


def _consented_signature(user, consent, faculty=None):
    # Multipart requests carry strings. Never treat arbitrary truthy values as consent.
    if consent is not True and consent not in ('true', 'True'):
        raise WorkflowError('Authorize use of your saved e-signature before signing.', 'signature_consent_required')
    snapshot = _signature_snapshot_content(user, faculty)
    if not snapshot:
        raise WorkflowError('Please set up your e-signature in Profile', 'signature_required')
    return snapshot


def _registered_signature_content(faculty):
    """Return (name, bytes) of the panelist's registered e-signature, if usable."""
    if not faculty or not getattr(faculty, 'user_id', None):
        return None
    reg = PanelRegistration.objects.filter(user_id=faculty.user_id).first()
    if not reg or not reg.signature:
        return None
    try:
        path = reg.signature.path
    except Exception:
        return None
    if not path or not os.path.exists(path):
        return None
    with open(path, 'rb') as handle:
        content = handle.read()
    if not _signature_magic_format(content[:64]):
        return None
    ext = os.path.splitext(path)[1].lower() or '.png'
    if ext not in ('.png', '.jpg', '.jpeg', '.gif', '.webp'):
        ext = '.png'
    return (f'panel_{faculty.facultyID}_{uuid.uuid4().hex[:12]}{ext}', content)


@transaction.atomic
def attach_signature(app, user, file_obj, *, signature_consent=False):
    """Attach the signed image to *this* panelist's approval for *this* app."""
    faculty, assignment = _assigned_panelist_assignment(app, user)
    if not assignment or assignment.response != 'accepted' or assignment.position == 'adviser':
        raise WorkflowError('Only an assigned panelist who accepted may attach a signature.', 'forbidden')
    if faculty and faculty.user_id:
        ensure_panel_registration_approved(faculty.user)
    if app.status not in ('submitted', 'pending', 'panel_review'):
        raise WorkflowError('Signatures may only be attached during panel review.', 'locked')
    from django.core.files.base import ContentFile
    snap_name, snap_content, signature_source = _consented_signature(user, signature_consent, faculty)
    content = ContentFile(snap_content, name=snap_name)
    approval, _ = PanelApproval.objects.get_or_create(
        application=app, panelist=faculty, attempt=app.current_attempt,
        defaults={'assignment': assignment, 'reviewer': user, 'status': 'pending'},
    )
    if approval.status in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('This decision is already recorded; it cannot be changed.', 'locked')
    approval.signature.save(content.name, content, save=True)
    log_audit(user, 'application.signature_attached', target=app,
              summary=f'{faculty.name} attached an approval signature.',
              metadata={'approval_id': approval.approvalID, 'attempt': app.current_attempt, 'signature_source': signature_source})
    notify(app.user, 'Panel signature attached',
           f'{faculty.name} attached their signature for {app.research_title or "a defense application"}.',
           'workflow', f'/user/defense-application/{stage_of(app)}',
           {'application_id': app.applicationID, 'attempt': app.current_attempt})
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
    if app.adviser_id and not is_endorsed_for_attempt(app):
        return False, 'Waiting for Adviser endorsement.'
    if app.panel_chair_id and by_reviewer.get(app.panel_chair_id) != 'approved':
        return False, f'Waiting for {app.panel_chair.name} to approve.'
    return True, ''


def _group_member_names(app):
    names = []
    seen = set()
    members = list(app.group_members.all()) if app.pk else []
    if app.user_id and app.user not in members:
        members = [app.user, *members]
    for member in members:
        label = full_name(member) or getattr(member, 'email', '')
        if label and label.casefold() not in seen:
            seen.add(label.casefold())
            names.append(label)
    if not names:
        for proponent in (app.proponents or []):
            label = proponent.get('name') if isinstance(proponent, dict) else str(proponent)
            if label and label.casefold() not in seen:
                seen.add(label.casefold())
                names.append(label)
    return names


def my_groups_for_user(user):
    """Separate Adviser and Panelist group lists for the signed-in faculty.

    Advising groups come from applications whose adviser of record is the
    user's Faculty profile (plus pre-defense nominations naming them
    adviser). Panelist groups come only from *accepted* active panel
    assignments in non-adviser positions — pending invitations are never
    treated as confirmed assignments. A faculty member with both roles
    appears in both lists, independently.
    """
    faculty = get_faculty_profile(user)
    if not faculty:
        return {'advising': [], 'panelist': []}

    advising = []
    seen_app_ids = set()
    apps = (
        ApplicationDefense.objects.filter(adviser_id=faculty.facultyID)
        .select_related('user', 'nomination')
        .order_by('-created_at', '-applicationID')
    )
    for app in apps:
        seen_app_ids.add(app.applicationID)
        owner_registration = (
            serialize_student_registration(app.user)['status'] if app.user_id else 'draft'
        )
        advising.append({
            'kind': 'application',
            'application_id': app.applicationID,
            'nomination_id': app.nomination_id,
            'research_title': app.research_title or '',
            'lead_researcher': app.lead_researcher or '',
            'department': app.department or '',
            'stage': stage_of(app),
            'status': app.status,
            'group_members': _group_member_names(app),
            'registration_status': owner_registration,
            'pending_requirements': submission_blockers(app),
        })
    # Pre-defense nominations naming this faculty as adviser (no seeded
    # defense application in the advising list above yet).
    for nomination in PanelApplication.objects.filter(user__isnull=False).order_by('-created_at', '-panelID'):
        roster = nomination.faculty_roster or nomination_roster(nomination)
        adviser_entry = next((e for e in roster if e.get('role') == 'adviser'), None)
        if not adviser_entry or adviser_entry.get('faculty_id') != faculty.facultyID:
            continue
        seeded = seeded_nomination_application(nomination)
        if seeded and seeded.applicationID in seen_app_ids:
            continue
        member_names = []
        seen = set()
        for member in nomination.group_members.all():
            label = full_name(member) or getattr(member, 'email', '')
            if label and label.casefold() not in seen:
                seen.add(label.casefold())
                member_names.append(label)
        for proponent in (nomination.proponents or []):
            label = proponent.get('name') if isinstance(proponent, dict) else str(proponent)
            if label and label.casefold() not in seen:
                seen.add(label.casefold())
                member_names.append(label)
        advising.append({
            'kind': 'nomination',
            'application_id': seeded.applicationID if seeded else None,
            'nomination_id': nomination.panelID,
            'research_title': nomination.research_title or '',
            'lead_researcher': nomination.lead_researcher or '',
            'department': nomination.department or '',
            'stage': 'panel_nomination',
            'status': nomination.status,
            'group_members': member_names,
            'registration_status': (
                serialize_student_registration(nomination.user)['status']
                if nomination.user_id else 'draft'
            ),
            'pending_requirements': nomination_blockers(nomination),
        })

    panelist = []
    assignments = (
        PanelAssignment.objects.filter(
            panelist_id=faculty.facultyID, is_active=True,
            application__current_attempt=F('attempt'),
        )
        .exclude(position='adviser')
        .exclude(application__adviser=faculty)
        .filter(response='accepted')
        .select_related('application', 'application__user', 'application__nomination')
        .order_by('-updated_at', '-assignmentID')
    )
    for assignment in assignments:
        app = assignment.application
        pending = []
        if app.status == 'panel_review':
            my_approval = PanelApproval.objects.filter(
                application=app, panelist_id=faculty.facultyID,
                attempt=app.current_attempt, status='approved',
            ).first()
            if not my_approval:
                pending.append('Panel review decision pending')
        panelist.append({
            'kind': 'application',
            'application_id': app.applicationID,
            'nomination_id': app.nomination_id,
            'assignment_id': assignment.assignmentID,
            'research_title': app.research_title or '',
            'lead_researcher': app.lead_researcher or '',
            'department': app.department or '',
            'stage': stage_of(app),
            'status': app.status,
            'group_members': _group_member_names(app),
            'position': assignment.position,
            'position_label': assignment.get_position_display(),
            'invitation_status': assignment.response,
            'pending_requirements': pending,
        })
    return {'advising': advising, 'panelist': panelist}


# ---------------------------------------------------------------------------
# Panel workspace: assigned students / assignments / evaluations
#
# Database-level, paginated listings scoped to the signed-in panel member's
# Faculty profile. Authorization mirrors my_groups_for_user semantics:
# advising = applications whose adviser of record is this faculty;
# panelist = accepted, active, current-attempt, non-adviser assignments.
# Pending invitations are never treated as confirmed assignments here.
# ---------------------------------------------------------------------------

PANEL_DECIDED_STATUSES = ('approved', 'rejected', 'revision_required')
_PANELIST_POSITIONS = ('panel_chair', 'panel1', 'panel2', 'panel3', 'extra')


def _panelist_assignment_q(faculty_id, prefix='panel_assignments'):
    return Q(
        **{
            f'{prefix}__panelist_id': faculty_id,
            f'{prefix}__is_active': True,
            f'{prefix}__attempt': F('current_attempt') if prefix == 'panel_assignments' else F('application__current_attempt'),
            f'{prefix}__response': 'accepted',
            f'{prefix}__position__in': _PANELIST_POSITIONS,
        }
    )


def _next_schedule_subquery(ref_field='pk', output='scheduleID'):
    today = timezone.localdate()
    return Subquery(
        DefenseSchedule.objects.filter(
            application=OuterRef(ref_field), is_active=True,
            attempt=F('application__current_attempt'),
            status='confirmed', application__status='approved', defense_date__gte=today,
        ).filter(Q(stage=F('application__defense_type')) | Q(stage=''))
        .order_by('-scheduleID').values(output)[:1]
    )


def _schedule_brief(schedule):
    if not schedule:
        return None
    return {
        'schedule_id': schedule.scheduleID,
        'date': schedule.defense_date.isoformat() if schedule.defense_date else None,
        'start_time': schedule.start_time.strftime('%H:%M') if schedule.start_time else None,
        'end_time': schedule.end_time.strftime('%H:%M') if schedule.end_time else None,
        'venue_or_link': schedule.venue_or_link or '',
        'status': schedule.status,
        'stage': schedule.stage or '',
    }


def _lead_student_number(app):
    owner = getattr(app, 'user', None)
    if owner and owner.pk:
        try:
            props = list(owner.registration_proponents.all())
        except Exception:
            props = []
        lead = next((p for p in props if p.is_lead), props[0] if props else None)
        if lead and (lead.student_number or '').strip():
            return lead.student_number
    for proponent in (app.proponents or []):
        if isinstance(proponent, dict) and (proponent.get('student_number') or '').strip():
            return proponent['student_number']
    return ''


def _my_panelist_assignment(app, faculty):
    if not faculty:
        return None
    return next((
        a for a in app.panel_assignments.all()
        if a.panelist_id == faculty.facultyID and a.is_active
        and a.attempt == app.current_attempt and a.response == 'accepted'
        and a.position in _PANELIST_POSITIONS
    ), None)


def _panel_role(app, faculty):
    is_adviser = bool(faculty and (app.adviser_id or (app.nomination_id and app.nomination.adviser_id)) == faculty.pk)
    mine = _my_panelist_assignment(app, faculty)
    if is_adviser and mine:
        return 'adviser_and_panelist', 'Adviser & Panelist', mine
    if is_adviser:
        return 'adviser', 'Research Adviser', None
    if mine:
        return 'panelist', mine.get_position_display(), mine
    return '', '', mine


def _empty_page(params):
    _items, meta = paginate_queryset(
        ApplicationDefense.objects.none(), params.get('page'), params.get('page_size'),
        default_size=10, max_size=50,
    )
    return {**meta, 'results': []}


def _apply_panel_filters(qs, params, prefix=''):
    """Shared q/department/stage filtering for application-based listings."""
    p = prefix
    q = (params.get('q') or params.get('search') or '').strip()
    if q:
        qs = qs.filter(Q(
            **{f'{p}research_title__icontains': q},
        ) | Q(**{f'{p}lead_researcher__icontains': q}) | Q(**{f'{p}department__icontains': q}) | Q(**{
            f'{p}user__first_name__icontains': q,
        }) | Q(**{f'{p}user__last_name__icontains': q}) | Q(**{f'{p}user__email__icontains': q}) | Q(**{
            f'{p}group_members__first_name__icontains': q,
        }) | Q(**{f'{p}group_members__last_name__icontains': q}) | Q(**{f'{p}group_members__email__icontains': q}) | Q(**{
            f'{p}user__registration_proponents__student_number__icontains': q,
        }))
    department = (params.get('department') or '').strip()
    if department:
        values = matching_department_values(department, list(Department.objects.all()))
        qs = qs.filter(**{f'{p}department__in': values})
    stage = (params.get('stage') or params.get('defense_type') or '').strip().lower()
    if stage and stage != 'panel_nomination':
        qs = qs.filter(**{f'{p}defense_type': stage})
    return qs


def _apply_panel_sort(qs, params, default_order):
    sort = (params.get('sort') or params.get('ordering') or '').strip().lower()
    if sort in ('title', 'research_title'):
        return qs.order_by('research_title', '-created_at', '-applicationID')
    if sort in ('lead', 'student', 'student_name'):
        return qs.order_by('lead_researcher', '-created_at', '-applicationID')
    if sort in ('defense_date', 'next_defense'):
        return qs.order_by(F('_next_date').asc(nulls_last=True), '-created_at', '-applicationID')
    if sort in ('oldest',):
        return qs.order_by('created_at', 'applicationID')
    return qs.order_by(*default_order)


def _schedule_map_for(ids):
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {s.scheduleID: s for s in DefenseSchedule.objects.filter(
        scheduleID__in=ids).select_related('application') if schedule_is_published(s)}


def _research_group_key(app):
    # Older applications predate nomination foreign keys.
    if app.nomination_id:
        return f'nomination:{app.nomination_id}'
    if app.user_id:
        if app.research_title:
            matches = list(PanelApplication.objects.filter(
                user_id=app.user_id, research_title__iexact=app.research_title.strip(),
            ).values_list('pk', flat=True)[:2])
            if len(matches) == 1:
                return f'nomination:{matches[0]}'
        return f'legacy:{app.user_id}:{normalize_title(app.research_title)}'
    return f'application:{app.pk}'


def _registration_rows(faculty, *, directory_ids=None):
    adviser_ids = directory_ids if directory_ids is not None else [faculty.pk]
    students = UserAccount.objects.filter(
        is_active=True, account_type='student', registration_adviser_id__in=adviser_ids,
    ).filter(Q(registration_status='approved') | Q(registration_legacy_exempt=True))
    nominations = PanelApplication.objects.filter(
        Q(adviser_id__in=adviser_ids) | Q(adviser=None, user__in=students),
        Q(user__registration_status='approved') | Q(user__registration_legacy_exempt=True),
        user__is_active=True, user__account_type='student',
    ).exclude(Exists(ApplicationDefense.objects.filter(nomination=OuterRef('pk'))))
    unassigned = students.exclude(Exists(PanelApplication.objects.filter(user=OuterRef('pk')))).exclude(
        Exists(ApplicationDefense.objects.filter(user=OuterRef('pk'))))
    for records in (nominations.select_related('user').prefetch_related('user__registration_proponents'),
                    unassigned.prefetch_related('registration_proponents')):
        for record in records:
            nom = record if isinstance(record, PanelApplication) else None
            student = nom.user if nom else record
            if not student_registration_gate(student)[0]:
                continue
            people = list(student.registration_proponents.all())
            lead = next((p for p in people if p.is_lead), None)
            name = (nom and nom.lead_researcher) or (lead and lead.name) or full_name(student) or student.email
            department = student.registration_department or student.department or (nom and nom.department) or ''
            if directory_ids is not None and nom and nom.department:
                department = nom.department
            date = nom.created_at if nom else student.registration_approved_at or student.registration_submitted_at
            yield {
                **({'faculty_id': (nom and nom.adviser_id) or student.registration_adviser_id}
                   if directory_ids is not None else {}),
                'id': f'group-{student.pk}-{nom.pk if nom else "new"}', 'application_id': None,
                'nomination_id': nom.pk if nom else None, 'research_title': (nom and nom.research_title) or '',
                'lead_researcher': name, 'department': department, 'stage': 'panel_nomination',
                'stage_label': 'Panel Nomination', 'status': nom.status if nom and nom.status != 'draft' else 'awaiting_submission',
                'student': {'user_id': student.pk, 'name': name, 'email': student.email,
                            'department': department, 'student_number': lead.student_number if lead else ''},
                'group_members': [p.name for p in people], 'proponent_count': len(people),
                'my_role': 'adviser', 'my_role_label': 'Adviser', 'position': 'adviser', 'position_label': 'Adviser',
                'next_defense': None, 'created_at': _queue_iso(date), 'submitted_at': _queue_iso(nom.submitted_at) if nom else None,
            }


def list_panel_students(user, params):
    """Paginated assigned-students listing for the panel workspace."""
    params = params or {}
    faculty = get_faculty_profile(user)
    if not faculty or not has_role(user, 'panel') or is_admin(user):
        result = _empty_page(params)
        result['stats'] = dict.fromkeys(('total_students', 'active_research_groups', 'active_advisees',
                                         'panel_assignments', 'students_with_upcoming_defenses', 'completed_defenses'), 0)
        return result
    base = ApplicationDefense.objects.filter(
        Q(adviser=faculty) | Q(adviser=None, nomination__adviser=faculty) | _panelist_assignment_q(faculty.pk)
    ).distinct().select_related('user', 'nomination').prefetch_related(
        'panel_assignments', 'group_members', 'user__registration_proponents',
    ).annotate(_next_schedule_id=_next_schedule_subquery())
    # Select the highest accessible stage before applying filters or pagination.
    ranks = {'concept': 1, 'proposal': 2, 'final': 3}
    groups = {}
    for app in base.order_by('pk'):
        key = _research_group_key(app)
        if key not in groups or ranks.get(stage_of(app), 0) >= ranks.get(stage_of(groups[key]), 0):
            groups[key] = app
    results = [row for row in _registration_rows(faculty)
               if f"nomination:{row['nomination_id']}" not in groups]
    ranges = period_ranges(params.get('period'))
    return student_group_page(faculty, params, [
        a for a in groups.values() if includes(ranges, a.submitted_at or a.created_at)
    ], [r for r in results if includes(ranges, r['submitted_at'] or r['created_at'])])


def student_group_page(faculty, params, applications, results, positions=None):
    schedule_map = _schedule_map_for([a._next_schedule_id for a in applications])
    for app in applications:
        owner = app.user
        role_key, role_label, mine = _panel_role(app, faculty)
        if positions is not None:
            position = positions[app.pk]
            role_key = 'adviser' if position == 'adviser' else 'panelist'
            role_label = {'adviser': 'Adviser', 'chair': 'Panel Chair', 'member': 'Panel Member'}[position]
        stage = stage_of(app)
        results.append({
            'application_id': app.applicationID,
            'id': app.applicationID,
            'nomination_id': app.nomination_id,
            'research_title': app.research_title or '',
            'lead_researcher': app.lead_researcher or '',
            'student': {
                'user_id': owner.userID if owner else None,
                'name': full_name(owner) if owner else (app.lead_researcher or ''),
                'email': (owner.email if owner else '') or '',
                'student_number': _lead_student_number(app),
                'department': (owner.department if owner else '') or app.department or '',
            },
            'department': app.department or '',
            'stage': stage,
            'stage_label': STAGE_LABELS.get(stage, stage),
            'status': app.status,
            'group_members': list(dict.fromkeys([
                *_group_member_names(app), *(p['name'] for p in normalize_proponents(app.proponents)),
            ])),
            'proponent_count': len(app.proponents or []),
            'my_role': role_key,
            'my_role_label': role_label,
            'position': mine.position if mine else ('adviser' if app.adviser_id == faculty.facultyID else ''),
            'position_label': mine.get_position_display() if mine else ('Research Adviser' if app.adviser_id == faculty.facultyID else ''),
            'next_defense': _schedule_brief(schedule_map.get(getattr(app, '_next_schedule_id', None))),
            'submitted_at': app.submitted_at.isoformat() if app.submitted_at else None,
            'created_at': app.created_at.isoformat() if app.created_at else None,
            'registration_status': (getattr(owner, 'registration_status', '') or 'draft') if owner else 'draft',
        })
        if app.status == 'draft' and app.nomination_id and app.nomination.status != 'approved':
            results[-1].update(stage='panel_nomination', stage_label='Panel Nomination',
                               status=app.nomination.status if app.nomination.status != 'draft' else 'awaiting_submission')

    def active(row):
        return not (row['stage'] == 'final' and row['status'] == 'approved')

    stats = {
        'total_students': len({r['student']['user_id'] for r in results}),
        'active_research_groups': sum(active(r) for r in results),
        'active_advisees': sum(active(r) and r['my_role'].startswith('adviser') for r in results),
        'panel_assignments': sum(active(r) and 'panelist' in r['my_role'] for r in results),
        'students_with_upcoming_defenses': len(schedule_map),
        'completed_defenses': sum(not active(r) if positions is not None else r['status'] == 'approved' for r in results),
    }
    query = (params.get('q') or params.get('search') or '').strip().casefold()
    department = params.get('department')
    departments = matching_department_values(department, list(Department.objects.all())) if department else None
    stage = params.get('stage') or params.get('defense_type')
    role = params.get('role')
    status = params.get('status')

    def matches(row):
        if positions is not None:
            show_active = params.get('tab') != 'completed'
            if active(row) != show_active:
                return False
        if role in ('adviser', 'panelist') and role not in row['my_role']:
            return False
        if status == 'active' and not active(row):
            return False
        if status and status != 'active' and status != row['status']:
            return False
        if (stage and stage != row['stage']) or (departments and row['department'] not in departments):
            return False
        if not query:
            return True
        student = row['student']
        fields = (row['research_title'], row['lead_researcher'], student['name'], student['email'],
                  student['student_number'], row['department'], *row['group_members'])
        return any(query in (field or '').casefold() for field in fields)

    rows = list(filter(matches, results))
    sort = params.get('sort') or params.get('ordering')
    rows.sort(key=lambda r: (r.get('submitted_at') or r.get('created_at') or '', str(r['id'])), reverse=sort != 'oldest')
    if sort in ('title', 'research_title'):
        rows.sort(key=lambda r: r['research_title'].casefold())
    elif sort in ('student', 'lead', 'student_name'):
        rows.sort(key=lambda r: (r['lead_researcher'] or r['student']['name']).casefold())
    elif sort in ('defense_date', 'next_defense'):
        rows.sort(key=lambda r: (r['next_defense'] or {}).get('date') or '9999')
    items, meta = paginate_queryset(rows, params.get('page'), params.get('page_size'), default_size=10, max_size=50)
    return {**meta, 'results': items, 'stats': stats}


def panel_faculty_can_view_student(app, faculty):
    """Panel-side visibility mirroring can_view_application's assignment rules."""
    if not faculty or not app:
        return False
    if (app.adviser_id or (app.nomination_id and app.nomination.adviser_id)) == faculty.pk:
        return True
    if _my_panelist_assignment(app, faculty):
        return True
    assignments = list(app.panel_assignments.all())
    if any(
        a.panelist_id == faculty.facultyID and a.is_active
        and a.attempt == app.current_attempt and a.response == 'accepted'
        for a in assignments
    ):
        return True
    if not assignments:
        legacy_ids = {app.adviser_id, app.panel_chair_id, app.panel1_id, app.panel2_id, app.panel3_id}
        return faculty.facultyID in legacy_ids
    return False


def get_panel_student_detail(user, application_id, *, directory_faculty=None, in_scope=None):
    faculty = directory_faculty or get_faculty_profile(user)
    if not directory_faculty and (not faculty or not has_role(user, 'panel') or is_admin(user)):
        raise WorkflowError('Panel/Faculty access required.', 'forbidden')
    app = (
        ApplicationDefense.objects.select_related(
            'user', 'adviser', 'panel_chair', 'panel1', 'panel2', 'panel3', 'nomination',
        ).prefetch_related(
            'panel_assignments', 'group_members', 'user__registration_proponents',
            'schedules', 'panel_approvals',
        ).filter(pk=application_id).first()
    )
    if not app:
        raise WorkflowError('Student record not found.', 'not_found')
    def visible(record):
        if directory_faculty:
            return in_scope(record.department or (record.nomination and record.nomination.department)
                            or (record.user and record.user.department))
        return panel_faculty_can_view_student(record, faculty)

    if not visible(app):
        raise WorkflowError('You are not assigned to this student record.', 'forbidden')
    owner = app.user
    role_key, role_label, mine = _panel_role(app, faculty)
    stage = stage_of(app)
    proponents = []
    for proponent in (app.proponents or []):
        if isinstance(proponent, dict):
            proponents.append({
                'name': proponent.get('name') or '',
                'email': proponent.get('email') or '',
                'student_number': proponent.get('student_number') or '',
                'is_lead': bool(proponent.get('is_lead')),
                'user_id': proponent.get('user'),
            })
        elif proponent:
            proponents.append({'name': str(proponent), 'email': '', 'student_number': '', 'is_lead': False, 'user_id': None})
    documents = []
    application = serialize_application(app, user)
    if application['signed_form_ready']:
        documents.append({'label': 'Defense application PDF', 'file_name': application['pdf_file'], 'has_file': True})
    if app.final_approval_signature:
        documents.append({'label': 'Final approval signature', 'file_name': app.final_approval_signature.name, 'has_file': True})
    nomination = app.nomination
    if nomination:
        if nomination.docx_file:
            documents.append({'label': 'Panel nomination form (DOCX)', 'file_name': nomination.docx_file.name, 'has_file': True})
        if nomination.pdf_file:
            documents.append({'label': 'Panel nomination form (PDF)', 'file_name': nomination.pdf_file.name, 'has_file': True})
    schedules = [application['schedule']] if application['signed_form_ready'] else []
    if not application['faculty_roster']:
        application['faculty_roster'] = assignment_roster(app) if app.panel_assignments.exists() else sanitize_roster([
            {'role': role, 'faculty_id': getattr(app, f'{role}_id', None)} for role, _ in NOMINATION_ROLES
        ])
    application['faculty_roster'] = roster_with_departments(application['faculty_roster'])
    if app.status == 'draft' and nomination and nomination.status != 'approved':
        stage = 'panel_nomination'
    group_key = _research_group_key(app)
    related = Q(nomination=nomination) if nomination else Q(pk=app.pk)
    if owner:
        related |= Q(user=owner, research_title__iexact=app.research_title or '')
    previous = ApplicationDefense.objects.filter(related).exclude(pk=app.pk).prefetch_related('panel_assignments')
    history = []
    from .academic_admin_views import _assigned_panelist, _assigned_adviser, _can_access_record
    for other in [app, *previous]:
        if _research_group_key(other) != group_key or not visible(other):
            continue
        row = application if other == app else serialize_application(other, user)
        if (other.status == 'draft' and not row.get('approval_records') and not row.get('approvals')
                and not other.schedules.exists() and not other.panel_scores.exists() and not other.revision_items.exists()):
            continue
        panel = bool(_assigned_panelist(user, other))
        accessible = _can_access_record(user, other)
        history.append({
            **{key: row.get(key) for key in ('application_id', 'stage_label', 'attempt', 'status',
                'approval_status_label', 'schedule', 'approval_records', 'approvals', 'created_at',
                'submitted_at', 'approved_at')},
            'panel_count': row['panel_confirmations']['count'],
            'panel_approved': len(row['panel_confirmations']['approved']),
            'schedule_history': [
                *[serialize_schedule(s, published=False) for s in other.schedules.filter(
                    attempt__lt=other.current_attempt).filter(Q(stage=stage_of(other)) | Q(stage='')).order_by('pk')],
                *reversed(row.get('schedule_history') or []),
            ],
            'has_revisions': accessible and bool(panel or _assigned_adviser(user, other)) and other.revision_items.exists(),
        })
    history.sort(key=lambda row: row['created_at'] or '')
    return {
        'defense_history': history,
        'can_edit_names': bool(proponents and app.status != 'approved' and app.adviser_id == faculty.pk
                               and _can_act_as_adviser_for_app(user, app)
                               and (not nomination or (nomination.adviser_id == faculty.pk and not
                                    nomination.defenses.filter(defense_type='final', status='approved').exists()))),
        'application': application,
        'student': {
            'user_id': owner.userID if owner else None,
            'name': full_name(owner) if owner else (app.lead_researcher or ''),
            'first_name': (owner.first_name if owner else '') or '',
            'last_name': (owner.last_name if owner else '') or '',
            'email': (owner.email if owner else '') or '',
            'student_number': _lead_student_number(app),
            'department': (owner.department if owner else '') or app.department or '',
            'registration_status': (getattr(owner, 'registration_status', '') or 'draft') if owner else 'draft',
            'registration_department': (getattr(owner, 'registration_department', '') or '') if owner else '',
            'registered_at': owner.registration_submitted_at.isoformat() if owner and getattr(owner, 'registration_submitted_at', None) else None,
        },
        'research': {
            'research_title': app.research_title or '',
            'lead_researcher': app.lead_researcher or '',
            'lead_contactno': app.lead_contactno or '',
            'department': app.department or '',
            'stage': stage,
            'stage_label': 'Panel Nomination' if stage == 'panel_nomination' else STAGE_LABELS.get(stage, stage),
            'status': (nomination.status if nomination.status != 'draft' else 'awaiting_submission') if stage == 'panel_nomination' else app.status,
            'attempt': app.current_attempt,
            'submitted_at': app.submitted_at.isoformat() if app.submitted_at else None,
            'approved_at': app.approved_at.isoformat() if app.approved_at else None,
            'decision_reason': app.decision_reason or '',
            'datetime_defense': application['datetime_defense'] if schedules else '',
            'place_defense': application['place_defense'] if schedules else '',
            'documenter': app.documenter or '',
        },
        'proponents': proponents,
        'group_members': [
            {
                'user_id': member.userID,
                'name': full_name(member) or member.email,
                'email': member.email,
            }
            for member in app.group_members.all()
        ],
        'my_role': role_key,
        'my_role_label': role_label,
        'position_label': mine.get_position_display() if mine else role_label,
        'schedules': schedules,
        'documents': documents,
        'nomination_id': app.nomination_id,
    }


def list_panel_assignments(user, params):
    """Paginated panel assignments for the signed-in faculty member only."""
    params = params or {}
    faculty = get_faculty_profile(user)
    if not faculty:
        return _empty_page(params)
    qs = PanelAssignment.objects.filter(panelist_id=faculty.facultyID)
    is_active_param = (params.get('is_active') or '').strip().lower()
    if is_active_param in ('true', '1', 'false', '0'):
        qs = qs.filter(is_active=is_active_param in ('true', '1'))
    else:
        qs = qs.filter(is_active=True)
    qs = _apply_panel_filters(qs, params, prefix='application__')
    position = (params.get('position') or '').strip().lower()
    if position:
        qs = qs.filter(position=position)
    response = (params.get('response') or params.get('status') or '').strip().lower()
    if response:
        qs = qs.filter(response=response)
    qs = qs.annotate(
        _next_schedule_id=_next_schedule_subquery('application', 'scheduleID'),
        _next_date=_next_schedule_subquery('application', 'defense_date'),
    )
    sort = (params.get('sort') or params.get('ordering') or '').strip().lower()
    if sort in ('title', 'research_title'):
        qs = qs.order_by('application__research_title', '-updated_at', '-assignmentID')
    elif sort in ('defense_date', 'next_defense'):
        qs = qs.order_by(F('_next_date').asc(nulls_last=True), '-updated_at', '-assignmentID')
    elif sort in ('oldest',):
        qs = qs.order_by('updated_at', 'assignmentID')
    else:
        qs = qs.order_by('-updated_at', '-assignmentID')
    qs = qs.select_related('application', 'application__user', 'panelist').prefetch_related('application__group_members')
    items, meta = paginate_queryset(qs, params.get('page'), params.get('page_size'), default_size=10, max_size=50)
    schedule_map = _schedule_map_for([getattr(a, '_next_schedule_id', None) for a in items])
    results = []
    for assignment in items:
        app = assignment.application
        stage = stage_of(app)
        results.append({
            'assignment_id': assignment.assignmentID,
            'application_id': app.applicationID if app else None,
            'research_title': (app.research_title or '') if app else '',
            'lead_researcher': (app.lead_researcher or '') if app else '',
            'group_members': _group_member_names(app) if app else [],
            'department': (app.department or '') if app else '',
            'stage': stage,
            'stage_label': STAGE_LABELS.get(stage, stage),
            'position': assignment.position,
            'position_label': assignment.get_position_display(),
            'slot': assignment.slot,
            'response': assignment.response,
            'response_reason': assignment.response_reason or '',
            'responded_at': assignment.responded_at.isoformat() if assignment.responded_at else None,
            'is_active': assignment.is_active,
            'attempt': assignment.attempt,
            'application_status': app.status if app else '',
            'next_defense': _schedule_brief(schedule_map.get(getattr(assignment, '_next_schedule_id', None))),
            'updated_at': assignment.updated_at.isoformat() if assignment.updated_at else None,
        })
    return {**meta, 'results': results}


def list_panel_evaluations(user, params):
    """Pending panel-review evaluations and completed evaluation records."""
    params = params or {}
    faculty = get_faculty_profile(user)
    tab = (params.get('tab') or 'pending').strip().lower()
    if not faculty:
        result = _empty_page(params)
        result['tab'] = tab
        return result
    if tab == 'completed':
        qs = PanelApproval.objects.filter(
            panelist_id=faculty.facultyID, status__in=PANEL_DECIDED_STATUSES,
        ).select_related('application', 'application__user', 'application__adviser')
        qs = _apply_panel_filters(qs, params, prefix='application__')
        qs = qs.order_by(F('decided_at').desc(nulls_last=True), '-created_at', '-approvalID')
        if str(params.get('full') or '').lower() in ('1', 'true', 'yes'):
            items = list(qs)
            meta = {
                'count': len(items), 'page': 1, 'page_size': max(len(items), 1),
                'total_pages': 1, 'has_next': False, 'has_previous': False,
            }
        else:
            items, meta = paginate_queryset(qs, params.get('page'), params.get('page_size'), default_size=10, max_size=50)
        results = []
        for approval in items:
            app = approval.application
            stage = stage_of(app)
            meta_fields = application_queue_meta(app, user)
            results.append({
                'evaluation_id': approval.approvalID,
                'review_token': review_token(user, f'{stage}_defense', f'evaluation:{approval.pk}'),
                'application_id': app.applicationID if app else None,
                'research_title': (app.research_title or '') if app else '',
                'lead_researcher': (app.lead_researcher or '') if app else '',
                'student_email': app.user.email if app.user_id else '',
                'proponents': (app.proponents or []) if app else [],
                'department': (app.department or '') if app else '',
                'adviser_name': (app.adviser.name if app and app.adviser else ''),
                'stage': stage,
                'stage_label': STAGE_LABELS.get(stage, stage),
                'status': app.status if app else '',
                'decision': approval.status,
                'reason': approval.reason or '',
                'comments': approval.comments or '',
                'has_signature': bool(approval.signature),
                'attempt': approval.attempt,
                'submitted_at': app.submitted_at.isoformat() if app and app.submitted_at else None,
                'decided_at': approval.decided_at.isoformat() if approval.decided_at else None,
                'created_at': approval.created_at.isoformat() if approval.created_at else None,
                'review_key': application_review_key(app, user) if app else None,
                **meta_fields,
            })
        return {**meta, 'results': results, 'tab': 'completed'}
    # Pending: adviser-endorsed applications awaiting this panelist's decision.
    qs = pending_evaluations(faculty)
    qs = _apply_panel_filters(qs, params)
    qs = qs.annotate(
        _next_schedule_id=_next_schedule_subquery('pk', 'scheduleID'),
        _next_date=_next_schedule_subquery('pk', 'defense_date'),
    )
    qs = _apply_panel_sort(
        qs, params,
        (F('submitted_at').desc(nulls_last=True), '-created_at', '-applicationID'),
    )
    qs = qs.select_related('user', 'adviser').prefetch_related('panel_assignments', 'group_members')
    if str(params.get('full') or '').lower() in ('1', 'true', 'yes'):
        items = list(qs)
        meta = {
            'count': len(items), 'page': 1, 'page_size': max(len(items), 1),
            'total_pages': 1, 'has_next': False, 'has_previous': False,
        }
    else:
        items, meta = paginate_queryset(qs, params.get('page'), params.get('page_size'), default_size=10, max_size=50)
    schedule_map = _schedule_map_for([getattr(a, '_next_schedule_id', None) for a in items])
    results = []
    for app in items:
        _role_key, _role_label, mine = _panel_role(app, faculty)
        stage = stage_of(app)
        meta_fields = application_queue_meta(app, user)
        results.append({
            'application_id': app.applicationID,
            'research_title': app.research_title or '',
            'lead_researcher': app.lead_researcher or '',
            'student_email': app.user.email if app.user_id else '',
            'proponents': app.proponents or [],
            'department': app.department or '',
            'adviser_name': app.adviser.name if app.adviser else '',
            'stage': stage,
            'stage_label': STAGE_LABELS.get(stage, stage),
            'status': app.status,
            'attempt': app.current_attempt,
            'position_label': mine.get_position_display() if mine else '',
            'next_defense': _schedule_brief(schedule_map.get(getattr(app, '_next_schedule_id', None))),
            'submitted_at': app.submitted_at.isoformat() if app.submitted_at else None,
            'review_key': application_review_key(app, user),
            **meta_fields,
        })
    return {**meta, 'results': results, 'tab': 'pending'}


def _proponent_user_ids(obj):
    ids = set()
    for item in (getattr(obj, 'proponents', None) or []):
        if isinstance(item, dict) and item.get('user') not in (None, ''):
            try:
                ids.add(int(item.get('user')))
            except (TypeError, ValueError):
                pass
    return ids


def _is_own_submission(actor, obj):
    """True when actor is the submitting student or a member of the group."""
    if not actor or not getattr(actor, 'pk', None):
        return True
    if getattr(obj, 'user_id', None) == actor.pk:
        return True
    members = getattr(obj, 'group_members', None)
    if members is not None and members.filter(userID=actor.pk).exists():
        return True
    if actor.pk in _proponent_user_ids(obj):
        return True
    return False


def _prior_application_actions(actor, app):
    """Return prior approval roles the actor recorded on the current attempt."""
    from .models import DefenseApprovalRecord, PanelApproval
    actions = set()
    if not actor or not getattr(actor, 'pk', None) or not getattr(app, 'pk', None):
        return actions
    for action in DefenseApprovalRecord.objects.filter(
        application=app, attempt=app.current_attempt, actor_id=actor.pk,
        action__in=('adviser_endorsed', 'dh_recommended', 'dean_approved'),
    ).values_list('action', flat=True):
        actions.add(action)
    if PanelApproval.objects.filter(
        application=app, attempt=app.current_attempt, reviewer_id=actor.pk,
        status='approved',
    ).exists():
        actions.add('panel_approved')
    return actions


def _can_act_as_adviser_for_app(user, app):
    if not has_role(user, 'panel') or has_role(user, 'admin') or _is_own_submission(user, app):
        return False
    faculty = get_faculty_profile(user)
    if app.adviser_id:
        return bool(faculty and app.adviser_id == faculty.facultyID)
    nom = getattr(app, 'nomination', None) if app.nomination_id else None
    return bool(nom and is_nomination_adviser(user, nom))


def _lock_attempt(app, attempt=None):
    """Serialize decisions and reject stale requests after a revision."""
    expected = app.current_attempt if attempt is None else attempt
    ApplicationDefense.objects.select_for_update().only('pk').get(pk=app.pk)
    app.refresh_from_db()
    if str(expected) != str(app.current_attempt):
        raise WorkflowError('Review the latest submission before deciding.', 'locked')


@transaction.atomic
def remind_application_adviser(app, actor, attempt):
    _lock_attempt(app, attempt)
    if not can_manage_department(actor, app.department):
        raise WorkflowError('Only the managing Department Head can send a reminder.', 'forbidden')
    if (attempt is None or app.status not in ('submitted', 'pending') or not app.submitted_at
            or app.submitted_at > timezone.now() - timedelta(days=7)):
        raise WorkflowError('Reminders require a pending application submitted at least seven days ago.', 'locked')
    adviser = app.adviser or (app.nomination.adviser if app.nomination_id else None)
    if not adviser or not adviser.user_id or not _can_act_as_adviser_for_app(adviser.user, app):
        raise WorkflowError('No active adviser is assigned to this application.', 'locked')
    confirmations = panel_confirmations(app)
    if confirmations['pending'] or confirmations['declined']:
        raise WorkflowError('Resolve outstanding panel invitations before reminding the adviser.', 'locked')
    if Notification.objects.filter(
        category='adviser_reminder', recipient=adviser.user, metadata__application_id=app.pk,
        metadata__attempt=app.current_attempt, created_at__gte=timezone.now() - timedelta(days=1),
    ).exists():
        raise WorkflowError('A reminder was already sent within the last 24 hours.', 'locked')
    metadata = {'application_id': app.pk, 'attempt': app.current_attempt, 'acting_role': 'department_head'}
    notify(adviser.user, 'Adviser endorsement reminder',
           f'Please review the pending defense application: {app.research_title or "Untitled defense"}.',
           'adviser_reminder', f'/panel/reviews?queue={stage_of(app)}', metadata)
    log_audit(actor, 'application.adviser_reminder', target=app, summary='Sent adviser reminder.', metadata=metadata)


@transaction.atomic
def adviser_endorse_application(app, actor, endorsed=True, comments='', signature_file=None, attempt=None,
                                schedule=None, *, signature_consent=False):
    _lock_attempt(app, attempt)
    if not _can_act_as_adviser_for_app(actor, app):
        raise WorkflowError('Only the assigned Adviser can endorse this application.', 'forbidden')
    if _is_own_submission(actor, app):
        raise WorkflowError('You cannot endorse or approve your own submission.', 'forbidden')
    if app.current_attempt > 1 and attempt is None:
        raise WorkflowError('Review the latest submission before deciding.', 'locked')
    if app.defense_type not in ('concept', 'proposal', 'final') or (
            schedule and schedule.get('stage', stage_of(app)) != stage_of(app)):
        raise WorkflowError('Invalid defense stage.')
    if app.status not in ('submitted', 'pending'):
        raise WorkflowError('Application must be submitted before Adviser endorsement.', 'invalid')
    if not endorsed and not (comments or '').strip():
        raise WorkflowError('A reason is required when returning an application.', 'reason_required')
    confirmations = panel_confirmations(app)
    reg_reasons = _ensure_panel_registration_for_assignments(list(active_assignments(app, include_adviser=False)))
    if confirmations['pending'] or confirmations['declined']:
        raise WorkflowError('Resolve outstanding panel invitations before endorsement.', 'blocked')
    if reg_reasons:
        raise WorkflowError(' '.join(reg_reasons), 'panel_registration_required')

    schedule_values = None
    if endorsed:
        # Repeated endorsement for the same attempt must never duplicate
        # approval records or schedules.
        if DefenseApprovalRecord.objects.filter(
            application=app, attempt=app.current_attempt, action='adviser_endorsed',
        ).exists():
            raise WorkflowError('This application has already been endorsed for this attempt.', 'locked')
        schedule_values = validate_schedule_fields(schedule)
        if current_attempt_schedules(app, False).filter(status='confirmed').exists():
            raise WorkflowError('This defense is already scheduled.', 'locked')

    # Positive endorsement snapshots the adviser's signature at this moment.
    signature_snapshot = _consented_signature(actor, signature_consent, app.adviser) if endorsed else None

    confirmed_schedule = None
    if endorsed and schedule_values:
        sched_date, sched_start, sched_end, sched_venue = schedule_values
        _lock_schedule_resources(app, sched_date, sched_start, sched_end)
        conflicts = find_schedule_conflicts(
            app, sched_date, sched_start, sched_end, venue=sched_venue,
        )
        if conflicts:
            err = WorkflowError(
                'Cannot endorse: the proposed defense schedule conflicts with another reservation: '
                + describe_schedule_conflicts(conflicts),
                'conflict',
            )
            err.conflicts = conflicts
            raise err
    else:
        sched_date = sched_start = sched_end = sched_venue = None

    endorsement, _ = DefenseEndorsement.objects.get_or_create(application=app, defaults={'adviser': app.adviser})
    endorsement.adviser = app.adviser
    endorsement.reviewer = actor
    endorsement.endorsed = bool(endorsed)
    endorsement.comments = comments or ''
    endorsement.decided_at = timezone.now()
    endorsement.save()
    record = DefenseApprovalRecord.objects.create(
        application=app, actor=actor, role=get_account_type(actor) or 'panel', attempt=app.current_attempt,
        action='adviser_endorsed' if endorsed else 'adviser_returned',
        comments=comments or '',
    )
    if signature_snapshot:
        from django.core.files.base import ContentFile as _SnapshotContentFile
        snap_name, snap_content, _source = signature_snapshot
        record.signature.save(snap_name, _SnapshotContentFile(snap_content), save=True)
    if endorsed:
        app.status = 'panel_review'
        app.adviser_endorsed_at = timezone.now()
        app.adviser_endorsed_by = actor
        app.decision_reason = ''
    else:
        cancel_schedule(app)
        app.status = 'revision_required'
        app.decision_reason = comments or 'Returned by Adviser.'
        app.adviser_endorsed_at = None
        app.adviser_endorsed_by = None
    if endorsed and schedule_values:
        confirmed_schedule = _save_confirmed_schedule(
            app, actor, sched_date, sched_start, sched_end, sched_venue,
        )
        _apply_authoritative_schedule_to_app(app, confirmed_schedule)
        app.save(update_fields=[
            'status', 'adviser_endorsed_at', 'adviser_endorsed_by', 'decision_reason',
            'datetime_defense', 'place_defense', 'form_data',
        ])
    else:
        app.save(update_fields=['status', 'adviser_endorsed_at', 'adviser_endorsed_by', 'decision_reason'])
    log_audit(actor, 'application.adviser_endorsed' if endorsed else 'application.adviser_returned', target=app,
              summary=f'Adviser {"endorsed" if endorsed else "returned"} application.', metadata={'attempt': app.current_attempt})
    if confirmed_schedule is not None:
        log_audit(actor, 'schedule.adviser_confirmed', target=confirmed_schedule,
                  summary=f'Adviser confirmed {stage_of(app)} defense schedule for endorsement.',
                  metadata={
                      'schedule_id': confirmed_schedule.scheduleID,
                      'application_id': app.applicationID,
                      'stage': stage_of(app), 'attempt': app.current_attempt,
                      'date': confirmed_schedule.defense_date.isoformat(),
                      'start_time': confirmed_schedule.start_time.strftime('%H:%M'),
                      'end_time': _optional_end(confirmed_schedule.end_time),
                      'venue_or_link': confirmed_schedule.venue_or_link,
                  })
    notify(app.user, 'Adviser endorsement decision',
           f'Your {stage_of(app)} defense application was {"endorsed by the Adviser" if endorsed else "returned by the Adviser"}.' + (f' Reason: {comments}' if comments else ''),
           'workflow', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    if not endorsed:
        return app
    for a in active_assignments(app, include_adviser=False):
        if a.panelist and a.panelist.user_id:
            notify(a.panelist.user, 'Application ready for panel review',
                   f'{app.research_title or "A defense application"} is ready for your review/signature.',
                   'workflow', f'/panel/reviews?queue={stage_of(app)}', {'application_id': app.applicationID, 'attempt': app.current_attempt})
    return app


@transaction.atomic
def record_panel_decision(app, user, decision, comments='', reason='', file_obj=None, attempt=None, *, signature_consent=False):
    """Panel member review/approval with required signature for approval."""
    _lock_attempt(app, attempt)
    if decision not in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('Invalid decision.', 'invalid')
    if app.status != 'panel_review':
        raise WorkflowError('This application is not awaiting panel review. Adviser endorsement and workflow order are required.', 'locked')
    if not is_endorsed_for_attempt(app):
        raise WorkflowError('Adviser endorsement is required before panel review.', 'blocked')
    faculty, assignment = _assigned_panelist_assignment(app, user)
    if not assignment or assignment.response != 'accepted' or assignment.position == 'adviser':
        raise WorkflowError('Only an assigned non-adviser panelist who accepted may record this review.', 'forbidden')
    if _is_own_submission(user, app) or 'adviser_endorsed' in _prior_application_actions(user, app) or getattr(app, 'adviser_endorsed_by_id', None) == user.pk:
        raise WorkflowError('You cannot review or approve an application you submitted or endorsed.', 'forbidden')
    if faculty and faculty.user_id:
        ensure_panel_registration_approved(faculty.user)

    approval, _ = PanelApproval.objects.get_or_create(
        application=app, panelist=faculty, attempt=app.current_attempt,
        defaults={'assignment': assignment, 'reviewer': user, 'status': 'pending'},
    )
    if approval.status in ('approved', 'rejected', 'revision_required'):
        raise WorkflowError('You have already recorded a decision for this attempt.', 'locked')

    signature_source = None
    if decision == 'approved':
        from django.core.files.base import ContentFile
        snap_name, snap_content, signature_source = _consented_signature(user, signature_consent, faculty)
        approval.signature.save(snap_name, ContentFile(snap_content), save=False)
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
        cancel_schedule(app)
        app.status = 'revision_required'
        app.decision_reason = (reason or comments or 'A panel member requested revision/rejected.').strip()
        app.panel_review_completed_at = None
    elif panel_ids and all(decisions.get(pid) == 'approved' for pid in panel_ids):
        app.status = 'panel_review'
        app.panel_review_completed_at = timezone.now()
        app.decision_reason = 'All panel members approved. Awaiting Department Head recommendation.'
        notify_department_heads(app.department, 'Application ready for DH recommendation',
                                f'{app.research_title or "A defense application"} has all panel approvals and awaits Department Head recommendation.',
                                f'/faculty/applications?id={app.pk}', {'application_id': app.applicationID})
    else:
        app.status = 'panel_review'
        app.decision_reason = ''
    app.save(update_fields=['status','decision_reason','panel_review_completed_at'])
    log_audit(user, 'application.panel_decision', target=app,
              summary=f'{faculty.name} {decision} the submitted application.',
              metadata={'approval_id': approval.approvalID, 'decision': decision, 'signature_attached': bool(approval.signature), 'signature_source': signature_source, 'attempt': app.current_attempt, 'application_status': app.status})
    notify(app.user, 'Defense panel review update',
           f'{faculty.name} {decision} {app.research_title or "your defense application"}.' + (f' Reason: {reason or comments}' if (reason or comments) else ''),
           'application_decision', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    return approval, app


@transaction.atomic
def department_head_recommend_application(app, actor, approved=True, comments='', signature_file=None, attempt=None, *, signature_consent=False):
    _lock_attempt(app, attempt)
    if not can_manage_department(actor, app.department):
        raise WorkflowError('You cannot recommend applications outside your department scope.', 'forbidden')
    if _is_own_submission(actor, app) or 'adviser_endorsed' in _prior_application_actions(actor, app) or 'panel_approved' in _prior_application_actions(actor, app) or getattr(app, 'adviser_endorsed_by_id', None) == actor.pk:
        raise WorkflowError('You cannot recommend an application you submitted, endorsed or reviewed.', 'forbidden')
    if app.status != 'panel_review' or not app.panel_review_completed_at:
        raise WorkflowError('Department Head recommendation requires completed panel approvals.', 'invalid')
    if not approved and not (comments or '').strip():
        raise WorkflowError('A reason is required when returning an application.', 'reason_required')
    dh_snapshot = _consented_signature(actor, signature_consent) if approved else None
    record = DefenseApprovalRecord.objects.create(
        application=app, actor=actor, role='department_head', attempt=app.current_attempt,
        action='dh_recommended' if approved else 'dh_returned', comments=comments or '',
    )
    if dh_snapshot:
        from django.core.files.base import ContentFile as _DhContentFile
        snap_name, snap_content, _source = dh_snapshot
        record.signature.save(snap_name, _DhContentFile(snap_content), save=True)
    if approved:
        app.status = 'recommended'
        app.dh_recommended_at = timezone.now()
        app.dh_recommended_by = actor
        app.decision_reason = ''
    else:
        cancel_schedule(app)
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
    # Only an actual recommendation awaits Dean final approval; a return
    # must not notify the Dean as if final approval were pending.
    if approved:
        for dean in UserAccount.objects.filter(is_active=True).filter(
            Q(is_dean=True) | Q(account_type='dean') | Q(role_assignments__role='dean')
        ).distinct():
            if dean_covers(dean, app.department):
                notify(dean, 'Application awaiting final approval',
                       f'{app.research_title or "A defense application"} is awaiting Dean final approval.',
                       'workflow', f'/faculty/awaiting-dean?id={app.pk}', {'application_id': app.applicationID})
    return app


@transaction.atomic
def dean_final_approve_application(app, actor, approved=True, comments='', signature_file=None, attempt=None, *, signature_consent=False):
    _lock_attempt(app, attempt)
    # Dean only. Admin (including legacy superuser accounts) can never
    # record final approval or substitute for the Dean.
    if not dean_covers(actor, app.department):
        raise WorkflowError('Only the Dean can record final approval.', 'forbidden')
    if _is_own_submission(actor, app) or 'dh_recommended' in _prior_application_actions(actor, app) or getattr(app, 'dh_recommended_by_id', None) == actor.pk:
        raise WorkflowError('You cannot finally approve an application you submitted or recommended.', 'forbidden')
    if _prior_application_actions(actor, app):
        raise WorkflowError('You cannot finally approve an application you already acted on in another role for this attempt.', 'forbidden')
    if app.status != 'recommended' or not app.dh_recommended_at:
        raise WorkflowError('Dean final approval requires Department Head recommendation.', 'invalid')
    if not approved and not (comments or '').strip():
        raise WorkflowError('A reason is required when returning an application.', 'reason_required')
    dean_snapshot = _consented_signature(actor, signature_consent) if approved else None
    rec = DefenseApprovalRecord.objects.create(
        application=app, actor=actor, role='dean', attempt=app.current_attempt,
        action='dean_approved' if approved else 'dean_returned', comments=comments or '',
    )
    dean_signature_name = None
    dean_signature_bytes = None
    if dean_snapshot:
        dean_signature_name, dean_signature_bytes, _source = dean_snapshot
    if dean_signature_bytes is not None:
        from django.core.files.base import ContentFile
        rec.signature.save(dean_signature_name, ContentFile(dean_signature_bytes), save=True)
    if approved:
        app.status = 'approved'
        app.approved_at = timezone.now()
        app.dean_approved_at = timezone.now()
        app.dean_approved_by = actor
        app.decision_reason = ''
        if dean_signature_bytes is not None:
            from django.core.files.base import ContentFile
            app.final_approval_signature.save(
                dean_signature_name, ContentFile(dean_signature_bytes), save=False
            )
    else:
        cancel_schedule(app)
        app.status = 'revision_required'
        app.decision_reason = comments or 'Returned by Dean.'
        app.dean_approved_at = None
        app.dean_approved_by = None
    app.save(update_fields=['status','approved_at','dean_approved_at','dean_approved_by','decision_reason','final_approval_signature'])
    if approved:
        publish_schedule(app)
    log_audit(actor, 'application.dean_approved' if approved else 'application.dean_returned', target=app,
              summary=f'Dean {"gave final approval" if approved else "returned"} application.', metadata={'attempt': app.current_attempt})
    notify(app.user, 'Dean final decision',
           f'Your {stage_of(app)} defense application received Dean final {"approval" if approved else "return"}.' + (f' Reason: {comments}' if comments else ''),
           'workflow', f'/user/defense-application/{stage_of(app)}', {'application_id': app.applicationID})
    notify_department_heads(app.department, 'Dean final decision',
                           f'{app.research_title or "A defense application"} received Dean final {"approval" if approved else "return"}.',
                           f'/faculty/applications?id={app.pk}', {'application_id': app.applicationID})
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
    _lock_attempt(app)
    if app.status not in ('rejected', 'revision_required'):
        raise WorkflowError('Only a rejected application can be revised.', 'invalid')
    cancel_schedule(app)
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
    _clone_active_assignments_to_attempt_keeping_source_attempt(app, app.current_attempt - 1, app.current_attempt)
    log_audit(actor, 'application.revised', target=app,
              summary=f'Started review attempt {app.current_attempt}.',
              metadata={'attempt': app.current_attempt},
              )
    return app


# ---------------------------------------------------------------------------
# Scheduling and conflicts
# ---------------------------------------------------------------------------
SCHEDULING_STATUS_LABELS = {
    'awaiting_adviser_schedule': 'Awaiting Adviser Schedule',
    'schedule_confirmed': 'Schedule Confirmed by Adviser',
    'rescheduled': 'Rescheduled',
    'cancelled': 'Cancelled',
}

APPROVAL_STATUS_LABELS = {
    'draft': 'Draft',
    'submitted': 'Pending Adviser Endorsement',
    'pending': 'Pending Adviser Endorsement',
    'adviser_endorsed': 'Pending Panel Approval',
    'panel_review': 'Pending Panel Approval',
    'recommended': 'Pending Dean Final Approval',
    'approved': 'Fully Approved',
    'rejected': 'Rejected',
    'revision_required': 'Revision Required',
}


def approval_status_label(app):
    status = (getattr(app, 'status', '') or 'draft').lower()
    if status == 'panel_review' and getattr(app, 'panel_review_completed_at', None):
        return 'Pending Department Head Approval'
    if status == 'adviser_endorsed':
        return 'Pending Panel Approval'
    return APPROVAL_STATUS_LABELS.get(status, (status or 'draft').replace('_', ' ').title())


def current_attempt_schedules(app, include_inactive=True):
    """Schedules belonging only to this defense stage and current attempt."""
    qs = DefenseSchedule.objects.filter(
        application=app, attempt=app.current_attempt,
    ).filter(Q(stage=stage_of(app)) | Q(stage=''))
    if not include_inactive:
        qs = qs.filter(is_active=True)
    return qs.order_by('scheduleID')


def cancel_schedule(app):
    current_attempt_schedules(app, False).update(status='cancelled', is_active=False)
    app.datetime_defense = app.place_defense = ''
    app.form_data = {k: v for k, v in (app.form_data or {}).items()
                     if k not in ('datetime_defense', 'place_defense')}
    # Retain immutable attempt records and their files, clear only live state.
    app.adviser_endorsed_at = app.adviser_endorsed_by = None
    app.panel_review_completed_at = None
    app.dh_recommended_at = app.dh_recommended_by = None
    app.dean_approved_at = app.dean_approved_by = app.approved_at = None
    app.final_approval_signature = app.pdf_file = ''
    app.save(update_fields=['datetime_defense', 'place_defense', 'form_data',
        'adviser_endorsed_at', 'adviser_endorsed_by', 'panel_review_completed_at',
        'dh_recommended_at', 'dh_recommended_by', 'dean_approved_at', 'dean_approved_by',
        'approved_at', 'final_approval_signature', 'pdf_file'])


def current_attempt_active_schedule(app):
    """The single authoritative schedule for the current stage/attempt."""
    schedules = list(current_attempt_schedules(app, include_inactive=False))
    if not schedules:
        return None
    # Prefer a confirmed schedule; otherwise the newest active row.
    confirmed = [s for s in schedules if s.status == 'confirmed']
    return (confirmed or schedules)[-1]


def _schedule_reschedule_reason(schedule):
    logs = AuditLog.objects.filter(
        action='schedule.rescheduled', target_type__endswith='defenseschedule',
        target_id=str(schedule.scheduleID),
    ).order_by('-logID')
    for log in logs:
        meta = log.metadata if isinstance(log.metadata, dict) else {}
        reason = (meta.get('reason') or '').strip()
        if reason:
            return reason
    return ''


def _schedule_superseded(schedule):
    if schedule.is_active:
        return False
    return not schedule.status == 'cancelled'


def scheduling_status_for(schedule):
    if not schedule:
        return 'awaiting_adviser_schedule'
    if schedule.status == 'cancelled':
        return 'cancelled'
    if schedule.status == 'confirmed':
        if _schedule_reschedule_reason(schedule) or DefenseSchedule.objects.filter(
            application=schedule.application, stage=schedule.stage,
            attempt=schedule.attempt, scheduleID__lt=schedule.scheduleID,
            status='confirmed',
        ).exists():
            return 'rescheduled'
        return 'schedule_confirmed'
    return 'awaiting_adviser_schedule'


def _optional_end(end):
    return end.strftime('%H:%M') if end else None


def _format_schedule_datetime(schedule):
    return f'{schedule.defense_date.isoformat()} {schedule.start_time:%H:%M}'


def _schedule_people(app, attempt):
    chair = ''
    members = []
    rows = list(
        app.panel_assignments.filter(attempt=attempt, is_active=True).exclude(response='declined')
        .select_related('panelist').order_by('slot', 'assignmentID')
    )
    for row in rows:
        if not row.panelist:
            continue
        if row.position == 'adviser':
            continue
        if row.position == 'panel_chair':
            chair = chair or row.panelist.name
        else:
            members.append(row.panelist.name)
    if not rows:
        chair_faculty = getattr(app, 'panel_chair', None)
        chair = chair_faculty.name if chair_faculty else ''
        for field in ('panel1', 'panel2', 'panel3'):
            faculty = getattr(app, field, None)
            if faculty:
                members.append(faculty.name)
    if not chair and getattr(app, 'panel_chair', None):
        chair = app.panel_chair.name
    return chair, members, ([chair] if chair else []) + members


def _schedule_faculty_ids(app, attempt):
    # All non-declined active assignees (adviser included via assignment or
    # legacy FK) count for conflicts; declined panelists never do.
    ids = set(app.panel_assignments.filter(
        attempt=attempt, is_active=True,
    ).exclude(response='declined').values_list('panelist_id', flat=True))
    ids.add(app.adviser_id)
    if not app.panel_assignments.filter(attempt=attempt, is_active=True).exclude(position='adviser').exists():
        ids.update([app.panel_chair_id, app.panel1_id, app.panel2_id, app.panel3_id])
    return {pk for pk in ids if pk}


def schedule_faculty_ids(schedule):
    return _schedule_faculty_ids(schedule.application, schedule.attempt)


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


def _normalize_venue(value):
    return ' '.join(str(value or '').strip().casefold().split())


def _schedule_overlap(start, end):
    """Start-only bookings are points; existing intervals exclude their end."""
    overlap = Q(start_time__lte=start, end_time__gt=start) | Q(start_time=start)
    if end is not None:
        overlap |= Q(start_time__gt=start, start_time__lt=end)
    return overlap


def find_schedule_conflicts(app, defense_date, start_time, end_time=None, exclude_schedule_id=None, venue=None):
    """Overlapping reservations for assigned faculty or the same venue.

    Back-to-back times (end == start) are deliberately not conflicts. Venue
    matching is normalized (trimmed, case-insensitive) across every defense
    stage and application. Report only the requested interval and the
    conflicting resources, never the other group's reservation.
    """
    d = parse_schedule_date(defense_date)
    start = parse_schedule_time(start_time)
    end = parse_schedule_time(end_time) if end_time else None
    if end is not None and end <= start:
        raise WorkflowError('End time must be after start time.', 'invalid')

    if venue is None:
        active = current_attempt_active_schedule(app)
        venue = active.venue_or_link if active else ''
    venue_norm = _normalize_venue(venue)

    faculty_ids = schedule_faculty_ids_for_application(app)

    queryset = DefenseSchedule.objects.filter(
        _schedule_overlap(start, end),
        status__in=('proposed', 'confirmed'), is_active=True, defense_date=d,
        attempt=F('application__current_attempt'),
    ).filter(Q(stage='') | Q(stage=F('application__defense_type'))).exclude(application=app).select_related('application', 'created_by')
    if exclude_schedule_id:
        queryset = queryset.exclude(scheduleID=exclude_schedule_id)

    names = dict(Faculty.objects.filter(facultyID__in=faculty_ids).values_list('facultyID', 'name'))
    conflicts = []
    blocked = UnavailableSlot.objects.filter(_schedule_overlap(start, end), date=d).filter(
        Q(faculty_id__in=faculty_ids) | Q(venue__key=venue_norm))
    unavailable = set(blocked.values_list('faculty_id', flat=True))
    closed = None in unavailable or (
        d >= timezone.localdate() and DefenseVenue.objects.filter(key=venue_norm, active=False).exists()
    )
    unavailable.discard(None)
    if unavailable or closed:
        people = [names[pk] for pk in sorted(unavailable)]
        reason = 'Unavailable: ' + ', '.join(people + ([venue] if closed else []))
        conflicts.append({
            'stage_label': 'Unavailable', 'group': '', 'date': d.isoformat(),
            'start_time': start.strftime('%H:%M'), 'end_time': _optional_end(end),
            'conflicting_panelists': people, 'conflicting_faculty_ids': sorted(unavailable),
            'conflict_type': 'unavailable', 'venue_conflict': closed,
            'conflicting_venue': venue if closed else '', 'conflicting_people': people,
            'conflict_identifier': reason, 'reason': reason,
        })
    for other in queryset:
        overlap_ids = faculty_ids & schedule_faculty_ids(other)
        other_venue_norm = _normalize_venue(other.venue_or_link)
        venue_match = bool(venue_norm and other_venue_norm and venue_norm == other_venue_norm)
        if not overlap_ids and not venue_match:
            continue
        people = [names.get(pk, str(pk)) for pk in sorted(overlap_ids)]
        if overlap_ids and venue_match:
            conflict_type = 'faculty_and_venue'
        elif venue_match:
            conflict_type = 'venue'
        else:
            conflict_type = 'faculty'
        conflicting_venue = other.venue_or_link if venue_match else ''
        identifier_parts = []
        if people:
            identifier_parts.append('Person(s): ' + ', '.join(people))
        if venue_match:
            identifier_parts.append(f'Venue: {other.venue_or_link}')
        # Reservations must block overlaps without exposing another group's
        # application, venue link or provisional times to the caller.
        conflicts.append({
            'stage_label': 'Reserved',
            'group': '',
            'date': d.isoformat(),
            'start_time': start.strftime('%H:%M'),
            'end_time': _optional_end(end),
            'conflicting_panelists': people,
            'conflicting_faculty_ids': sorted(overlap_ids),
            'conflict_type': conflict_type,
            'venue_conflict': venue_match,
            'conflicting_venue': conflicting_venue,
            'conflicting_people': people,
            'conflict_identifier': '; '.join(identifier_parts),
            'reason': '; '.join(identifier_parts),
        })
    return conflicts


def describe_schedule_conflicts(conflicts):
    parts = []
    for c in conflicts or []:
        who = []
        if c.get('conflicting_panelists'):
            who.append('panelist/adviser ' + ', '.join(c['conflicting_panelists']))
        if c.get('venue_conflict'):
            who.append(f'venue {c.get("conflicting_venue") or c.get("venue_or_link")}')
        parts.append(
            f'{c.get("stage_label", "Defense")} {c.get("group", "")} on {c.get("date")} '
            f'{c.get("start_time")} ({"; ".join(who) or "conflict"})'
        )
    return '; '.join(parts)


def schedule_faculty_ids_for_application(app):
    return _schedule_faculty_ids(app, app.current_attempt)


def schedule_is_published(schedule):
    app = schedule.application
    return (schedule.is_active and app.status == 'approved'
            and schedule == current_attempt_active_schedule(app) and signed_form_gate(app)[0])


def serialize_schedule(schedule, conflicts=None, *, published=None):
    app = schedule.application
    if published is None:
        published = schedule_is_published(schedule)
    chair, panel_members, panelist_names = _schedule_people(app, schedule.attempt)
    reason = _schedule_reschedule_reason(schedule)
    scheduling_status = scheduling_status_for(schedule)
    label = SCHEDULING_STATUS_LABELS.get(scheduling_status, scheduling_status)
    if schedule.is_active and not published:
        label = 'Provisional schedule' if not reason else 'Provisional reschedule'
    prior_count = DefenseSchedule.objects.filter(
        application=app, stage=schedule.stage, attempt=schedule.attempt,
        scheduleID__lt=schedule.scheduleID,
    ).count()
    # Keep the existing keys intact and add authoritative display fields.
    return {
        'schedule_id': schedule.scheduleID,
        'published': published,
        'application_id': schedule.application_id,
        'stage': schedule.stage or stage_of(app),
        'stage_label': STAGE_LABELS.get(schedule.stage or stage_of(app), schedule.stage),
        'research_title': app.research_title or '',
        'lead_researcher': app.lead_researcher or '',
        'group': app.lead_researcher or app.research_title or f'Group {app.pk}',
        'department': app.department or '',
        'panelists': panelist_names,
        'panel_chair': chair,
        'panel_members': panel_members,
        'adviser': app.adviser.name if app.adviser else '',
        'date': schedule.defense_date.isoformat(),
        'start_time': schedule.start_time.strftime('%H:%M'),
        'end_time': _optional_end(schedule.end_time),
        'venue_or_link': schedule.venue_or_link,
        'status': schedule.status,
        'is_active': schedule.is_active,
        'superseded': _schedule_superseded(schedule),
        'attempt': schedule.attempt,
        'scheduling_status': scheduling_status,
        'scheduling_status_label': label,
        'schedule_state': scheduling_status,
        'schedule_state_label': label,
        'approval_status': (app.status or 'draft'),
        'approval_status_label': approval_status_label(app),
        'revised': scheduling_status == 'rescheduled',
        'reschedule_reason': reason,
        'revision_number': prior_count + 1,
        'confirmed_at': schedule.confirmed_at.isoformat() if schedule.confirmed_at else None,
        'conflicts': conflicts or [],
    }


def staff_calendar(user, scope, start=None, end=None, period=None):
    """Include endorsed reservations without changing publication or PDF access."""
    admin = is_admin(user)
    allowed = {'institution'} if admin else {
        key for key, enabled in (
            ('college', is_dean(user)), ('department', is_department_head(user)),
            ('personal', has_role(user, 'panel')),
        ) if enabled
    }
    if not allowed or (scope != 'all' and scope not in allowed):
        return None
    scopes = allowed if scope == 'all' else {scope}
    faculty = get_faculty_profile(user) if 'personal' in scopes else None
    home = user_department(user) if 'department' in scopes else ''
    rows = DefenseSchedule.objects.filter(
        is_active=True, status='confirmed',
        application__status__in=('panel_review', 'recommended', 'approved', 'adviser_endorsed'),
    ).select_related('application', 'application__adviser').order_by('defense_date', 'start_time', 'pk')
    if start:
        rows = rows.filter(defense_date__gte=start)
    if end:
        rows = rows.filter(defense_date__lte=end)
    rows = in_period(rows, period_ranges(period), 'defense_date')
    if scopes == {'personal'}:
        if not faculty:
            return []
        rows = rows.filter(
            Q(application__adviser=faculty) | Q(application__panel_chair=faculty)
            | Q(application__panel1=faculty) | Q(application__panel2=faculty)
            | Q(application__panel3=faculty) | Q(application__panel_assignments__panelist=faculty)
        ).distinct()
    result = []
    for row in rows:
        app = row.application
        if row.attempt != app.current_attempt:
            continue
        college = 'college' in scopes and dean_covers(user, app.department)
        department = home and departments_match(home, app.department)
        personal = faculty and faculty.pk in schedule_faculty_ids(row) and can_view_application(user, app)
        if not (admin or college or department or personal) or row != current_attempt_active_schedule(app):
            continue
        conflicts = find_schedule_conflicts(
            app, row.defense_date, row.start_time, row.end_time,
            exclude_schedule_id=row.pk, venue=row.venue_or_link,
        )
        data = serialize_schedule(row, conflicts)
        data['can_reschedule'] = bool(personal and _can_act_as_adviser_for_app(user, app)
                                      and is_endorsed_for_attempt(app))
        data['can_authorize'] = bool(college and user.pk == app.dean_approved_by_id
                                     and revision_needs_authorization(app, row))
        result.append(data)
    return result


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
        application_id__in=app_ids, is_active=True, status='confirmed', application__status='approved',
    ).select_related('application').order_by('defense_date', 'start_time')
    result = []
    for schedule in schedules:
        app = schedule.application
        # Only surface the active schedule for the current stage/attempt.
        if not can_view_application(user, app) or schedule.attempt != app.current_attempt:
            continue
        if faculty.pk not in schedule_faculty_ids(schedule) or not schedule_is_published(schedule):
            continue
        conflicts = find_schedule_conflicts(
            app, schedule.defense_date, schedule.start_time,
            schedule.end_time, exclude_schedule_id=schedule.scheduleID,
            venue=schedule.venue_or_link,
        ) if schedule.status == 'confirmed' else []
        result.append({**serialize_schedule(schedule, conflicts, published=True),
                       'group_key': _research_group_key(app),
                       'can_reschedule': _can_act_as_adviser_for_app(user, app)
                       and schedule.status == 'confirmed' and is_endorsed_for_attempt(app)})
    return result


def _schedule_payload(data):
    """Accept flattened fields or a nested ``schedule`` object."""
    data = data or {}
    nested = None
    getter = getattr(data, 'get', None)
    if callable(getter):
        nested = getter('schedule')
    if isinstance(nested, str):
        try:
            import json as _json
            nested = _json.loads(nested)
        except Exception:
            nested = None
    merged = {}
    if isinstance(nested, dict):
        merged.update(nested)
    for key in ('date', 'defense_date', 'start_time', 'end_time', 'venue_or_link', 'venue'):
        if callable(getter):
            value = getter(key)
        else:
            value = data.get(key) if isinstance(data, dict) else None
        if value not in (None, ''):
            merged[key] = value
    return merged


def validate_schedule_fields(data):
    """Return ``(date, start_time, end_time, venue)`` or raise WorkflowError."""
    payload = _schedule_payload(data)
    raw_date = payload.get('date') or payload.get('defense_date')
    raw_start = payload.get('start_time')
    raw_end = payload.get('end_time')
    raw_venue = payload.get('venue_or_link') if payload.get('venue_or_link') not in (None, '') else payload.get('venue')
    if not str(raw_date or '').strip():
        raise WorkflowError('Defense date is required.', 'invalid')
    if not str(raw_start or '').strip():
        raise WorkflowError('Defense start time is required.', 'invalid')
    venue = str(raw_venue or '').strip()
    if not venue:
        raise WorkflowError('Venue or meeting link is required.', 'invalid')
    if not isinstance(raw_venue, str) or len(venue) > 255:
        raise WorkflowError('Venue or meeting link must be 255 characters or fewer.', 'invalid')
    try:
        parsed_date = parse_schedule_date(str(raw_date).strip())
    except (ValueError, TypeError):
        raise WorkflowError('Enter a valid defense date (YYYY-MM-DD).', 'invalid')
    try:
        start = parse_schedule_time(str(raw_start).strip())
    except (ValueError, TypeError):
        raise WorkflowError('Enter a valid defense start time (HH:MM).', 'invalid')
    try:
        end = parse_schedule_time(str(raw_end).strip()) if str(raw_end or '').strip() else None
    except (ValueError, TypeError):
        raise WorkflowError('Enter a valid defense end time (HH:MM).', 'invalid')
    if any(t.tzinfo or t.second or t.microsecond for t in (start, end) if t is not None):
        raise WorkflowError('Use local hours and minutes.')
    if end is not None and end <= start:
        raise WorkflowError('End time must be after start time.', 'invalid')
    return parsed_date, start, end, venue


def lock_booking_changes():
    # Serialize venue reservations even when there are no bookings yet.
    # Updating a shared row also obtains the SQLite write lock.
    guard, _ = SystemSetting.objects.get_or_create(key='defense_booking_lock')
    SystemSetting.objects.filter(pk=guard.pk).update(value=F('value'))


def _lock_schedule_resources(app, d, start, end, faculty_ids=None):
    lock_booking_changes()
    ids = sorted(faculty_ids if faculty_ids is not None else schedule_faculty_ids_for_application(app))
    if ids:
        list(Faculty.objects.select_for_update().filter(facultyID__in=ids).order_by('facultyID'))
    list(DefenseSchedule.objects.select_for_update().filter(
        _schedule_overlap(start, end),
        status__in=('proposed', 'confirmed'), is_active=True, defense_date=d,
    ).order_by('scheduleID'))


def publish_schedule(app):
    """Calendars derive publication from the same live gate as the official PDF."""
    ready, reason = signed_form_gate(app)
    if not ready:
        raise WorkflowError(reason, 'locked')
    schedule = current_attempt_active_schedule(app)
    _notify_schedule_recorded(app, schedule, 'Defense schedule confirmed',
        f'{app.research_title}: {_format_schedule_datetime(schedule)} at {schedule.venue_or_link}.')


def _notify_schedule_recorded(app, schedule, title, message, metadata=None, exclude_user_id=None):
    """Notify student, panelists, Department Head and Dean of the schedule."""
    meta = dict(metadata or {})
    meta.update({
        'schedule_id': schedule.scheduleID, 'application_id': app.applicationID,
        'stage': schedule.stage, 'attempt': schedule.attempt,
    })
    notified = set()
    for student in [app.user, *app.group_members.filter(is_active=True)]:
        if student and student.pk not in notified and student.pk != exclude_user_id:
            notify(student, title, message, 'workflow',
                   f'/user/defense-application/{stage_of(app)}', meta)
            notified.add(student.pk)
    for faculty in Faculty.objects.filter(facultyID__in=schedule_faculty_ids(schedule)).select_related('user'):
        if faculty.user and getattr(faculty.user, 'is_active', False) and faculty.user_id not in notified \
                and faculty.user_id != exclude_user_id:
            notify(faculty.user, title, message, 'workflow', '/panel/schedules', meta)
            notified.add(faculty.user_id)
    for reviewer in UserAccount.objects.filter(is_active=True).filter(
        Q(is_dean=True) | Q(is_department_head=True) | Q(is_headdept=True)
        | Q(account_type__in=['department_head', 'dean'])
        | Q(role_assignments__role__in=['department_head', 'dean'])
    ).exclude(pk__in=notified).distinct():
        if dean_covers(reviewer, app.department) or can_manage_department(reviewer, app.department):
            route = 'dean-schedules' if dean_covers(reviewer, app.department) else 'schedules'
            notify(reviewer, title, message, 'workflow', f'/faculty/{route}?id={app.pk}', meta)


def _apply_authoritative_schedule_to_app(app, schedule):
    app.datetime_defense = _format_schedule_datetime(schedule)
    app.place_defense = schedule.venue_or_link
    form_data = dict(app.form_data or {})
    form_data['datetime_defense'] = app.datetime_defense
    form_data['place_defense'] = app.place_defense
    app.form_data = form_data


def _save_confirmed_schedule(app, actor, d, start, end, venue, existing=None):
    """Create/update the single active confirmed schedule for this attempt."""
    active_rows = list(current_attempt_schedules(app, include_inactive=False))
    schedule = existing
    if schedule is None and active_rows:
        schedule = active_rows[-1]
    if schedule is None:
        schedule = DefenseSchedule(
            application=app, stage=stage_of(app), attempt=app.current_attempt,
            created_by=actor,
        )
    schedule.application = app
    schedule.stage = stage_of(app)
    schedule.attempt = app.current_attempt
    schedule.defense_date = d
    schedule.start_time = start
    schedule.end_time = end
    schedule.venue_or_link = venue
    schedule.status = 'confirmed'
    schedule.confirmed_by = actor
    schedule.confirmed_at = timezone.now()
    schedule.is_active = True
    schedule.save()
    # Defensive: never leave more than one active schedule for this attempt.
    DefenseSchedule.objects.filter(
        application=app, attempt=app.current_attempt, is_active=True,
    ).filter(Q(stage=stage_of(app)) | Q(stage='')).exclude(scheduleID=schedule.scheduleID).update(
        is_active=False,
    )
    return schedule


@transaction.atomic
def reschedule_schedule(app, actor, data):
    """Assigned Adviser-only reschedule after endorsement.

    Preserves the previous schedule row as an inactive revision, records the
    mandatory reason in the audit trail, conflict-checks both faculty and venue,
    and updates the authoritative document data.
    """
    data = data or {}
    _lock_attempt(app, data.get('attempt'))
    if not _can_act_as_adviser_for_app(actor, app):
        raise WorkflowError('Only the assigned Adviser may reschedule this defense.', 'forbidden')
    if _is_own_submission(actor, app):
        raise WorkflowError('You cannot reschedule your own submission.', 'forbidden')
    if not is_endorsed_for_attempt(app):
        raise WorkflowError('A defense schedule can only be rescheduled after Adviser endorsement.', 'endorsement_required')
    current = current_attempt_active_schedule(app)
    if not current or current.status != 'confirmed':
        raise WorkflowError('No confirmed defense schedule exists to reschedule.', 'invalid')
    if str(data.get('schedule_id')) != str(current.pk) or app.status not in ('panel_review', 'recommended', 'approved', 'adviser_endorsed'):
        raise WorkflowError('Refresh the schedule before rescheduling.', 'locked')
    reason = data.get('reason')
    if not isinstance(reason, str) or not reason.strip():
        raise WorkflowError('A reason is required to reschedule the defense.', 'reason_required')
    reason = reason.strip()
    d, start, end, venue = validate_schedule_fields(data)
    if (d, start, end, venue) == (current.defense_date, current.start_time, current.end_time, current.venue_or_link):
        raise WorkflowError('Change the defense time, date or venue.')
    _lock_schedule_resources(app, d, start, end)
    conflicts = find_schedule_conflicts(
        app, d, start, end, exclude_schedule_id=current.scheduleID, venue=venue,
    )
    if conflicts:
        err = WorkflowError(
            'Cannot reschedule while another reservation conflicts: '
            + describe_schedule_conflicts(conflicts),
            'conflict',
        )
        err.conflicts = conflicts
        raise err
    previous_snapshot = {
        'schedule_id': current.scheduleID,
        'date': current.defense_date.isoformat(),
        'start_time': current.start_time.strftime('%H:%M'),
        'end_time': _optional_end(current.end_time),
        'venue_or_link': current.venue_or_link,
    }
    # Preserve the previous revision; never delete or rewrite its row.
    current.is_active = False
    current.save(update_fields=['is_active'])
    new_schedule = DefenseSchedule(
        application=app, stage=stage_of(app), attempt=app.current_attempt,
        defense_date=d, start_time=start, end_time=end, venue_or_link=venue,
        status='confirmed', created_by=actor, confirmed_by=actor,
        confirmed_at=timezone.now(), is_active=True,
    )
    new_schedule.save()
    _apply_authoritative_schedule_to_app(app, new_schedule)
    app.save(update_fields=['datetime_defense', 'place_defense', 'form_data'])
    audit = log_audit(actor, 'schedule.rescheduled', target=new_schedule,
              summary=f'Rescheduled {stage_of(app)} defense to {d.isoformat()} '
                      f'{start:%H:%M} at {venue}. Reason: {reason}',
              metadata={
                  'reason': reason, 'previous_schedule_id': current.scheduleID,
                  'previous': previous_snapshot,
                  'new': {'schedule_id': new_schedule.scheduleID, 'date': d.isoformat(),
                          'start_time': start.strftime('%H:%M'), 'end_time': _optional_end(end),
                          'venue_or_link': venue},
                  'application_id': app.applicationID, 'stage': stage_of(app),
                  'attempt': app.current_attempt,
                  'previous_pdf_file': app.pdf_file.name if app.pdf_file else '',
              })
    if not audit:
        raise WorkflowError('Unable to record the schedule revision.', 'locked')
    if app.status == 'approved' and app.dean_approved_by_id and revision_needs_authorization(app, new_schedule):
        notify(app.dean_approved_by, 'Revised defense schedule awaiting authorization',
               f'{app.research_title}: review the revised schedule before reissuing the signed PDF.',
               'workflow', f'/faculty/all-applications?id={app.pk}', {'schedule_id': new_schedule.pk, 'application_id': app.pk})
    return new_schedule, conflicts


def notify_schedule_conflicts(schedule, conflicts, actor):
    if not conflicts:
        return
    lines = '; '.join(
        f'{c["stage_label"]} {c["group"]} {c["date"]} {c["start_time"]}'
        for c in conflicts
    )
    message = f'Schedule conflict detected: {lines}'
    faculty_ids = schedule_faculty_ids(schedule)
    for faculty in Faculty.objects.filter(facultyID__in=faculty_ids):
        if faculty.user and getattr(faculty.user, 'is_active', False):
            notify(faculty.user, 'Defense schedule conflict', message, 'schedule_conflict',
                   '/panel/schedules', {'schedule_id': schedule.scheduleID, 'conflicts': conflicts})
    if actor and getattr(actor, 'is_authenticated', False):
        notify(actor, 'Defense schedule conflict', message, 'schedule_conflict',
               '/panel/schedules', {'schedule_id': schedule.scheduleID, 'conflicts': conflicts})
    log_audit(actor, 'schedule.conflict', target=schedule, summary=message,
              metadata={'conflicts': conflicts})


@transaction.atomic
def admin_intervention(app, actor, reason=''):
    """Explicit, audited Admin intervention — never an academic approval.

    Records a DefenseApprovalRecord(action='admin_intervention') with the
    mandatory reason, preserves all academic approval history, and does
    not change workflow status. Only Admin accounts may invoke it.
    """
    if not is_admin(actor):
        raise WorkflowError('Only Admin may record an administrative intervention.', 'forbidden')
    reason = (reason or '').strip()
    if not reason:
        raise WorkflowError('A reason is required for an administrative intervention.', 'reason_required')
    record = DefenseApprovalRecord.objects.create(
        application=app, actor=actor, role='admin', attempt=app.current_attempt,
        action='admin_intervention', comments=reason,
    )
    log_audit(actor, 'application.admin_intervention', target=app,
              summary=f'Admin intervention recorded: {reason}',
              metadata={'record_id': record.recordID, 'attempt': app.current_attempt,
                        'application_status': app.status, 'reason': reason})
    notify(app.user, 'Administrative note recorded',
           f'An administrative intervention was recorded for {app.research_title or "your defense application"}: {reason}',
           'workflow', f'/user/defense-application/{stage_of(app)}',
           {'application_id': app.applicationID, 'attempt': app.current_attempt})
    return record


# ---------------------------------------------------------------------------
# Panel Nomination Word form
# ---------------------------------------------------------------------------
def _proponent_fields(proponents):
    from .official_forms import clean
    names = [clean(p.get('name') if isinstance(p, dict) else str(p)) for p in proponents or []]
    names = list(filter(None, names))
    return {f'co_researcher{i + 1}': '\n'.join(names[i:] if i == 4 else names[i:i + 1])
            for i in range(5)}


def panel_nomination_context(nomination):
    """Build the official template context from the persisted nomination."""
    roster = nomination_roster(nomination)
    frozen = {m.get('faculty_id'): m.get('name') for m in nomination.faculty_roster or []
              if isinstance(m, dict)}
    for entry in roster:
        entry['name'] = frozen.get(entry['faculty_id']) or entry['name']
    return {
        'research_title': nomination.research_title,
        'lead_researcher': nomination.lead_researcher or '',
        'department': nomination.department,
        'faculty_roster': roster,
        **_proponent_fields(nomination.proponents),
    }


def _nomination_signatures(nomination):
    if not (nomination.status == 'approved' and nomination.adviser_approved_at
            and nomination.department_head_approved_at and nomination.approved_at
            and nomination.department_head_approved_by_id):
        return None
    decisions = {(d.role, d.actor_id): d for d in nomination.decisions.filter(
        attempt=nomination.current_attempt).order_by('decided_at', 'pk')}
    roster = nomination_roster(nomination)
    actors = dict(Faculty.objects.filter(pk__in=[m['faculty_id'] for m in roster])
                  .values_list('pk', 'user_id'))
    if (len(set(actors.values())) < 4 or len(actors) != len(roster)
            or (nomination.faculty_roster and len(nomination.faculty_roster) != len(roster))
            or not any(m['role'] == 'adviser' and m['faculty_id'] == nomination.adviser_id
                       for m in roster)):
        return None
    signatures = {}
    for member in roster:
        role = member['role']
        actor = actors.get(member['faculty_id'])
        if not actor or (role == 'adviser' and actor != nomination.adviser_approved_by_id):
            return None
        key = 'endorsement' if role == 'adviser' else role if role in SIGNATURE_SLOTS else 'extra'
        decision = decisions.get((key, actor))
        if not decision or not decision.signature or decision.decision != (
                'approved' if role == 'adviser' else 'accepted'):
            return None
        signatures[member['faculty_id']] = decision.signature
    head = decisions.get(('department_head', nomination.department_head_approved_by_id))
    if not head or head.decision != 'approved' or not head.signature:
        return None
    return signatures, head.signature


def _layout_signed(document, roster, signatures, head, dean=None, *, proponents=(), lead=''):
    from .official_forms import layout
    roles = list(SIGNATURE_SLOTS)
    if not dean:
        roles[:2] = ['adviser', 'panel_chair']
    entries = {m['role']: m for m in roster if m['role'] in roles}
    if len(entries) != sum(m['role'] in roles for m in roster):
        raise WorkflowError('Duplicate signed roster positions.', 'locked')
    ordered = [entries.get(role, {'role': role}) for role in roles]
    ordered.extend(m for m in roster if m['role'] not in roles)
    members = []
    for entry in ordered:
        label = {'adviser': 'Adviser', 'panel_chair': 'Panel Chair'}.get(entry['role'], 'Member')
        faculty_id = entry.get('faculty_id')
        if faculty_id and (not signatures.get(faculty_id) or not entry.get('name')):
            raise WorkflowError('Missing signed roster entry.', 'locked')
        members.append((label, entry.get('name', ''), signatures.get(faculty_id)))
    try:
        layout(document, members, head, dean, proponents=proponents, lead=lead)
    except (OSError, ValueError) as exc:
        raise WorkflowError('The recorded signature image cannot be read.', 'locked') from exc


def render_panel_nomination_docx(user, data, nomination=None):
    """Render only persisted fields and consented snapshots from this attempt."""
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

    from .official_forms import clean
    signed = nomination and _nomination_signatures(nomination)
    if not signed:
        raise WorkflowError('A complete set of signed nomination approvals is required.', 'locked')
    signatures, head = signed
    context = panel_nomination_context(nomination)
    context = {k: clean(v) for k, v in context.items()}
    output_dir = os.path.join(settings.MEDIA_ROOT, 'panel_nomination')
    os.makedirs(output_dir, exist_ok=True)
    timestamp = timezone.now().strftime('%Y%m%d_%H%M%S_%f')
    stored_name = f'Panel-Nomination_{timestamp}.docx'
    path = os.path.join(output_dir, stored_name)
    shutil.copy2(template, path)
    doc = DocxTemplate(path)
    doc.render(context, autoescape=True)
    doc.save(path)

    rendered = Document(path)
    names = [context[f'co_researcher{i}'] for i in range(1, 6) if context[f'co_researcher{i}']]
    _layout_signed(rendered, context['faculty_roster'], signatures,
                   (full_name(nomination.department_head_approved_by), head),
                   proponents=names, lead=context['lead_researcher'])
    rendered.save(path)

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
    from .official_forms import matches_defense
    code = TEMPLATE_CODES.get((stage or '').lower(), 'application')
    record = OfficialTemplate.objects.filter(code=code, is_active=True).first()
    if record and record.file and matches_defense(record.file.path, stage):
        return record.file.path
    return os.path.join(settings.BASE_DIR, 'rkive', 'templates', 'word_templates', BUILTIN_TEMPLATES[code])


def _get_or_create_defense_draft(user, context, stage, roster, nomination):
    """Reuse a draft for this group/stage/title instead of duplicating rows."""
    title = (context.get('research_title') or '').strip()
    qs = ApplicationDefense.objects.filter(
        user=user, defense_type=stage, status='draft',
    ).order_by('-applicationID')
    app = qs.filter(nomination=nomination).first() if nomination else qs.filter(research_title__iexact=title).first()
    created = app is None
    if created:
        app = ApplicationDefense(
            user=user, defense_type=stage, status='draft',
            department=context.get('department') or '',
            research_title=title,
        )
    if created:
        context = {**defense_prefill(nomination, stage), **context}
    apply_application_data(app, context, app.faculty_roster or roster, nomination)
    app.save()
    app.group_members.add(user)
    if created:
        seed_assignments_from_roster(app, roster, user)
    return app, created


def _prepend_revision_notice(path, text):
    """Add a visible notice at the top of a generated DOCX (never edits old files)."""
    try:
        from docx import Document
        from docx.shared import Pt
        document = Document(path)
        paragraph = document.add_paragraph()
        run = paragraph.add_run(text)
        run.bold = True
        run.font.size = Pt(11)
        body = document.element.body
        body.remove(paragraph._p)
        body.insert(0, paragraph._p)
        document.save(path)
    except Exception as exc:
        raise WorkflowError('Could not mark the revised document.', 'locked') from exc


def _official_signers(document, app):
    def official(action):
        record = app.approval_records.filter(attempt=app.current_attempt, action=action).first()
        if not _has_snapshot(record) or not record.actor:
            raise WorkflowError('Missing official approval signature.', 'locked')
        return full_name(record.actor), record.signature

    frozen = {entry.get('faculty_id'): entry for entry in app.faculty_roster or []
              if isinstance(entry, dict)}
    roster, signatures = [], {}

    def include(role, faculty, signature):
        entry = frozen.get(faculty.pk, {})
        roster.append({'role': role, 'faculty_id': faculty.pk, 'name': entry.get('name') or faculty.name})
        signatures[faculty.pk] = signature

    include('adviser', app.adviser, official('adviser_endorsed')[1])
    for assignment in active_assignments(app, include_adviser=False):
        approval = _approval_for(app, assignment.panelist)
        include(assignment.position, assignment.panelist, approval.signature)
    _layout_signed(document, roster, signatures, official('dh_recommended'), official('dean_approved'))
    return len(roster) - 1


def _official_defense_datetime(day, start):
    """Display the confirmed start time in the institutional form's notation."""
    if start.hour == 12 and not start.minute:
        clock = '12NN'
    else:
        minutes = f':{start.minute:02d}' if start.minute else ''
        period = 'AM' if start.hour < 12 else 'PM'
        clock = f'{start.hour % 12 or 12}{minutes}{period}'
    return f'{day.strftime("%B").upper()} {day.day}, {day.year} @ {clock}'


def _authoritative_schedule_text(app):
    """Return (datetime_text, venue_text, schedule) for document rendering."""
    schedule = current_attempt_active_schedule(app)
    if schedule and schedule.status == 'confirmed':
        return (
            _official_defense_datetime(schedule.defense_date, schedule.start_time),
            schedule.venue_or_link or '',
            schedule,
        )
    return '', '', schedule


@transaction.atomic
def render_application_preview(user, data, stage, application_id=None):
    """Legacy stage routes are read-only aliases of the official signed export."""
    if not str(application_id).isdecimal():
        raise WorkflowError('An approved application is required.', 'locked')
    app = ApplicationDefense.objects.select_for_update().filter(pk=application_id, defense_type=stage).first()
    if not app or not can_view_application(user, app):
        raise WorkflowError('You may not access this application.', 'forbidden')
    path, _ = render_signed_form(app)
    pdf = convert_defense_pdf(path)
    return pdf, os.path.basename(pdf), 'application/pdf', app


def _word_available():
    import sys
    from importlib.util import find_spec
    if sys.platform != 'win32' or find_spec('win32com') is None:
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r'Word.Application\CLSID'):
            return True
    except OSError:
        return False


def convert_defense_pdf(source):
    """Use office software when available, otherwise render the built-in forms locally."""
    import shutil
    import subprocess
    import sys
    import tempfile
    from pathlib import Path
    source = Path(source).resolve()
    pdf = source.with_suffix('.pdf')
    try:
        office = None if settings.PORTABLE_PDF else shutil.which('soffice')
        if office:
            with tempfile.TemporaryDirectory() as profile:
                subprocess.run([office, '-env:UserInstallation=' + Path(profile).as_uri(),
                                '--headless', '--convert-to', 'pdf', '--outdir', str(source.parent),
                                str(source)], check=True, timeout=90)
        elif not settings.PORTABLE_PDF and _word_available():
            subprocess.run([sys.executable, '-c', """
import sys
from win32com.client import DispatchEx
word = DispatchEx('Word.Application')
try:
    word.Visible = False
    word.DisplayAlerts = 0
    word.AutomationSecurity = 3
    doc = word.Documents.Open(sys.argv[1], ReadOnly=True, AddToRecentFiles=False)
    doc.ExportAsFixedFormat(sys.argv[2], 17)
    doc.Close(False)
finally:
    word.Quit(False)
""", str(source), str(pdf)], check=True, timeout=90)
        else:
            from .portable_pdf import render
            render(source, pdf)
        import pymupdf
        with pymupdf.open(pdf) as result:
            if not result.is_pdf or len(result) != 1:
                raise WorkflowError('The official form must fit on one page.', 'unavailable')
    except (OSError, ValueError, RuntimeError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        raise WorkflowError('PDF export failed. Check the official template and page layout.', 'unavailable') from exc
    return str(pdf)


def revision_needs_authorization(app, schedule):
    return bool(schedule and app.dean_approved_at and schedule.confirmed_at
                and schedule.confirmed_at > app.dean_approved_at
                and scheduling_status_for(schedule) == 'rescheduled'
                and not AuditLog.objects.filter(action='schedule.reissue_authorized',
                    target_type='users.defenseschedule', target_id=str(schedule.pk),
                    actor_id=app.dean_approved_by_id).exists())


def _approval_for(app, faculty):
    if not faculty:
        return None
    return PanelApproval.objects.filter(
        application=app, panelist=faculty, attempt=app.current_attempt,
        status='approved',
    ).order_by('-decided_at', '-approvalID').first()


def _has_snapshot(record):
    return bool(record and record.signature and record.signature.storage.exists(record.signature.name))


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
        if (not _has_snapshot(approval) or approval.assignment_id != assignment.pk
                or approval.reviewer_id != assignment.panelist.user_id):
            waiting.append(f'{name} (approval signature)')

    schedule = current_attempt_active_schedule(app)
    if (not schedule or schedule.status != 'confirmed' or not schedule.confirmed_at
            or not schedule.confirmed_by_id or schedule.confirmed_by_id != app.adviser_endorsed_by_id
            or not schedule.venue_or_link.strip()):
        waiting.append('confirmed defense schedule')
    elif revision_needs_authorization(app, schedule):
        waiting.append('Dean authorization to reissue the revised signed PDF')
    # Defense approval chain must be complete before exposing signed form.
    if (not app.adviser_endorsed_at or not is_endorsed_for_attempt(app)
            or not app.adviser_id or app.adviser.user_id != app.adviser_endorsed_by_id):
        waiting.append('Adviser endorsement')
    if not app.panel_review_completed_at:
        waiting.append('Completed panel review/approvals')
    if not app.dh_recommended_at:
        waiting.append('Department Head recommendation')
    if not app.dean_approved_at or app.status != 'approved':
        waiting.append('Dean final approval')

    if not waiting:
        for action, actor_id, label in (
            ('adviser_endorsed', app.adviser_endorsed_by_id, 'Adviser'),
            ('dh_recommended', app.dh_recommended_by_id, 'Department Head'),
            ('dean_approved', app.dean_approved_by_id, 'Dean'),
        ):
            record = app.approval_records.filter(attempt=app.current_attempt, action=action).first()
            if not actor_id or not _has_snapshot(record) or record.actor_id != actor_id:
                waiting.append(f'{label} signature')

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
    from docxtpl import DocxTemplate
    from .official_forms import clean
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

    doc = DocxTemplate(target)
    sched_datetime, sched_place, active_schedule = _authoritative_schedule_text(app)
    if not sched_datetime or not sched_place:
        raise WorkflowError(
            'A confirmed defense schedule (date, time, and venue) is required before generating the official form.',
            'invalid',
        )
    rescheduled = bool(
        active_schedule and scheduling_status_for(active_schedule) == 'rescheduled'
    )
    context = dict(app.form_data or {})
    context.update({
        'department': app.department or '',
        'lead_researcher': app.lead_researcher or '',
        'lead_contactno': app.lead_contactno or '',
        'research_title': app.research_title or '',
        'datetime_defense': sched_datetime,
        'place_defense': sched_place,
        'documenter': app.documenter or '',
    })
    context.update(_proponent_fields(app.proponents))

    doc.render({k: clean(v) for k, v in context.items()}, autoescape=True)
    doc.save(target)
    rendered = Document(target)
    signature_count = _official_signers(rendered, app)
    rendered.save(target)

    if rescheduled and active_schedule:
        _prepend_revision_notice(
            target,
            f'REVISED DEFENSE SCHEDULE (Revision {serialize_schedule(active_schedule)["revision_number"]}) - '
            f'This official form reflects the rescheduled '
            f'{STAGE_LABELS.get(stage_of(app), stage_of(app))} defense on '
            f'{sched_datetime} at {sched_place}. '
            f'Reason: {_schedule_reschedule_reason(active_schedule) or "Rescheduled by the assigned Adviser."} '
            f'Previously issued and signed documents remain unchanged.',
        )

    return target, signature_count


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------
def serialize_assignment(assignment):
    return {
        'source': assignment.source,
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
        'review_key': invitation_review_key(assignment),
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


def serialize_application(app, user=None, include_history=True, *, approval_queue=False):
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
        'faculty_roster': app.faculty_roster or (assignment_roster(app) if app.status == 'approved' else []) or nomination_roster(app.nomination),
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
        'adviser_name': app.adviser.name if app.adviser else '',
        'documenter': app.documenter or '',
        'adviser_id': app.adviser_id,
        'panel_chair_id': app.panel_chair_id,
        'panel1_id': app.panel1_id,
        'panel2_id': app.panel2_id,
        'panel3_id': app.panel3_id,
        'pdf_file': '',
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
        'form_url': f'/api/applications/{app.applicationID}/form/' if signed_ready else '',
        'signed_form_ready': signed_ready,
        'signed_form_reason': signed_reason,
        'review_key': application_review_key(app, user) if user else None,
        **application_queue_meta(app, user),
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
            and assignment.position != 'adviser' and assignment.source in ('direct', 'nomination')
            and app.status != 'approved' and not _can_act_as_adviser_for_app(user, app)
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
    all_schedules = list(current_attempt_schedules(app)) if include_history or approval_queue or signed_ready else []
    active_schedule = next((s for s in reversed(all_schedules) if s.is_active and s.status == 'confirmed'), None)
    if not active_schedule:
        active_schedule = next((s for s in reversed(all_schedules) if s.is_active), None)
    if active_schedule:
        data['schedule'] = serialize_schedule(
            active_schedule,
            find_schedule_conflicts(
                app, active_schedule.defense_date, active_schedule.start_time,
                active_schedule.end_time,
                exclude_schedule_id=active_schedule.scheduleID,
                venue=active_schedule.venue_or_link,
            ) if active_schedule.status == 'confirmed' else [],
            published=signed_ready,
        )
    else:
        data['schedule'] = None
    confirmed = active_schedule and active_schedule.status == 'confirmed'
    data['datetime_defense'] = _format_schedule_datetime(active_schedule) if confirmed else ''
    data['place_defense'] = active_schedule.venue_or_link if confirmed else ''
    data['form_data'] = {**data['form_data'], 'datetime_defense': data['datetime_defense'],
                         'place_defense': data['place_defense']}
    scheduling_status = scheduling_status_for(active_schedule or (all_schedules[-1] if all_schedules else None))
    data['scheduling_status'] = scheduling_status
    data['scheduling_status_label'] = (data['schedule']['scheduling_status_label'] if active_schedule
                                       else SCHEDULING_STATUS_LABELS.get(scheduling_status, scheduling_status))
    data['approval_status'] = app.status or 'draft'
    data['approval_status_label'] = approval_status_label(app)
    if active_schedule:
        data['schedule']['can_reschedule'] = bool(user and _can_act_as_adviser_for_app(user, app)
            and app.status in ('panel_review', 'recommended', 'approved', 'adviser_endorsed')
            and active_schedule.status == 'confirmed' and is_endorsed_for_attempt(app))
        data['schedule']['can_authorize'] = bool(user and user.pk == app.dean_approved_by_id
            and dean_covers(user, app.department) and revision_needs_authorization(app, active_schedule))
        if signed_ready:
            data['pdf_file'] = f'defense_{app.pk}_{active_schedule.pk}.pdf'
    if include_history:
        data['schedule_history'] = [
            data['schedule'] if row == active_schedule else serialize_schedule(row)
            for row in reversed(all_schedules)
        ]
    if user:
        data['permissions'] = {
            'can_view': can_view_application(user, app),
            'can_edit': can_edit_application(user, app),
            'can_submit': can_submit_for_group(user, app),
            'can_assign_panels': can_assign_panels(user, app),
            'can_recommend': bool(app.status == 'panel_review' and app.panel_review_completed_at
                and can_manage_department(user, app.department) and app.adviser_endorsed_by_id != user.pk
                and not _is_own_submission(user, app)
                and not _prior_application_actions(user, app).intersection({'adviser_endorsed', 'panel_approved'})),
            'can_final_approve': bool(app.status == 'recommended' and app.dh_recommended_at
                and dean_covers(user, app.department) and app.dh_recommended_by_id != user.pk
                and not _is_own_submission(user, app) and not _prior_application_actions(user, app)),
            'can_reschedule': bool(data['schedule'] and data['schedule']['can_reschedule']),
        }
    return data
