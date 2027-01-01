"""Group roster editing. The nomination owns membership; defenses keep snapshots."""
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import ApplicationDefense, Faculty, Notification, PanelApplication, UserAccount
from .services import get_faculty_profile, is_admin, log_audit, has_role
from .workflow_services import (
    WorkflowError, _can_act_as_adviser_for_app, _panel_registration_ok_for_faculty, _start_nomination_attempt,
    cancel_schedule,
    can_manage_department, eligible_nominee, ensure_student_registration_approved,
    full_name, nomination_roster, normalize_proponents, notify, roster_with_departments, sanitize_roster, sync_legacy_proponent_fields,
    serialize_student_registration, student_registration_gate, sync_legacy_roster_fields, validate_registration_adviser,
)


def _authority(actor, student, nomination):
    department = student.registration_department or student.department or (nomination and nomination.department)
    if not actor.is_active or is_admin(actor):
        return None
    adviser_id = (nomination and nomination.adviser_id) or student.registration_adviser_id
    if has_role(actor, 'panel') and adviser_id:
        faculty = get_faculty_profile(actor)
        if faculty and faculty.pk == adviser_id:
            return 'adviser'
    if can_manage_department(actor, department):
        return 'department_head'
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
        'proponents': normalize_proponents(nomination.proponents) if nomination and nomination.proponents else
            list(student.registration_proponents.values('name', 'email', 'student_number', 'is_lead')),
        'lead_researcher': (nomination and nomination.lead_researcher) or next(
            (p.name for p in student.registration_proponents.all() if p.is_lead), full_name(student)),
        'student_id': student.pk, 'student': full_name(student) or student.email,
        'department': student.registration_department or student.department or (nomination and nomination.department) or '',
        'nomination_id': nomination.pk if nomination else None,
        'research_title': nomination.research_title if nomination else '',
        'status': nomination.status if nomination else 'draft',
        'attempt': nomination.current_attempt if nomination else 1,
        'faculty_roster': roster, 'declined': declined,
        'can_transfer': authority == 'department_head',
        'has_defenses': bool(nomination and nomination.defenses.exists()),
    }


def roster_groups(actor, student_id=None):
    if not has_role(actor, 'panel') or not actor.is_active or is_admin(actor):
        raise WorkflowError('Only assigned advisers may access the panel editor.', 'forbidden')
    faculty = get_faculty_profile(actor)
    if not faculty:
        return []
    students = UserAccount.objects.filter(
        Q(registration_status='approved') | Q(registration_legacy_exempt=True),
        is_active=True, account_type='student',
    ).prefetch_related('registration_proponents').order_by('last_name', 'pk')
    if student_id is not None:
        if not student_id.isdecimal() or len(student_id) > 18:
            return []
        students = students.filter(pk=student_id)
    students = students.filter(Q(registration_adviser=faculty) | Q(
        pk__in=PanelApplication.objects.filter(adviser=faculty).values('user_id')))
    result = []
    for student in students:
        if not student_registration_gate(student)[0]:
            continue
        nominations = list(PanelApplication.objects.filter(user=student).order_by('-pk'))
        for nomination in nominations or [None]:
            if ((nomination and nomination.adviser_id) or student.registration_adviser_id) != faculty.pk:
                continue
            if not (nomination and nomination.defenses.filter(defense_type='final', status='approved').exists()):
                group = _group(student, nomination, 'adviser')
                if student_id is not None:
                    group['faculty_roster'] = roster_with_departments(group['faculty_roster'])
                result.append(group)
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
    # Transferring supervision is separate from choosing a chair and members.
    if role == 'department_head':
        entries = data.get('faculty_roster')
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise WorkflowError('Select a valid roster.')
        def committee(roster):
            return [(e.get('role'), e.get('faculty_id')) for e in roster if e.get('role') != 'adviser']
        if not nom or committee(entries) != committee(old):
            raise WorkflowError('Only the assigned adviser may change the panel.', 'forbidden')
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
    _reset_unfinished(actor, nom, reason, roster=roster)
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
               f'/user/panel-nomination?nomination_id={nom.pk}' if user.pk in recipients else '/panel/dashboard',
               {'nomination_id': nom.pk, 'attempt': nom.current_attempt})
    return _group(student, nom, role)


