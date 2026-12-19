"""Group roster editing. The nomination owns membership; defenses keep snapshots."""
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Faculty, Notification, PanelApplication, UserAccount
from .services import get_account_type, get_faculty_profile, log_audit
from .workflow_services import (
    WorkflowError, _panel_registration_ok_for_faculty, _start_nomination_attempt,
    can_manage_department, eligible_nominee, ensure_student_registration_approved,
    full_name, nomination_roster, normalize_proponents, notify, sanitize_roster,
    serialize_student_registration, student_registration_gate, sync_legacy_roster_fields, validate_registration_adviser,
)


def _authority(actor, student, nomination):
    department = student.registration_department or student.department or (nomination and nomination.department)
    if not actor.is_active:
        return None
    if can_manage_department(actor, department):
        return 'department_head'
    adviser_id = (nomination and nomination.adviser_id) or student.registration_adviser_id
    if get_account_type(actor) == 'panel' and adviser_id:
        faculty = get_faculty_profile(actor)
        if faculty and faculty.pk == adviser_id:
            return 'adviser'
    return None


def _group(student, nomination, authority):
    roster = nomination_roster(nomination)
    if not roster and student.registration_adviser_id:
        roster = sanitize_roster([{'role': 'adviser', 'faculty_id': student.registration_adviser_id}])
    declined = []
    if nomination:
        declined = list(nomination.defenses.exclude(status='approved').filter(
            panel_assignments__is_active=True, panel_assignments__response='declined',
        ).values_list('panel_assignments__panelist_id', flat=True))
    return {
        'student_id': student.pk, 'student': full_name(student) or student.email,
        'department': student.registration_department or student.department or (nomination and nomination.department) or '',
        'nomination_id': nomination.pk if nomination else None,
        'research_title': nomination.research_title if nomination else '',
        'status': nomination.status if nomination else 'draft',
        'attempt': nomination.current_attempt if nomination else 1,
        'faculty_roster': roster, 'declined': declined,
        'can_transfer': authority == 'department_head',
    }


def roster_groups(actor):
    if get_account_type(actor) not in ('department_head', 'panel') or not actor.is_active:
        raise WorkflowError('Only assigned advisers and Department Heads may manage rosters.', 'forbidden')
    students = UserAccount.objects.filter(
        Q(registration_status='approved') | Q(registration_legacy_exempt=True),
        is_active=True, account_type='student',
    ).order_by('last_name', 'pk')
    if get_account_type(actor) == 'panel':
        faculty = get_faculty_profile(actor)
        if not faculty:
            return []
        students = students.filter(Q(registration_adviser=faculty) | Q(
            pk__in=PanelApplication.objects.filter(adviser=faculty).values('user_id')))
    result = []
    for student in students:
        if not student_registration_gate(student)[0]:
            continue
        nominations = list(PanelApplication.objects.filter(user=student).order_by('-pk'))
        for nomination in nominations or [None]:
            role = _authority(actor, student, nomination)
            if role and not (nomination and nomination.defenses.filter(defense_type='final', status='approved').exists()):
                result.append(_group(student, nomination, role))
    return result


def _validate(entries):
    if not isinstance(entries, list) or len(entries) < 4:
        raise WorkflowError('Assign an adviser, a chair and at least two panel members.')
    roles = ['adviser', 'panel_chair'] + [f'panel{i}' for i in range(1, len(entries) - 1)]
    by_role = {}
    for entry in entries:
        if (not isinstance(entry, dict) or entry.get('role') not in roles
                or type(entry.get('faculty_id')) is not int or not 0 < entry['faculty_id'] < 2**63):
            raise WorkflowError('Each position needs a valid faculty selection.')
        by_role[entry['role']] = entry['faculty_id']
    if len(set(by_role.values())) != len(roles):
        raise WorkflowError('Choose a different faculty member for each position.')
    validate_registration_adviser(by_role['adviser'])
    faculty = Faculty.objects.select_related('user').in_bulk(by_role.values())
    for pk in by_role.values():
        person = faculty.get(pk)
        if not eligible_nominee(person):
            raise WorkflowError('Select faculty with active, eligible accounts.')
        if pk == by_role['adviser']:
            continue  # Adviser eligibility follows registration, not panel participation.
        ok, message = _panel_registration_ok_for_faculty(person)
        if not ok:
            raise WorkflowError(message, 'panel_registration_required')
    return sanitize_roster([{'role': role, 'faculty_id': by_role[role]} for role in roles])


