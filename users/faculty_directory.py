"""Read-only faculty workloads. Never derive the viewer's scope from filters."""
from django.conf import settings

from .models import ApplicationDefense, Department, Faculty, PanelApplication, UserAccount
from .panel_rosters import _group
from .rbac import get_active_roles
from .workflow_services import (
    WorkflowError, _next_schedule_subquery, _registration_rows, _research_group_key,
    canonical_department_key, get_panel_student_detail, roster_with_departments,
    stage_of, student_group_page, user_department,
)


def _scope(user):
    roles = get_active_roles(user)
    departments = list(Department.objects.all())
    if 'dean' in roles:
        colleges = getattr(settings, 'DEAN_DEPARTMENTS', None)
        if colleges is None:
            return lambda value: True
        labels = colleges.get(user.email, [])
    elif 'department_head' in roles and user_department(user):
        labels = [user_department(user)]
    else:
        raise WorkflowError('A department head or dean is required.', 'forbidden')
    keys = {canonical_department_key(label, departments) for label in labels} - {''}
    return lambda value: canonical_department_key(value, departments) in keys


def _groups(ids, in_scope):
    # Choose the furthest stage before counting so previous stages and
    # replaced panelists cannot inflate the current workload.
    ranks = {'concept': 1, 'proposal': 2, 'final': 3}
    latest = {}
    apps = ApplicationDefense.objects.select_related('nomination', 'user').only(
        'user__department', 'nomination__department', 'nomination__adviser_id',
        'department', 'research_title', 'defense_type', 'status', 'adviser_id', 'current_attempt',
    ).prefetch_related('panel_assignments').order_by('pk')
    for app in apps:
        if not in_scope(app.department or (app.nomination and app.nomination.department)
                        or (app.user and app.user.department)):
            continue
        key = _research_group_key(app)
        if key not in latest or ranks.get(stage_of(app), 0) >= ranks.get(stage_of(latest[key]), 0):
            latest[key] = app
    for app in latest.values():
        duties = {}
        for assignment in app.panel_assignments.all():
            if assignment.is_active and assignment.attempt == app.current_attempt and assignment.response != 'declined':
                duties[assignment.panelist_id] = {
                    'panel_chair': 'chair', 'adviser': 'adviser',
                }.get(assignment.position, 'member')
        adviser = app.adviser_id or (app.nomination and app.nomination.adviser_id)
        if adviser:
            duties[adviser] = 'adviser'
        for pk in duties.keys() & ids:
            yield pk, duties[pk], app, None
    for row in _registration_rows(None, directory_ids=ids):
        if in_scope(row['department']) and f"nomination:{row['nomination_id']}" not in latest:
            yield row.pop('faculty_id'), 'adviser', None, row


def _schedule(schedule):
    if schedule:
        return {k: schedule.get(k) for k in (
            'schedule_id', 'application_id', 'stage', 'attempt', 'date', 'start_time', 'end_time',
            'venue_or_link', 'scheduling_status_label', 'status', 'superseded', 'confirmed_at')}


def _detail(user, faculty, in_scope, group_id, positions, registrations):
    if len(group_id) <= 19 and group_id.isdecimal() and int(group_id) in positions:
        detail = get_panel_student_detail(user, int(group_id), directory_faculty=faculty, in_scope=in_scope)
        detail['can_edit_names'] = False
        detail['my_role_label'] = {'chair': 'Panel Chair', 'member': 'Panel Member',
                                   'adviser': 'Adviser'}[positions[int(group_id)]]
        # Only return fields used by the four read-only cards.
        detail['application'] = {k: detail['application'].get(k) for k in (
            'application_id', 'stage', 'attempt', 'status', 'schedule', 'faculty_roster')}
        detail['application']['schedule'] = _schedule(detail['application']['schedule'])
        for stage in detail['defense_history']:
            stage['has_revisions'] = False
            stage['schedule'] = _schedule(stage['schedule'])
            stage['schedule_history'] = [_schedule(s) for s in stage['schedule_history']]
            # Keep progress totals without disclosing individual votes or comments.
            stage.pop('approval_records')
            stage.pop('approvals')
        detail.pop('documents')
        detail.pop('schedules')
    else:
        row = next((r for r in registrations if r['id'] == group_id), None)
        if not row:
            raise WorkflowError('Group unavailable.', 'not_found')
        student = UserAccount.objects.get(pk=row['student']['user_id'])
        nom = PanelApplication.objects.filter(pk=row['nomination_id'], user=student).first()
        group = _group(student, nom, 'viewer')
        detail = {
            'student': row['student'], 'research': row, 'my_role_label': 'Adviser',
            'proponents': group['proponents'], 'group_members': [], 'defense_history': [],
            'application': {'faculty_roster': roster_with_departments(group['faculty_roster']), 'status': 'draft'},
            'can_edit_names': False,
        }
    detail['application']['faculty_roster'] = [
        member for member in detail['application']['faculty_roster'] if in_scope(member.get('department'))]
    return {'faculty_name': faculty.name, 'detail': detail}


def directory(user, params, faculty_id=None, group_id=None):
    in_scope = _scope(user)
    people = Faculty.objects.filter(user__is_active=True).select_related('user').order_by('name')
    if faculty_id is not None:
        people = people.filter(pk=faculty_id)
    faculty = {f.pk: f for f in people if in_scope(f.user.department or f.department)
               and 'panel' in get_active_roles(f.user, audit_expiry=False)}
    if faculty_id is not None and faculty_id not in faculty:
        raise WorkflowError('Faculty member unavailable.', 'not_found')
    if not faculty:
        return []
    rows = {pk: {'id': pk, 'name': f.name, 'department': f.user.department or f.department or '',
                 'adviser': 0, 'chair': 0, 'member': 0} for pk, f in faculty.items()}
    positions, registrations = {}, []
    for pk, duty, app, row in _groups(set(rows), in_scope):
        if not app or stage_of(app) != 'final' or app.status != 'approved':
            rows[pk][duty] += 1
        if faculty_id is not None:
            if app:
                positions[app.pk] = duty
            else:
                registrations.append(row)
    if faculty_id is None:
        return list(rows.values())
    person = faculty[faculty_id]
    if group_id is not None:
        return _detail(user, person, in_scope, group_id, positions, registrations)
    # Keep the directory list aggregate-only. Show contact details after
    # checking the requested faculty member belongs to the viewer's scope.
    rows[faculty_id].update(title=person.title or '', email=person.user.email)
    role = params.get('role')
    if role in ('chair', 'member'):
        positions = {pk: duty for pk, duty in positions.items() if duty == role}
        registrations = []
    applications = ApplicationDefense.objects.filter(pk__in=positions).select_related(
        'user', 'nomination').prefetch_related('panel_assignments', 'group_members',
        'user__registration_proponents').annotate(_next_schedule_id=_next_schedule_subquery())
    page = student_group_page(person, params, applications, registrations, positions)
    return {**page, 'faculty': rows[faculty_id]}