def _reset_unfinished(actor, nom, reason, *, roster=None, standalone=None):
    drafts = nom.defenses.select_for_update().exclude(status='approved') if nom else [standalone]
    bump_nomination = nom and nom.status != 'draft'
    for app in drafts:
        was_draft = app.status == 'draft'
        log_audit(actor, 'application.roster_changed' if roster else 'application.proponents_changed',
                  target=app, summary=reason or 'Panel roster updated.',
                  metadata={'attempt': app.current_attempt, 'reason': reason, 'status': app.status,
                            'roster': app.faculty_roster, 'pdf': app.pdf_file.name,
                            'signature': app.final_approval_signature.name})
        cancel_schedule(app)
        if nom or not was_draft:
            app.panel_assignments.filter(is_active=True).update(is_active=False)
        Notification.objects.filter(metadata__application_id=app.pk, is_dismissed=False,
            title__in=['Defense application for review', 'Application ready for panel review',
                       'Application ready for DH recommendation', 'Application awaiting final approval',
                       'Defense panel assignment']).update(is_read=True, is_dismissed=True, dismissed_at=timezone.now())
        app.status = 'draft'
        app.submitted_at = None
        app.decision_reason = ''
        app.pdf_file = ''
        if roster:
            app.faculty_roster = roster
            sync_legacy_roster_fields(app, roster)
        if not bump_nomination and not was_draft:
            # A returned/sent defense loses its stale decisions even when the
            # nomination itself is still a draft and keeps its attempt.
            app.current_attempt += 1
            app.panel_locked = False
        app.save()
    if bump_nomination:
        _start_nomination_attempt(nom, actor)


@transaction.atomic
def update_proponents(actor, application_id, data):
    faculty = get_faculty_profile(actor)
    if not actor.is_active or is_admin(actor) or not has_role(actor, 'panel') or not faculty:
        raise WorkflowError('Only the assigned adviser may edit names.', 'forbidden')
    target = ApplicationDefense.objects.filter(pk=application_id, adviser=faculty)
    nom_id = target.values_list('nomination_id', flat=True).first()
    nom = PanelApplication.objects.select_for_update().filter(pk=nom_id).first()
    app = target.select_for_update().filter(nomination=nom).first()
    if not app or not _can_act_as_adviser_for_app(actor, app) or (nom and nom.adviser_id != faculty.pk):
        raise WorkflowError('Only the assigned adviser may edit names.', 'forbidden')
    if app.status == 'approved' or (nom and nom.defenses.filter(defense_type='final', status='approved').exists()):
        raise WorkflowError('Completed records cannot be changed.', 'locked')
    people = normalize_proponents(app.proponents)
    old = [p['name'] for p in people]
    if not isinstance(data, dict) or data.get('attempt') != app.current_attempt or data.get('previous_names') != old:
        raise WorkflowError('Refresh the application before saving.', 'conflict')
    names = data.get('names')
    if (not old or not isinstance(names, list) or len(names) != len(old) or
            any(not isinstance(n, str) or not 0 < len(n.strip()) <= 255 for n in names)):
        raise WorkflowError('Enter a name of up to 255 characters for each proponent.')
    names = [n.strip() for n in names]
    if old == names:
        return
    if len(set(n.casefold() for n in names)) != len(names):
        raise WorkflowError('Proponent names must be distinct.')
    forms = [app]
    if nom:
        forms = [nom, *nom.defenses.select_for_update().exclude(status='approved')]
        if any(f.adviser_id and f.adviser_id != faculty.pk for f in forms):
            raise WorkflowError('The adviser assignment changed.', 'conflict')
    for form in forms:
        rows = form.proponents or people
        updated = []
        for row in rows:
            person = dict(row) if isinstance(row, dict) else {'name': row}
            for field in ('user', 'email', 'name'):
                value = person.get(field)
                if isinstance(value, str):
                    value = value.strip()
                matches = [i for i, p in enumerate(people) if value and p[field] == value]
                if len(matches) == 1:
                    break
            if len(matches) != 1:
                raise WorkflowError('The group membership differs between forms. Review it first.', 'conflict')
            name = names[matches[0]]
            if person.get('is_lead') or person['name'].strip() == form.lead_researcher:
                form.lead_researcher = name
            updated.append({**person, 'name': name})
        form.proponents = updated
        sync_legacy_proponent_fields(form, updated)
        form.co_researcher1 = form.co_researcher
        form.form_data = {**(form.form_data or {}), 'proponents': updated, 'lead_researcher': form.lead_researcher}
        for index in range(1, 6):
            form.form_data[f'co_researcher{index}'] = getattr(form, f'co_researcher{index}')
        form.save()
    _reset_unfinished(actor, nom, 'Proponent names corrected by adviser.', standalone=app)
    if nom:
        nom.docx_file = nom.pdf_file = ''
        nom.save()
    log_audit(actor, 'proponents.renamed', target=app, summary='Adviser updated proponent names.',
              metadata={'previous': old, 'names': names})
    notify(app.user, 'Proponent names updated', 'Review your updated forms and resubmit for approval.',
           'workflow', '/user/panel-nomination' if nom else '/user', {'application_id': app.pk})