@transaction.atomic
def update_roster(actor, data):
    student_id = data.get('student_id')
    nomination_id = data.get('nomination_id')
    if (type(student_id) is not int or not 0 < student_id < 2**63 or
            (nomination_id is not None and (type(nomination_id) is not int or not 0 < nomination_id < 2**63))):
        raise WorkflowError('Select a research group.')
    student = UserAccount.objects.select_for_update().filter(pk=student_id, is_active=True, account_type='student').first()
    if not student:
        raise WorkflowError('Research group unavailable.', 'forbidden')
    nominations = PanelApplication.objects.select_for_update().filter(user=student)
    nom = nominations.filter(pk=nomination_id).first() if nomination_id else None
    if nomination_id is not None and not nom:
        raise WorkflowError('Research group unavailable.', 'forbidden')
    role = _authority(actor, student, nom)
    if not role:
        raise WorkflowError('You cannot manage this group.', 'forbidden')
    ensure_student_registration_approved(student)
    if not nom and nominations.exists():
        raise WorkflowError('Refresh and select the existing nomination.', 'conflict')
    if nom and nom.defenses.filter(defense_type='final', status='approved').exists():
        raise WorkflowError('This group has completed its defenses.', 'locked')
    previous = _group(student, nom, role)
    old = previous['faculty_roster']
    if data.get('attempt', previous['attempt']) != previous['attempt'] or (
            'previous_ids' in data and data['previous_ids'] != [e['faculty_id'] for e in old]):
        raise WorkflowError('The roster changed. Refresh before saving.', 'conflict')
    roster = _validate(data.get('faculty_roster'))
    ids = {e['faculty_id'] for e in roster}
    if ids.intersection(previous['declined']):
        raise WorkflowError('Replace each faculty member who declined.')
    adviser_id = roster[0]['faculty_id']
    transfer = adviser_id != ((nom and nom.adviser_id) or student.registration_adviser_id)
    if transfer and role != 'department_head':
        raise WorkflowError('Only the Department Head may transfer an adviser.', 'forbidden')
    if nom and [(e['role'], e['faculty_id']) for e in roster] == [(e['role'], e['faculty_id']) for e in old]:
        return previous
    reason = data.get('reason') or ''
    if not isinstance(reason, str) or len(reason) > 1000:
        raise WorkflowError('Enter a reason of up to 1,000 characters.')
    reason = reason.strip()
    if (transfer or (nom and nom.status != 'draft')) and not reason:
        raise WorkflowError('Enter a reason for this change.', 'reason_required')
    if not nom:
        registration = serialize_student_registration(student)
        lead = next((p['name'] for p in registration['proponents'] if p['is_lead']), full_name(student))
        nom = PanelApplication.objects.create(user=student, status='draft', department=registration['department'],
            research_title='', lead_researcher=lead, proponents=normalize_proponents(registration['proponents']))
        nom.group_members.add(student)
    # The registration adviser identifies the original registration reviewer.
    # The nomination is authoritative for this group after a transfer.
    # Save references to old documents, never overwrite or remove stored files.
    # Reset unfinished defenses before opening the next nomination attempt.
    drafts = list(nom.defenses.select_for_update().exclude(status='approved'))
    bump_nomination = nom.status != 'draft'
    for app in drafts:
        was_draft = app.status == 'draft'
        log_audit(actor, 'application.roster_changed', target=app, summary='Panel roster updated.',
                  metadata={'attempt': app.current_attempt, 'reason': reason, 'status': app.status,
                            'roster': app.faculty_roster, 'pdf': app.pdf_file.name,
                            'signature': app.final_approval_signature.name})
        app.schedules.filter(is_active=True).update(is_active=False)
        app.panel_assignments.filter(is_active=True).update(is_active=False)
        Notification.objects.filter(metadata__application_id=app.pk, is_dismissed=False,
            title__in=['Defense application for review', 'Application ready for panel review',
                       'Application ready for DH recommendation', 'Application awaiting final approval',
                       'Defense panel assignment']).update(is_read=True, is_dismissed=True, dismissed_at=timezone.now())
        app.status = 'draft'
        app.submitted_at = None
        app.decision_reason = ''
        app.pdf_file = ''
        app.faculty_roster = roster
        sync_legacy_roster_fields(app, roster)
        if not bump_nomination and not was_draft:
            # A returned/sent defense loses its stale decisions even when the
            # nomination itself is still a draft and keeps its attempt.
            app.current_attempt += 1
            app.panel_locked = False
            app.adviser_endorsed_at = app.adviser_endorsed_by = None
            app.panel_review_completed_at = app.dh_recommended_at = app.dh_recommended_by = None
            app.approved_at = app.dean_approved_at = app.dean_approved_by = None
            app.final_approval_signature = None
        app.save()
    if bump_nomination:
        _start_nomination_attempt(nom, actor)
    nom.faculty_roster = roster
    nom.form_data = {**(nom.form_data or {}), 'faculty_roster': roster}
    sync_legacy_roster_fields(nom, roster)
    nom.save()
    log_audit(actor, 'nomination.roster_changed', target=nom, summary='Updated panel roster.',
              metadata={'attempt': nom.current_attempt, 'previous': old, 'roster': roster,
                        'previous_status': previous['status'], 'reason': reason, 'transfer': transfer})
    recipients = set(nom.group_members.values_list('pk', flat=True)) | {student.pk}
    faculty_users = Faculty.objects.filter(pk__in=ids | {e['faculty_id'] for e in old}).values_list('user_id', flat=True)
    for user in UserAccount.objects.filter(pk__in=recipients | set(faculty_users), is_active=True).exclude(pk=actor.pk):
        message = f'The panel roster for {nom.research_title or previous["student"]} was updated.'
        if reason:
            message += f' Reason: {reason}'
        if user.pk in recipients:
            message += ' Review and submit the nomination.'
        notify(user, 'Panel roster updated', message, 'workflow',
               f'/user/panel-nomination?nomination_id={nom.pk}' if user.pk in recipients else '/panel',
               {'nomination_id': nom.pk, 'attempt': nom.current_attempt})
    return _group(student, nom, role)
