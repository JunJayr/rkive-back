"""API views for RKIVE's stateful defense workflow."""
import os
from datetime import datetime

from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.db.models.functions import Lower, Trim
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.serializers import EmailField
from rest_framework.views import APIView
from .panel_rosters import roster_groups, update_roster

from .models import (
    ApplicationDefense, AuditLog, DefenseApprovalRecord, DefenseEndorsement, DefenseSchedule, Department, Faculty,
    Notification, OfficialTemplate, PanelApplication, PanelApproval, ReviewQueueClear,
    PanelAssignment, PanelRegistration, PendingRegistration, SystemSetting, UserAccount,
)
from .services import (
    can_administer_academics, get_account_type, get_faculty_profile,
    is_admin, is_dean, is_research_admin, is_superadmin, log_audit, paginate_queryset,
    has_role, has_any_role,
)
from .workflow_services import (
    APPLICATION_FIELDS, DEPARTMENT_ROLES, WorkflowError, admin_intervention,
    active_assignment_for_panelist, active_assignments, adviser_endorse_application,
    adviser_review_nomination, apply_application_data, remind_application_adviser,
    assign_panelist, attach_signature, can_assign_panels, can_edit_application,
    can_manage_department, can_manage_settings, can_submit_for_group,
    can_view_application, convert_defense_pdf, revision_needs_authorization, dean_covers, dean_final_approve_application,
    department_head_recommend_application, department_head_review_nomination,
    find_schedule_conflicts, current_attempt_active_schedule, current_attempt_schedules,
    reschedule_schedule, validate_schedule_fields, _can_act_as_adviser_for_app, publish_schedule,
    approved_stages, is_department_head, is_group_member, is_nomination_adviser,
    latest_nomination, defense_prefill,
    nomination_blockers, nomination_for_application, nomination_roster,
    nomination_status_reason, normalize_proponents, notify, panelist_schedules, staff_calendar,
    record_panel_decision, refresh_panel_lock, remove_panelist,
    replace_assignment, replace_nomination_assignment, reassignment_role,
    request_assignment_change,
    render_signed_form, respond_to_assignment, revise_application,
    review_panel_registration, review_student_registration, signed_download_gate,
    revise_nomination, save_nomination, seed_assignments_from_roster,
    serialize_application, serialize_assignment, serialize_nomination,
    serialize_panel_registration, serialize_schedule, serialize_student_registration,
    set_nomination_decision, stage_of, stage_gate,
    submission_blockers, submit_panel_registration, submit_student_registration,
    ensure_student_registration_approved, matching_department_values, canonical_department_key, full_name,
    student_registration_gate, get_panel_student_detail, list_panel_assignments,
    list_panel_evaluations, list_panel_students,
    sync_nomination_approval_from_invitations,
    unlock_panel_for_correction, user_department,
    panel_registration_eligibility, review_counts, assigned_registrations,
    adviser_applications, adviser_nominations, open_invitations, panel_invitations, notify_adviser_review,
    with_review_history, review_token,
    reconcile_admin_created_panel_registrations, STAGE_LABELS,
)


def _error(message, status=400, **extra):
    payload = {'error': message}
    payload.update(extra)
    return JsonResponse(payload, status=status)


def _workflow_error_response(exc, request=None):
    # Preserve the existing API status contract (blocked/panel-registration
    # errors historically surface as 400); only the registration gate,
    # previously uncovered by clients, maps to 403.
    code = {
        'forbidden': 403, 'registration_required': 403,
        'locked': 409, 'conflict': 409, 'not_found': 404, 'unavailable': 503,
    }.get(exc.code, 400)
    # Audit denied sensitive workflow attempts (authorization failures,
    # sequencing blocks, conflicts) so bypass attempts leave a trail.
    if request is not None and getattr(request, 'user', None) is not None \
            and getattr(request.user, 'is_authenticated', False) \
            and exc.code in ('forbidden', 'locked', 'conflict', 'panel_registration_required', 'registration_required'):
        log_audit(request.user, 'workflow.denied', summary=exc.message,
                  metadata={'code': exc.code, 'path': getattr(request, 'path', '')},
                  request=request)
    payload = {'error': exc.message, 'code': exc.code}
    if hasattr(exc, 'conflicts'):
        payload['conflicts'] = exc.conflicts
    return JsonResponse(payload, status=code)


def _normalize_proponents(value):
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


def _sync_proponents(app, proponents):
    app.proponents = proponents
    for index in range(1, 6):
        setattr(app, f'co_researcher{index}' if index > 1 else 'co_researcher', '')
    for index, item in enumerate(proponents):
        name = item.get('name', '')
        field = 'co_researcher' if index == 0 else f'co_researcher{index}'
        if index < 5:
            setattr(app, field, name)
        else:
            current = app.co_researcher4 or ''
            app.co_researcher4 = (current + '; ' + name).strip('; ')


def _apply_application_fields(app, data, actor=None):
    """Only the staff-managed roster may populate faculty fields."""
    nomination = nomination_for_application(app, approved_only=True)
    roster = app.faculty_roster or nomination_roster(nomination)
    if roster:
        return apply_application_data(app, data, roster, nomination)
    for field in APPLICATION_FIELDS:
        if field in data:
            setattr(app, field, data.get(field) or '')
    if 'proponents' in data:
        _sync_proponents(app, _normalize_proponents(data.get('proponents')))
    return app


class ApplicationListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        qs = ApplicationDefense.objects.select_related(
            'user', 'adviser', 'panel_chair', 'panel1', 'panel2', 'panel3',
        ).order_by('-created_at', '-applicationID')
        stage = (request.GET.get('stage') or '').strip()
        if stage:
            qs = qs.filter(defense_type=stage)
        scope = (request.GET.get('scope') or 'mine').strip()
        # Default-deny: unknown scopes fall back to the caller's own
        # visible applications instead of leaking every application.
        if scope == 'endorsements':
            faculty = get_faculty_profile(user)
            if not faculty or is_admin(user):
                return Response([])
            # Adviser queue: everything submitted on an application this
            # adviser owns (pending endorsement plus reviewed history).
            qs = adviser_applications(qs, faculty)
        elif scope == 'department':
            if not is_department_head(user):
                return _error('Department scope is restricted to Department Heads.', 403)
            qs = qs.filter(pk__in=[a.pk for a in qs if can_manage_department(user, a.department)])
        elif scope == 'all':
            if not can_administer_academics(user) and not is_department_head(user) and not is_dean(user):
                return _error('Not authorized to list all applications.', 403)
            if not is_admin(user):
                qs = qs.filter(pk__in=[a.pk for a in qs if dean_covers(user, a.department)
                                       or can_manage_department(user, a.department)])
        else:
            ids = [a.applicationID for a in qs if can_view_application(user, a)]
            qs = qs.filter(applicationID__in=ids)
        approval_queue = scope in ('endorsements', 'department', 'all') and not is_admin(user)
        if 'page' in request.GET:
            # Additive server-side pagination (only when requested, so
            # existing list-shaped clients are unaffected).
            try:
                page_size = min(max(int(request.GET.get('page_size') or 20), 1), 100)
                page = max(int(request.GET.get('page') or 1), 1)
            except (TypeError, ValueError):
                return _error('page and page_size must be integers.')
            total = qs.count()
            total_pages = max(1, -(-total // page_size))
            page = min(page, total_pages)
            start = (page - 1) * page_size
            return Response({
                'results': [serialize_application(a, user, include_history=False, approval_queue=approval_queue) for a in qs[start:start + page_size]],
                'count': total, 'page': page, 'page_size': page_size,
                'total_pages': total_pages,
            })
        rows = [serialize_application(a, user, include_history=False, approval_queue=approval_queue) for a in qs]
        if scope == 'endorsements':
            by_id = {row['application_id']: row for row in rows}
            for app in qs:
                by_id[app.pk]['student_email'] = app.user.email if app.user_id else ''
            records = DefenseApprovalRecord.objects.filter(
                application_id__in=by_id.keys(), actor=user, role='panel',
                action__in=('adviser_endorsed', 'adviser_returned'),
            ).order_by('-created_at', '-pk')
            for rec in records:
                row = by_id[rec.application_id]
                if rec.attempt == row['attempt'] and 'review_token' not in row and row['action'] != 'adviser_endorse':
                    row['review_token'] = review_token(user, f"{row['stage']}_defense", f'endorsement:{rec.pk}')
                by_id[rec.application_id].setdefault('my_reviews', []).append({
                    'decision': 'approved' if rec.action == 'adviser_endorsed' else 'revision_required',
                    'reason': rec.comments, 'attempt': rec.attempt, 'date': rec.created_at.isoformat(),
                })
        return Response(rows)

    @transaction.atomic
    def post(self, request):
        data = request.data
        stage = (data.get('stage') or data.get('defense_type') or 'concept').strip().lower()
        if stage not in ('concept', 'proposal', 'final'):
            return _error('stage must be concept, proposal or final.')
        from .workflow_services import ensure_student_registration_approved
        try:
            ensure_student_registration_approved(request.user)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        if not has_role(request.user, 'student'):
            return _error('Only students may create defense drafts.', 403)
        UserAccount.objects.select_for_update().get(pk=request.user.pk)
        title = (data.get('research_title') or '').strip()
        if data.get('nomination_id'):
            nomination = PanelApplication.objects.filter(user=request.user, status='approved',
                pk=data['nomination_id']).first() if str(data['nomination_id']).isdigit() else None
            if not nomination:
                return _error('An approved nomination for your group is required.', 403)
        else:
            nomination = latest_nomination(request.user, title, approved_only=True)
        defaults = defense_prefill(nomination, stage)
        title = title or defaults.get('research_title', '')
        app = ApplicationDefense(
            user=request.user, nomination=nomination, defense_type=stage, status='draft',
            department=(data.get('department') or '').strip(),
            research_title=title,
        )
        sync_nomination_approval_from_invitations(latest_nomination(request.user, title))
        gate = stage_gate(app)
        if not gate['satisfied']:
            return _error(gate['message'], 403, code='stage_gate', gate=gate)
        if not title:
            return _error('research_title is required.')

        # A submitted nomination seeds the first defense draft so panel
        # invitations can go out early. Reuse that draft when the student opens
        # the form instead of creating a duplicate row.
        group = Q(nomination=None, research_title__iexact=title)
        if nomination:
            group = Q(nomination=nomination) | Q(nomination=None, research_title__iexact=nomination.research_title)
        existing = ApplicationDefense.objects.select_for_update().filter(
            group, user=request.user, defense_type=stage,
        ).order_by('-applicationID').first()
        if existing is not None:
            if existing.status != 'draft':
                return _error('This defense has already been submitted. Open its existing record.', 409)
            app = existing
            if nomination and not app.nomination_id:
                app.nomination = nomination
            incoming = {
                key: value for key, value in data.items()
                if (normalize_proponents(value) if key == 'proponents' else str(value or '').strip())
            }
            _apply_application_fields(app, incoming, request.user)
        else:
            merged = dict(data)
            for key, value in defaults.items():
                current = merged.get(key)
                if key == 'proponents':
                    if not normalize_proponents(current):
                        merged[key] = value
                elif not str(current or '').strip():
                    merged[key] = value
            _apply_application_fields(app, merged, request.user)
        app.save()
        nomination = nomination_for_application(app, approved_only=True)
        if nomination:
            seed_assignments_from_roster(app, app.faculty_roster, request.user)
            app.group_members.add(*nomination.group_members.all())
        member_ids = data.get('group_member_ids') or []
        if isinstance(member_ids, (int, str)):
            member_ids = [member_ids]
        for member_id in member_ids:
            # Group membership is server-validated: only existing, active
            # student accounts may be added as research group members.
            target = UserAccount.objects.filter(userID=member_id, is_active=True).first()
            if not target or not has_role(target, 'student'):
                return _error('group_member_ids must reference existing active student accounts.', 400,
                              code='invalid')
            app.group_members.add(target)
        app.group_members.add(request.user)
        log_audit(request.user, 'application.created', target=app,
                  summary=f'Created {stage} defense application.',
                  metadata={'application_id': app.applicationID, 'stage': stage}, request=request)
        return Response(serialize_application(app, request.user), status=201)


class ApplicationDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def _get(self, application_id):
        return get_object_or_404(
            ApplicationDefense.objects.select_related(
                'user', 'adviser', 'panel_chair', 'panel1', 'panel2', 'panel3',
            ), applicationID=application_id,
        )

    def get(self, request, application_id):
        app = self._get(application_id)
        if not can_view_application(request.user, app):
            return _error('You do not have access to this application.', 403)
        return Response(serialize_application(app, request.user))

    @transaction.atomic
    def patch(self, request, application_id):
        app = get_object_or_404(ApplicationDefense.objects.select_for_update(), pk=application_id)
        if not can_edit_application(request.user, app):
            return _error('You may not edit this application in its current state.', 403)
        _apply_application_fields(app, request.data, request.user)
        app.save()
        log_audit(request.user, 'application.updated', target=app,
                  summary='Updated defense application details.', request=request)
        return Response(serialize_application(app, request.user))


class ApplicationSubmitView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, application_id):
        with transaction.atomic():
            app = get_object_or_404(
                ApplicationDefense.objects.select_for_update(), applicationID=application_id
            )
            if not can_submit_for_group(request.user, app):
                return _error('Only a member of the research group may submit this application.', 403,
                              code='forbidden')
            # A retry after a lost response must not create a second attempt.
            if app.status in ('submitted', 'pending', 'adviser_endorsed', 'panel_review', 'recommended', 'approved'):
                payload = serialize_application(app, request.user)
                payload['already_submitted'] = True
                return Response(payload)
            # Defense submission is downstream of Panel Nomination: never
            # let a draft created outside the gated create path bypass the
            # Adviser-approved academic registration requirement.
            try:
                ensure_student_registration_approved(request.user)
            except WorkflowError as exc:
                return _workflow_error_response(exc, request)
            # Older drafts may predate roster seeding.
            nomination = nomination_for_application(app, approved_only=True)
            if nomination and not active_assignments(app):
                app.nomination = nomination
                seed_assignments_from_roster(app, nomination_roster(nomination), request.user)
            reasons = submission_blockers(app)
            if reasons:
                return _error('Application is not ready to submit.', 409, code='panel_not_ready', reasons=reasons)
            from django.utils import timezone
            if nomination:
                app.nomination = nomination
                # Keep the roster snapshot captured when this application was
                # created. Later nomination edits must not rewrite a defense
                # form that has already been filled out.
                if not app.faculty_roster:
                    app.faculty_roster = nomination_roster(nomination)
            app.status = 'submitted'
            app.submitted_at = timezone.now()
            app.panel_locked = True
            app.decision_reason = ''
            app.save(update_fields=[
                'status', 'submitted_at', 'panel_locked', 'decision_reason',
                'nomination', 'faculty_roster',
            ])
        log_audit(request.user, 'application.submitted', target=app,
                  summary=f'Submitted {stage_of(app)} defense application.',
                  metadata={'attempt': app.current_attempt}, request=request)
        notify_adviser_review(app)
        return Response(serialize_application(app, request.user))


class ApplicationReviseView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if not can_submit_for_group(request.user, app) and not can_manage_department(request.user, app.department):
            return _error('Not authorized to revise this application.', 403)
        try:
            revise_application(app, request.user)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        if not active_assignments(app).exists():
            nomination = nomination_for_application(app, approved_only=True)
            if nomination:
                app.nomination = nomination
                app.save(update_fields=['nomination'])
            seed_assignments_from_roster(app, app.faculty_roster or nomination_roster(nomination), request.user)
        return Response(serialize_application(app, request.user))


def _nomination_visible(user, nomination):
    return is_group_member(user, nomination) or can_manage_department(
        user, nomination.department or user_department(user)
    ) or (get_faculty_profile(user) and is_nomination_adviser(user, nomination))


def _nomination_editable(user, nomination):
    return nomination.status in ('draft', 'rejected', 'revision_required') and _nomination_visible(
        user, nomination
    )


def _nomination_queue(nominations, user, role):
    rows = []
    for nomination in nominations:
        row = serialize_nomination(nomination, user, include_history=False)
        row['student_email'] = nomination.user.email if nomination.user_id else ''
        reviewer = getattr(nomination, role + '_approved_by_id')
        row['my_approval'] = reviewer == user.pk if reviewer else None
        rows.append(row)
    return with_review_history(rows, user, PanelApplication, 'nomination_id', f'nomination.{role}_')


class PanelRosterView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            return Response(roster_groups(request.user, request.GET.get('student_id')))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)

    def put(self, request):
        try:
            return Response(update_roster(request.user, request.data))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)


class PanelNominationListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = PanelApplication.objects.select_related('user').order_by('-created_at', '-panelID')
        scope = (request.GET.get('scope') or 'mine').strip()
        if scope == 'adviser':
            faculty = get_faculty_profile(request.user)
            if not faculty or is_admin(request.user):
                return Response([])
            nominations = adviser_nominations(qs, faculty)
            return Response(_nomination_queue(nominations, request.user, 'adviser'))
        if scope == 'mine':
            visible = [n for n in qs if _nomination_visible(request.user, n)]
            return Response([serialize_nomination(n, request.user, include_history=n.current_attempt > 1) for n in visible])
        if not (is_department_head(request.user) or is_admin(request.user)):
            return _error('Department scope is restricted to Department Heads.', 403)
        department = user_department(request.user)
        if is_department_head(request.user) and not is_admin(request.user):
            # Department labels may hold the canonical name, its code, or a
            # legacy program code (e.g. BSIT vs Information Technology).
            values = matching_department_values(department, list(Department.objects.all()))
            scope_filter = Q(pk__in=[])
            for value in values:
                scope_filter |= Q(department__iexact=value)
            qs = qs.filter(scope_filter)
        return Response(_nomination_queue(qs, request.user, 'department_head'))

    def post(self, request):
        # Panel Nomination creation is a student/team-leader action.
        try:
            from .workflow_services import ensure_student_registration_approved
            ensure_student_registration_approved(request.user)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        if not has_role(request.user, 'student'):
            return _error('Only student accounts may create a Panel Nomination.', 403, code='forbidden')
        data = dict(request.data or {})
        submit = bool(data.pop('submit', False))
        try:
            nomination, _ = save_nomination(request.user, data, submit=submit)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_nomination(nomination, request.user), status=201)


class PanelNominationDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def _load(self, nomination_id):
        return get_object_or_404(
            PanelApplication.objects.select_related('user'), panelID=nomination_id
        )

    def get(self, request, nomination_id):
        nomination = self._load(nomination_id)
        if not _nomination_visible(request.user, nomination):
            return _error('You do not have access to this nomination.', 403)
        return Response(serialize_nomination(nomination, request.user))

    def patch(self, request, nomination_id):
        nomination = self._load(nomination_id)
        if not _nomination_editable(request.user, nomination):
            return _error('This nomination can no longer be edited.', 403,
                          code='blocked', reasons=nomination_blockers(nomination))
        payload = dict(request.data or {})
        if 'faculty_roster' not in payload and not any(
            key in payload for key in ('adviser', 'panel_chair', 'panel1', 'panel2', 'panel3')
        ):
            payload['faculty_roster'] = nomination.faculty_roster
        if 'proponents' not in payload:
            payload['proponents'] = nomination.proponents
        submit = bool(payload.pop('submit', False))
        try:
            save_nomination(request.user, payload, nomination=nomination, submit=submit)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_nomination(nomination, request.user))


class PanelNominationSubmitView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, nomination_id):
        nomination = get_object_or_404(PanelApplication, panelID=nomination_id)
        if not is_group_member(request.user, nomination):
            return _error('Only a member of the research group may submit this nomination.', 403,
                          code='forbidden')
        if 'replacements' in request.data:
            return _error('Only your assigned adviser may select panel replacements.', 403)
        if nomination.status in ('submitted', 'pending', 'approved'):
            payload = serialize_nomination(nomination, request.user)
            payload['already_submitted'] = True
            return Response(payload)
        try:
            save_nomination(
                request.user, serialize_nomination(nomination, include_history=False),
                nomination=nomination, submit=True,
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_nomination(nomination, request.user))


class PanelNominationReviseView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, nomination_id):
        nomination = get_object_or_404(PanelApplication, panelID=nomination_id)
        if not (is_group_member(request.user, nomination) or can_manage_department(
            request.user, nomination.department or user_department(request.user)
        )):
            return _error('Not authorized to revise this nomination.', 403)
        try:
            revise_nomination(nomination, request.user)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_nomination(nomination, request.user))


def _monitor_details(row, registration, notes, nomination=None, defense=None, faculty=None):
    """Expose only the group and committee fields displayed in department monitoring."""
    research = defense or nomination
    lead = (defense and defense.lead_researcher) or (nomination and nomination.lead_researcher) or next(
        (p['name'] for p in registration if p.get('is_lead')), row['name'])
    numbers = {p['name'].strip().casefold(): p.get('student_number', '') for p in registration}
    proponents = (defense and defense.proponents) or (nomination and nomination.proponents)
    names = [p['name'] for p in normalize_proponents(proponents or registration)]
    if lead and lead not in names:
        names.insert(0, lead)
    row['members'] = [{'name': name, 'student_number': numbers.get(name.casefold(), ''),
                       'is_lead': name == lead} for name in names]
    row['notes'] = notes
    row['title'] = (defense and defense.research_title) or (nomination and nomination.research_title) or ''
    row['stage'] = 'Registration'
    if nomination:
        row['stage'] = STAGE_LABELS['panel_nomination']
    if defense and (not nomination or nomination.status == 'approved'):
        row['stage'] = STAGE_LABELS.get(stage_of(defense), 'Defense')
    roster = (defense and defense.faculty_roster) or (nomination and nomination.faculty_roster) or []
    entries = [(p['role'], p.get('name') or faculty.get(p.get('faculty_id')))
               for p in roster if isinstance(p, dict) and p.get('role')]
    entries = [(role, name) for role, name in entries if name]
    if research and not entries:
        entries = [(role, faculty[pk]) for role in ('adviser', 'panel_chair', 'panel1', 'panel2', 'panel3')
                   if (pk := getattr(research, f'{role}_id')) in faculty]
    positions = dict(entries)
    row['adviser'] = positions.get('adviser') or row['adviser']
    row['chair'] = positions.get('panel_chair', '')
    row['panel'] = [name for role, name in entries if role not in ('adviser', 'panel_chair')]
    return row


def _department_student_monitor(actor, groups=False):
    """Read-only registration summaries. Approval stays in the adviser's queue."""
    if not is_department_head(actor):
        return _error('Only Department Heads can monitor department registrations.', 403)
    department = user_department(actor)
    if not department:
        return Response([])
    departments = list(Department.objects.all())
    labels = matching_department_values(department, departments)
    labels.add(canonical_department_key(department, departments))
    labels = {value.lower() for value in labels if value}
    accounts = UserAccount.objects.filter(account_type='student').exclude(
        registration_status='draft',
    ).annotate(
        registered=Lower(Trim('registration_department')), home=Lower(Trim('department')),
    ).filter(
        Q(registered__in=labels) | Q(registered='', home__in=labels)
    ).select_related('registration_adviser')
    # Once approved, a public application is represented by its created account.
    applicants = PendingRegistration.objects.filter(
        kind='student', created_user__isnull=True,
    ).exclude(status='draft').annotate(
        home=Lower(Trim('department')),
    ).filter(home__in=labels).select_related('adviser')

    def summary(key, name, adviser, status, submitted_at):
        return {'key': key, 'name': name, 'adviser': adviser.name if adviser else '',
                'status': status, 'submitted_at': submitted_at.isoformat() if submitted_at else ''}

    if groups:
        def scoped(model):
            return model.objects.annotate(dept=Lower(Trim('department'))).filter(
                Q(dept__in=labels) | Q(dept='') | Q(dept__isnull=True)
            ).only('user_id', 'research_title', 'lead_researcher', 'proponents', 'faculty_roster',
                   'adviser_id', 'panel_chair_id', 'panel1_id', 'panel2_id', 'panel3_id', 'status',
                   *(['nomination_id', 'defense_type'] if model is ApplicationDefense else [])).order_by('-pk')

        faculty = dict(Faculty.objects.values_list('pk', 'name'))
        accounts = accounts.prefetch_related(
            'registration_proponents',
            Prefetch('panel_defenses', queryset=scoped(PanelApplication), to_attr='nominations'),
            Prefetch('application_defenses', queryset=scoped(ApplicationDefense), to_attr='defenses'),
        )
    rows = []
    for s in accounts:
        base = summary(f'student-{s.pk}', full_name(s), s.registration_adviser,
                       s.registration_status, s.registration_submitted_at)
        if not groups:
            rows.append(base)
            continue
        registration = [{'name': p.name, 'is_lead': p.is_lead, 'student_number': p.student_number}
                        for p in s.registration_proponents.all()]
        # One row per nomination, including any successive defense stages. Older
        # defenses without a nomination are grouped by their research title.
        projects = {n.pk: (n, None) for n in s.nominations}
        stages = {'concept': 1, 'proposal': 2, 'final': 3}
        by_title = {n.research_title.strip().casefold(): n.pk for n in s.nominations if n.research_title}
        for app in s.defenses:
            if app.nomination_id and app.nomination_id not in projects:
                continue
            title = (app.research_title or '').strip().casefold()
            key = app.nomination_id or by_title.get(title, title)
            nom, current = projects.get(key, (None, None))
            if not current or stages.get(stage_of(app), 0) > stages.get(stage_of(current), 0):
                projects[key] = (nom, app)
        for nom, app in projects.values() or [(None, None)]:
            row = base.copy()
            if nom or app:
                row['key'] += f'-nom-{nom.pk}' if nom else f'-app-{app.pk}'
            rows.append(_monitor_details(row, registration, s.registration_reason, nom, app, faculty))
    for s in applicants:
        row = summary(f'applicant-{s.pk}', s.full_name or full_name(s), s.adviser, s.status, s.submitted_at)
        rows.append(_monitor_details(row, s.proponents or [], s.decision_reason) if groups else row)
    return Response(sorted(rows, key=lambda row: row['submitted_at'], reverse=True))


class StudentRegistrationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        scope = (request.GET.get('scope') or '').strip()
        if scope == 'department':
            return _department_student_monitor(request.user, groups=request.GET.get('include') == 'groups')
        if scope == 'assigned':
            if not has_role(request.user, 'panel'):
                return _error('Only assigned advisers can access this queue.', 403)
            # Adviser queue: every registration submitted to this adviser
            # (pending review plus reviewed history). Accounts provisioned
            # from an approved pre-account application are represented by
            # that pending application record, so exclude them here to avoid
            # double-listing the same decision.
            faculty = get_faculty_profile(request.user)
            if not faculty or is_admin(request.user):
                return Response([])
            qs = assigned_registrations(faculty).order_by('-registration_submitted_at', '-userID')
            rows = [dict(serialize_student_registration(u),
                         my_review=u.registration_reviewed_by_id in (None, request.user.pk)) for u in qs]
            return Response(with_review_history(rows, request.user, UserAccount, 'user_id', 'registration.'))
        return Response(serialize_student_registration(request.user))

    def post(self, request):
        try:
            user = submit_student_registration(request.user, request.data)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_student_registration(user), status=201)


def _serialize_profile(user):
    return {
        'first_name': user.first_name or '',
        'last_name': user.last_name or '',
        'email': user.email or '',
        'department': getattr(user, 'department', '') or '',
        'account_type': get_account_type(user),
        'role': get_account_type(user),
        'is_active': bool(user.is_active),
        'has_signature': bool(getattr(user, 'signature', None)),
        'panel_registration_eligibility': panel_registration_eligibility(user),
    }


class ProfileView(APIView):
    """The signed-in user's own profile (all roles).

    Users can edit names and email. Only admins and deans can edit department.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(_serialize_profile(request.user))

    def patch(self, request):
        user = request.user
        changes = {}
        if 'department' in request.data:
            department = str(request.data.get('department') or '').strip()
            if department != (user.department or '').strip():
                if not (is_admin(user) or is_dean(user)):
                    return _error('Only an administrator or dean can change your department.', 403)
                if not department or not Department.objects.filter(name=department).exists():
                    return _error('Select a valid department.')
                changes['department'] = department
        if 'email' in request.data:
            email = EmailField(max_length=255).run_validation(request.data['email']).lower()
            if email != user.email.lower():
                if (UserAccount.objects.filter(email__iexact=email).exclude(pk=user.pk).exists()
                        or PendingRegistration.open_applications().filter(email__iexact=email).exists()):
                    return _error('This email address is unavailable.')
                changes['email'] = email
        for field in ('first_name', 'last_name'):
            if field in request.data:
                value = (request.data.get(field) or '').strip()
                if not value:
                    continue
                if getattr(user, field) != value:
                    changes[field] = value
        if changes:
            for field, value in changes.items():
                setattr(user, field, value)
            try:
                with transaction.atomic():
                    user.save(update_fields=list(changes))
                    log_audit(user, 'user.profile_updated', target=user,
                              summary='Updated own profile.',
                              metadata={'fields': sorted(changes)}, request=request)
            except IntegrityError:
                if 'email' in changes and UserAccount.objects.filter(email__iexact=changes['email']).exclude(pk=user.pk).exists():
                    return _error('This email address is unavailable.')
                raise
        return Response(_serialize_profile(user))


class ProfileSignatureView(APIView):
    """Centralized per-user signature: upload/replace and remove.

    Updating replaces only the profile signature used for *future*
    approvals; previously recorded approval signature files are
    independent snapshots and are never modified here.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request):
        from .workflow_services import validate_signature_image
        upload = request.FILES.get('signature')
        if not upload:
            return _error('Choose a signature image to upload.')
        try:
            detected, content = validate_signature_image(upload)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        except Exception as exc:  # validation errors surface as a clear 400
            return _error(str(exc))
        import uuid as _uuid
        from django.core.files.base import ContentFile as _ContentFile
        ext = '.jpg' if detected == 'jpeg' else f'.{detected}'
        name = f'user_{request.user.userID}_{_uuid.uuid4().hex[:12]}{ext}'
        request.user.signature.save(name, _ContentFile(content), save=True)
        log_audit(request.user, 'user.signature_updated', target=request.user,
                  summary='Updated own profile signature.', request=request)
        return Response(_serialize_profile(request.user))

    def delete(self, request):
        user = request.user
        if not getattr(user, 'signature', None):
            return _error('No signature is saved.', 404)
        user.signature.delete(save=False)
        user.signature = None
        user.save(update_fields=['signature'])
        log_audit(user, 'user.signature_removed', target=user,
                  summary='Removed own profile signature.', request=request)
        return Response(_serialize_profile(user))


class ProfileSignatureImageView(APIView):
    """Serve the signed-in user's own profile signature (never public media)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        signature = getattr(request.user, 'signature', None)
        if not signature:
            raise Http404('No signature on file.')
        return FileResponse(
            signature.open('rb'),
            content_type=_signature_content_type(signature.name),
            filename=os.path.basename(signature.name),
        )


class StudentRegistrationReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, user_id):
        target = get_object_or_404(UserAccount, userID=user_id)
        decision = (request.data.get('decision') or request.data.get('status') or '').strip().lower()
        reason = request.data.get('reason') or request.data.get('comments') or ''
        try:
            user = review_student_registration(target, request.user, decision, reason)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_student_registration(user))


class PanelRegistrationView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def get(self, request):
        if (request.GET.get('scope') or '').strip() == 'department':
            # Department Head queue, scoped to the head's department.
            # Admin may monitor the queue but cannot decide registrations.
            if not (is_department_head(request.user) or is_admin(request.user)):
                return _error('Department scope is restricted to Department Heads.', 403)
            qs = PanelRegistration.objects.select_related('user').order_by('-updated_at', '-registrationID')
            if is_department_head(request.user) and not is_admin(request.user):
                values = matching_department_values(user_department(request.user), list(Department.objects.all()))
                qs = qs.filter(department__in=values)
            return Response([serialize_panel_registration(r) for r in qs])
        reg = PanelRegistration.objects.filter(user=request.user).first()
        return Response(serialize_panel_registration(reg))

    def post(self, request):
        try:
            reg = submit_panel_registration(request.user, request.data, request.FILES.get('signature'))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_panel_registration(reg), status=201)


class PanelRegistrationSignatureView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, registration_id):
        reg = get_object_or_404(PanelRegistration, registrationID=registration_id)
        if not reg.signature:
            raise Http404('No signature on file.')
        if not (
            reg.user_id == request.user.userID
            or is_admin(request.user)
            or can_manage_department(request.user, reg.department)
        ):
            return _error('You do not have access to this signature.', 403)
        from django.http import FileResponse as _FileResponse
        return _FileResponse(
            reg.signature.open('rb'),
            content_type=_signature_content_type(reg.signature.name),
            filename=os.path.basename(reg.signature.name),
        )


class PanelRegistrationReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, registration_id):
        reg = get_object_or_404(PanelRegistration, registrationID=registration_id)
        decision = (request.data.get('decision') or request.data.get('status') or '').strip().lower()
        reason = request.data.get('reason') or request.data.get('comments') or ''
        try:
            reg = review_panel_registration(reg, request.user, decision, reason)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_panel_registration(reg))


class PanelRegistrationReconciliationView(APIView):
    """Admin-only reconciliation of legacy Admin-created panel accounts.

    GET returns the dry-run report; POST with ``apply`` creates only the
    registrations backed by reliable audit evidence. Never an academic
    approval and never available to Department Heads.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not is_admin(request.user):
            return _error('Only an Admin may reconcile panel registrations.', 403)
        return Response(reconcile_admin_created_panel_registrations(actor=request.user, apply=False))

    def post(self, request):
        if not is_admin(request.user):
            return _error('Only an Admin may reconcile panel registrations.', 403)
        apply = bool(request.data.get('apply'))
        user_ids = request.data.get('user_ids')
        if user_ids is not None and not isinstance(user_ids, list):
            return _error('user_ids must be a list of account IDs.')
        try:
            report = reconcile_admin_created_panel_registrations(
                actor=request.user, apply=apply, user_ids=user_ids,
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(report)


class AdviserNominationReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, nomination_id):
        nomination = get_object_or_404(PanelApplication, panelID=nomination_id)
        decision = (request.data.get('decision') or request.data.get('status') or '').strip().lower()
        comments = request.data.get('comments') or request.data.get('reason') or ''
        try:
            nomination = adviser_review_nomination(nomination, request.user, decision, comments,
                                                  attempt=request.data.get('attempt'),
                                                  signature_consent=request.data.get('signature_consent'))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_nomination(nomination, request.user))


class DepartmentHeadNominationReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, nomination_id):
        nomination = get_object_or_404(PanelApplication, panelID=nomination_id)
        decision = (request.data.get('decision') or request.data.get('status') or '').strip().lower()
        comments = request.data.get('comments') or request.data.get('reason') or ''
        try:
            nomination = department_head_review_nomination(nomination, request.user, decision, comments,
                                                          attempt=request.data.get('attempt'),
                                                          signature_consent=request.data.get('signature_consent'))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_nomination(nomination, request.user))


class ApplicationReminderView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, pk=application_id)
        if not can_manage_department(request.user, app.department):
            return _error('A Department Head in this department is required.', 403)
        try:
            remind_application_adviser(app, request.user, request.data.get('attempt'))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response({'message': 'Reminder sent to the assigned adviser.'})


class ApplicationAdviserEndorseView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser,)

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        endorsed = str(request.data.get('endorsed', 'true')).lower() not in ('false', '0', 'no')
        comments = request.data.get('comments') or request.data.get('reason') or ''
        try:
            app = adviser_endorse_application(
                app, request.user, endorsed=endorsed, comments=comments,
                attempt=request.data.get('attempt'),
                signature_file=request.FILES.get('signature'),
                schedule=request.data,
                signature_consent=request.data.get('signature_consent'),
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_application(app, request.user))


class ApplicationDHRecommendView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser,)

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        approved = str(request.data.get('approved', 'true')).lower() not in ('false', '0', 'no')
        comments = request.data.get('comments') or request.data.get('reason') or ''
        try:
            app = department_head_recommend_application(
                app, request.user, approved=approved, comments=comments,
                attempt=request.data.get('attempt'),
                signature_file=request.FILES.get('signature'),
                signature_consent=request.data.get('signature_consent'),
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_application(app, request.user))


class ApplicationDeanFinalApproveView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        approved = str(request.data.get('approved', 'true')).lower() not in ('false', '0', 'no')
        comments = request.data.get('comments') or request.data.get('reason') or ''
        try:
            app = dean_final_approve_application(app, request.user, approved=approved, comments=comments,
                                                signature_file=request.FILES.get('signature'), attempt=request.data.get('attempt'),
                                                signature_consent=request.data.get('signature_consent'))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_application(app, request.user))


class AdminInterventionView(APIView):
    """Audited Admin intervention. Never substitutes for academic approval:
    workflow status is unchanged and the reason is mandatory."""
    permission_classes = [IsAuthenticated]

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        reason = request.data.get('reason') or request.data.get('comments') or ''
        try:
            record = admin_intervention(app, request.user, reason=reason)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response({
            'message': 'Administrative intervention recorded. Academic approval status is unchanged.',
            'record_id': record.recordID,
            'application': serialize_application(app, request.user),
        }, status=201)


class PanelAssignmentView(APIView):
    permission_classes = [IsAuthenticated]

    def _load(self, application_id):
        return get_object_or_404(ApplicationDefense, applicationID=application_id)

    def get(self, request, application_id):
        app = self._load(application_id)
        if not can_view_application(request.user, app):
            return _error('You do not have access to this application.', 403)
        data = serialize_application(app, request.user)
        return Response({
            'application_id': app.applicationID,
            'panel': data['panel'],
            'panel_history': data['panel_history'],
            'panel_locked': app.panel_locked,
            'panel_readiness': data['panel_readiness'],
            'permissions': data['permissions'],
        })

    def post(self, request, application_id):
        app = self._load(application_id)
        if not can_assign_panels(request.user, app):
            return _error('Only the assigned adviser may assign panelists on an editable defense.', 403)
        faculty_id = request.data.get('faculty_id') or request.data.get('panelist_id')
        faculty = Faculty.objects.filter(facultyID=faculty_id).first()
        if not faculty:
            return _error('A valid faculty member is required.')
        position = request.data.get('position') or 'extra'
        replace_id = request.data.get('replace_assignment_id') or None
        try:
            assignment = assign_panelist(
                app, faculty, position, request.user,
                replace_assignment=replace_id, reason=request.data.get('reason') or '',
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        data = serialize_application(app, request.user)
        return Response({'assignment': serialize_assignment(assignment), **data}, status=201)


class PanelAssignmentRemoveView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, application_id, assignment_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if reassignment_role(request.user, app) != 'adviser':
            return _error('Only the assigned adviser may remove panelists.', 403)
        try:
            remove_panelist(
                app, assignment_id, request.user, correction=False,
                reason=(request.data or {}).get('reason') or '',
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_application(app, request.user))


class PanelAssignmentReplaceView(APIView):
    """Audited, reason-required reassignment of one application assignment.

    Department heads may transfer supervision. Only the assigned adviser
    may replace the chair or members.
    Research-group students instead record a reassignment request
    (notifications + audit) without changing the assignment.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, application_id, assignment_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if not can_view_application(request.user, app):
            return _error('You do not have access to this application.', 403)
        faculty_id = request.data.get('faculty_id') or request.data.get('panelist_id')
        faculty = Faculty.objects.filter(facultyID=faculty_id).select_related('user').first()
        if not faculty:
            return _error('A valid faculty member is required.')
        reason = (request.data.get('reason') or '').strip()
        old = PanelAssignment.objects.filter(
            assignmentID=assignment_id, application=app,
            attempt=app.current_attempt, is_active=True,
        ).select_related('panelist').first()
        if not old:
            return _error('The assignment to replace was not found.', 404)
        try:
            if reassignment_role(request.user, app, old):
                assignment = replace_assignment(app, assignment_id, faculty, request.user, reason=reason)
                return Response({
                    'requested': False,
                    'assignment': serialize_assignment(assignment),
                    'application': serialize_application(app, request.user),
                }, status=201)
            if is_group_member(request.user, app):
                request_assignment_change(app, old, request.user, faculty, reason=reason)
                return Response({
                    'requested': True,
                    'assignment': serialize_assignment(old),
                    'application': serialize_application(app, request.user),
                })
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return _error(
            'Only the assigned adviser may replace panelists. Adviser transfers require the department head.',
            403, code='forbidden',
        )


class PanelNominationReplaceView(APIView):
    """Audited, reason-required replacement of a nomination roster entry."""
    permission_classes = [IsAuthenticated]

    def post(self, request, nomination_id):
        nomination = get_object_or_404(
            PanelApplication.objects.select_related('user'), panelID=nomination_id,
        )
        if not (
            _nomination_visible(request.user, nomination)
            or has_role(request.user, 'dean')
            or can_manage_department(request.user, nomination.department or user_department(request.user))
        ):
            return _error('You do not have access to this nomination.', 403)
        role_position = (
            request.data.get('role') or request.data.get('position') or ''
        ).strip()
        faculty_id = request.data.get('faculty_id') or request.data.get('panelist_id')
        faculty = Faculty.objects.filter(facultyID=faculty_id).select_related('user').first()
        if not faculty:
            return _error('A valid faculty member is required.')
        if not role_position:
            return _error('A roster role is required.')
        try:
            assignment, requested = replace_nomination_assignment(
                nomination, role_position, faculty, request.user,
                reason=(request.data.get('reason') or '').strip(),
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response({
            'requested': requested,
            'assignment': serialize_assignment(assignment) if assignment else None,
            'nomination': serialize_nomination(nomination, request.user),
        }, status=200 if requested else 201)


class PanelCorrectionUnlockView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if not can_assign_panels(request.user, app):
            return _error('Only the assigned adviser may correct an editable panel.', 403)
        try:
            unlock_panel_for_correction(app, request.user)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_application(app, request.user))


class PanelInvitationListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        include_history = str(
            request.GET.get('include_history') or request.GET.get('history') or ''
        ).strip().lower() in ('1', 'true', 'yes')
        qs = open_invitations(request.user)
        snapshots = {}
        if include_history:
            qs = qs | panel_invitations(request.user).filter(response__in=('accepted', 'declined'))
            snapshots = {
                data.get('assignment_id'): data['invitation']
                for data in AuditLog.objects.filter(
                    actor=request.user, action='application.panel_response',
                ).values_list('metadata', flat=True) if 'invitation' in data
            }
        qs = qs.select_related(
            'application__nomination', 'application__user', 'application__adviser',
            'panelist', 'panelist__user',
        ).order_by('-attempt', '-updated_at', '-assignmentID')
        eligibility = panel_registration_eligibility(request.user)
        result = []
        seen = set()
        for assignment in qs.distinct():
            app = assignment.application
            is_pending = assignment.response == 'pending'
            # A carried-forward acceptance retains the original response time.
            if assignment.responded_at:
                key = (app.pk, assignment.position, assignment.response, assignment.responded_at)
                if key in seen:
                    continue
                seen.add(key)
            can_respond = bool(
                is_pending and assignment.is_active and app.status != 'approved'
            )
            nomination = assignment.source == 'nomination'
            queue = 'panel_nominations' if nomination else f'{stage_of(app)}_defense'
            response_key = f'invite:{app.pk}:{assignment.position}:{assignment.responded_at or assignment.pk}'
            result.append({
                **serialize_assignment(assignment),
                'review_token': None if is_pending else review_token(request.user, queue, response_key),
                'nomination_id': app.nomination_id if nomination else None,
                'nomination_status': (
                    app.nomination.status if app.nomination_id and nomination
                    and assignment.is_active and assignment.attempt == app.current_attempt else None
                ),
                'can_respond': can_respond,
                'can_accept': bool(can_respond and eligibility['eligible']),
                'can_decline': can_respond,
                'panel_eligibility': eligibility,
                'registration_approved': bool(eligibility['eligible']),
                'is_history': not is_pending,
                'previous_attempt': not assignment.is_active or assignment.attempt != app.current_attempt,
                'created_at': assignment.created_at.isoformat() if assignment.created_at else None,
                'application': {
                    'application_id': app.applicationID,
                    'stage': stage_of(app),
                    'stage_label': STAGE_LABELS.get(stage_of(app), stage_of(app)),
                    'attempt': assignment.attempt,
                    **({
                        'research_title': app.research_title,
                        'lead_researcher': app.lead_researcher,
                        'student_email': app.user.email if app.user_id else '',
                        'proponents': app.proponents or [],
                        'department': app.department,
                        'adviser_name': app.adviser.name if app.adviser else '',
                        'status': app.status,
                        'submitted_at': app.submitted_at.isoformat() if app.submitted_at else None,
                    } if assignment.is_active and assignment.attempt == app.current_attempt else {
                        # A former invitee has no access to the new attempt.
                        'research_title': 'Previous panel invitation', 'lead_researcher': '',
                        'department': '', 'status': '', **snapshots.get(assignment.pk, {}),
                    }),
                },
            })
        return Response(result)


class PanelAssignmentRespondView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, assignment_id):
        assignment = get_object_or_404(PanelAssignment, assignmentID=assignment_id)
        decision = (request.data.get('decision') or request.data.get('response') or '').strip().lower()
        if decision not in ('accept', 'decline', 'accepted', 'declined'):
            return _error('decision must be accept or decline.')
        try:
            respond_to_assignment(
                assignment, request.user,
                accept=decision in ('accept', 'accepted'),
                reason=request.data.get('reason') or '',
                signature_consent=request.data.get('signature_consent'),
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response({
            'assignment': serialize_assignment(assignment),
            'application': serialize_application(assignment.application, request.user),
        })


class ReviewVisibilityView(APIView):
    """Keep personal archive/delete markers separate from pre-redesign clear keys."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rows = ReviewQueueClear.objects.filter(user=request.user).filter(
            Q(item_key__startswith='archive:') | Q(item_key__startswith='delete:')
        ).values_list('item_key', flat=True)
        return Response({key.split(':', 1)[1]: key.split(':', 1)[0] for key in rows})

    @transaction.atomic
    def post(self, request):
        token, action = request.data.get('token'), request.data.get('action')
        if not isinstance(token, str) or len(token) > 245 or action not in ('archive', 'delete', 'restore'):
            return _error('Invalid review preference.')
        try:
            value = signing.Signer(salt=f'reviews:{request.user.pk}').unsign(token)
        except signing.BadSignature:
            return _error('This decision is not in your review queue.', 403)
        queue = value.split(':', 1)[0]
        rows = ReviewQueueClear.objects.filter(user=request.user, queue=queue)
        rows.filter(item_key=f'archive:{token}').delete()
        if action != 'restore':
            ReviewQueueClear.objects.get_or_create(user=request.user, queue=queue, item_key=f'{action}:{token}')
        return self.get(request)


class ReviewDocumentView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, kind, pk, attempt):
        if kind == 'nomination':
            item = get_object_or_404(PanelApplication, pk=pk)
            allowed = _nomination_visible(request.user, item)
            document = item.pdf_file or item.docx_file
        elif kind == 'application':
            return ApplicationFormView().get(request, pk, attempt=attempt)
        else:
            raise Http404
        if not allowed or item.current_attempt != attempt or not document:
            raise Http404
        ext = os.path.splitext(document.name)[1].lower()
        if ext not in ('.docx', '.pdf') or not document.storage.exists(document.name):
            raise Http404
        if ext == '.docx' and request.GET.get('preview'):
            from docx import Document
            from zipfile import BadZipFile
            try:
                with document.open('rb') as source:
                    doc = Document(source)
                    lines = [p.text for p in doc.paragraphs]
                    for table in doc.tables:
                        for row in table.rows:
                            lines.append(' · '.join(dict.fromkeys(c.text for c in row.cells if c.text)))
                response = Response({'text': '\n'.join(line for line in lines if line.strip())})
            except (BadZipFile, ValueError, KeyError):
                return _error('This document cannot be previewed.', 422)
        else:
            response = FileResponse(document.open('rb'), as_attachment=ext == '.docx',
                                    filename=f'{kind}-{pk}{ext}')
        response['Cache-Control'] = 'private, no-store'
        return response


class FacultyWorkloadView(APIView):
    """Directory summary and read-only drill-downs share one visibility policy."""
    permission_classes = [IsAuthenticated]

    def get(self, request, faculty_id=None, group_id=None):
        from .faculty_directory import directory
        try:
            return Response(directory(request.user, request.GET, faculty_id, group_id))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)


class ReviewQueueCountsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(review_counts(request.user))



class ApplicationSignatureView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        try:
            approval = attach_signature(app, request.user, request.FILES.get('signature'), signature_consent=request.data.get('signature_consent'))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response({
            'message': 'Signature attached to your approval for this application.',
            'approval': {
                'approval_id': approval.approvalID,
                'has_signature': bool(approval.signature),
                'status': approval.status,
            },
        }, status=201)


class PanelApprovalSignatureView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, approval_id):
        approval = get_object_or_404(PanelApproval, approvalID=approval_id)
        if not approval.signature:
            raise Http404('No signature attached.')
        if not can_view_application(request.user, approval.application):
            return _error('You do not have access to this signature.', 403)
        return FileResponse(
            approval.signature.open('rb'),
            content_type=_signature_content_type(approval.signature.name),
            filename=os.path.basename(approval.signature.name),
        )


class ApplicationDecisionView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request, application_id, decision):
        app = get_object_or_404(
            ApplicationDefense.objects.select_related('user'), applicationID=application_id,
        )
        if decision not in ('approve', 'reject', 'revision'):
            return _error('Unsupported decision.', 404)
        status = {'approve': 'approved', 'reject': 'rejected', 'revision': 'revision_required'}[decision]
        try:
            # Centralized service enforces chain (endorsement -> panel review -> DH rec -> Dean final).
            approval, updated = record_panel_decision(
                app, request.user, status,
                attempt=request.data.get('attempt'),
                comments=request.data.get('comments') or '',
                reason=request.data.get('reason') or '',
                file_obj=request.FILES.get('signature'),
                signature_consent=request.data.get('signature_consent'),
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        # Never expose a final-approved app from panel decision path; service also prevents it.
        if updated.status == 'approved' and not updated.dean_approved_at:
            return _error('Final approval requires Dean action.', 403, code='forbidden')
        return Response({
            'message': f'Application {status}.',
            'approval': {
                'approval_id': approval.approvalID,
                'status': approval.status,
                'has_signature': bool(approval.signature),
            },
            'application': serialize_application(updated, request.user),
        })


def _signature_content_type(name):
    ext = os.path.splitext(name or '')[1].lower()
    return {
        '.png': 'image/png',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.gif': 'image/gif',
        '.webp': 'image/webp',
    }.get(ext, 'application/octet-stream')


def _serve_signature_file(file_field):
    return FileResponse(
        file_field.open('rb'),
        content_type=_signature_content_type(file_field.name),
        filename=os.path.basename(file_field.name),
    )


class FinalApprovalSignatureView(APIView):
    """Dean final-approval signature for an application.

    Protected: only users who may view the application (research group,
    assigned panel/adviser, Department Head of the department, Dean, or
    academic administrators) can retrieve it. Never served as a public
    media URL.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if not can_view_application(request.user, app):
            return _error('You do not have access to this signature.', 403)
        if not app.final_approval_signature:
            raise Http404('No final approval signature on file.')
        return _serve_signature_file(app.final_approval_signature)


class ApprovalRecordSignatureView(APIView):
    """Signature attached to a DefenseApprovalRecord (adviser endorsement,
    Department Head recommendation, or Dean final approval/return)."""
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id, record_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if not can_view_application(request.user, app):
            return _error('You do not have access to this signature.', 403)
        record = get_object_or_404(
            DefenseApprovalRecord, recordID=record_id, application=app,
        )
        if not record.signature:
            raise Http404('No signature attached to this approval record.')
        return _serve_signature_file(record.signature)


class ApplicationFormView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id, attempt=None):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if attempt is not None and app.current_attempt != attempt:
            raise Http404
        if not can_view_application(request.user, app):
            return _error('You do not have access to this signed form.', 403)
        schedule = current_attempt_active_schedule(app)
        ready, reason = signed_download_gate(app)
        if not ready:
            return JsonResponse({'error': reason, 'code': 'locked'}, status=409)
        try:
            path, count = render_signed_form(app)
            path = convert_defense_pdf(path)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        app.refresh_from_db()
        if (not schedule or schedule != current_attempt_active_schedule(app)
                or not can_view_application(request.user, app) or not signed_download_gate(app)[0]):
            return _error('The defense changed during PDF export. Refresh and try again.', 409)
        if not log_audit(request.user, 'schedule.pdf_issued', target=schedule,
                         metadata={'file': os.path.basename(path), 'application_id': app.pk}):
            return _error('Could not record PDF issuance.', 503)
        response = FileResponse(open(path, 'rb'), content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="defense_{app.pk}_{schedule.pk}.pdf"'
        response['X-Signature-Count'] = str(count)
        response['Cache-Control'] = 'no-store'
        return response


class ApplicationScheduleView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if not can_view_application(request.user, app):
            return _error('You do not have access to this schedule.', 403)
        schedule = current_attempt_active_schedule(app)
        if not schedule:
            return Response(None)
        conflicts = find_schedule_conflicts(
            app, schedule.defense_date, schedule.start_time, schedule.end_time,
            exclude_schedule_id=schedule.scheduleID, venue=schedule.venue_or_link,
        ) if schedule.status == 'confirmed' else []
        payload = serialize_schedule(schedule, conflicts)
        history = current_attempt_schedules(app, include_inactive=True)
        payload['history'] = [
            serialize_schedule(row) for row in sorted(
                history, key=lambda item: item.scheduleID, reverse=True,
            )
        ]
        return Response(payload)

    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, pk=application_id)
        if not _can_act_as_adviser_for_app(request.user, app) or not request.data.get('check_only'):
            return _error('Only the assigned adviser can schedule during endorsement or reschedule.', 403)
        try:
            day, start, end, venue = validate_schedule_fields(request.data)
            conflicts = find_schedule_conflicts(app, day, start, end, venue=venue)
            return Response({'conflicts': [c['conflict_identifier'] for c in conflicts]})
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)


class ApplicationRescheduleView(APIView):
    """Assigned Adviser-only reschedule of an endorsed defense."""
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser,)

    @transaction.atomic
    def post(self, request, application_id):
        app = get_object_or_404(ApplicationDefense.objects.select_for_update(), applicationID=application_id)
        try:
            schedule, _conflicts = reschedule_schedule(app, request.user, request.data)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        payload = serialize_schedule(schedule)
        payload['message'] = 'Defense schedule rescheduled successfully.'
        return Response(payload, status=200)

    def get(self, request, application_id):
        app = get_object_or_404(ApplicationDefense, applicationID=application_id)
        if not can_view_application(request.user, app):
            return _error('You do not have access to this schedule history.', 403)
        history = list(current_attempt_schedules(app, include_inactive=True))
        return Response([
            serialize_schedule(row) for row in sorted(
                history, key=lambda item: item.scheduleID, reverse=True,
            )
        ])


class ScheduleConfirmView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, schedule_id):
        schedule = get_object_or_404(DefenseSchedule.objects.select_for_update(), pk=schedule_id, is_active=True)
        app = schedule.application
        if (str(request.data.get('authorize_reissue')).lower() != 'true' or not dean_covers(request.user, app.department)
                or app.dean_approved_by_id != request.user.pk or app.status != 'approved'
                or schedule != current_attempt_active_schedule(app)
                or not revision_needs_authorization(app, schedule)):
            return _error('Only the approving Dean may authorize a revised signed PDF.', 403)
        if not log_audit(request.user, 'schedule.reissue_authorized', target=schedule):
            return _error('Authorization could not be recorded.', 409)
        try:
            publish_schedule(app)
        except WorkflowError as exc:
            transaction.set_rollback(True)
            return _workflow_error_response(exc, request)
        return Response(serialize_schedule(schedule))


class MyGroupsView(APIView):
    """Groups I advise vs groups where I am an accepted panelist.

    Optional additive pagination/search (``q``, ``stage``,
    ``advising_page``, ``panelist_page``, ``page_size``); each list is
    paginated independently and reports its own totals.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .workflow_services import my_groups_for_user
        groups = my_groups_for_user(request.user)
        query = (request.GET.get('q') or '').strip().casefold()
        stage = (request.GET.get('stage') or '').strip().lower()

        def filtered(items):
            result = items
            if stage:
                result = [item for item in result if item.get('stage') == stage]
            if query:
                def matches(item):
                    haystacks = [
                        item.get('research_title') or '',
                        item.get('lead_researcher') or '',
                        item.get('department') or '',
                        ' '.join(item.get('group_members') or []),
                    ]
                    return any(query in value.casefold() for value in haystacks)
                result = [item for item in result if matches(item)]
            return result

        def paginate(key, page_param):
            items = filtered(groups[key])
            try:
                page_size = min(max(int(request.GET.get('page_size') or 10), 1), 50)
            except (TypeError, ValueError):
                page_size = 10
            try:
                page = max(int(request.GET.get(page_param) or 1), 1)
            except (TypeError, ValueError):
                page = 1
            total = len(items)
            total_pages = max(1, -(-total // page_size))
            page = min(page, total_pages)
            start = (page - 1) * page_size
            return {
                'results': items[start:start + page_size],
                'total': total, 'page': page,
                'page_size': page_size, 'total_pages': total_pages,
            }

        return Response({
            'advising': paginate('advising', 'advising_page'),
            'panelist': paginate('panelist', 'panelist_page'),
        })


class PanelStudentsView(APIView):
    """Assigned students/research groups for the signed-in panel member.

    Server-side search, filtering, sorting, and pagination. Only groups
    where the caller is the adviser of record or an accepted panelist are
    returned (see list_panel_students).
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            return Response(list_panel_students(request.user, request.GET))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)


class PanelStudentDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, application_id):
        from .panel_rosters import update_proponents
        try:
            update_proponents(request.user, application_id, request.data)
            return Response(status=204)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)

    def get(self, request, application_id):
        try:
            return Response(get_panel_student_detail(request.user, application_id))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)


class PanelAssignmentsView(APIView):
    """Panel assignments belonging to the signed-in faculty member."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            return Response(list_panel_assignments(request.user, request.GET))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)


class PanelEvaluationsView(APIView):
    """Pending evaluations (?tab=pending) and completed records (?tab=completed)."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            return Response(list_panel_evaluations(request.user, request.GET))
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)


class StaffCalendarView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from datetime import date
        try:
            start, end = (date.fromisoformat(request.GET[key]) if key in request.GET else None
                          for key in ('from', 'to'))
        except ValueError:
            return _error('Use YYYY-MM-DD dates.', 400)
        rows = staff_calendar(request.user, request.GET.get('scope', 'all'), start, end)
        if rows is None:
            return _error('Calendar access denied.', 403)
        return Response(rows)


class PanelScheduleView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not (has_role(request.user, 'panel') or can_administer_academics(request.user)):
            return _error('Faculty access required.', 403)
        schedules = panelist_schedules(request.user)
        # Optional additive filters; default response shape is unchanged.
        status = (request.GET.get('status') or '').strip().lower()
        if status:
            schedules = [s for s in schedules if (s.get('status') or '').lower() == status]
        date_from = (request.GET.get('from') or request.GET.get('date_from') or '').strip()
        date_to = (request.GET.get('to') or request.GET.get('date_to') or '').strip()
        if date_from and len(date_from) == 10:
            schedules = [s for s in schedules if (s.get('date') or '') >= date_from]
        if date_to and len(date_to) == 10:
            schedules = [s for s in schedules if (s.get('date') or '') <= date_to]
        query = (request.GET.get('q') or '').strip().casefold()
        if query:
            def matches(schedule):
                haystacks = [
                    schedule.get('research_title') or '',
                    schedule.get('lead_researcher') or '',
                    schedule.get('group') or '',
                    schedule.get('department') or '',
                    schedule.get('adviser') or '',
                    ' '.join(schedule.get('panelists') or []),
                ]
                return any(query in value.casefold() for value in haystacks)
            schedules = [s for s in schedules if matches(s)]
        return Response(schedules)


def _serialize_notification(notification):
    return {
        'notification_id': notification.notificationID,
        'category': notification.category,
        'title': notification.title,
        'message': notification.message,
        'link': notification.link,
        'metadata': notification.metadata,
        'is_read': notification.is_read,
        'created_at': notification.created_at.isoformat() if notification.created_at else None,
    }


def _visible_notifications(user):
    return user.notifications.filter(is_dismissed=False)


class NotificationListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = _visible_notifications(request.user)
        # Opt-in pagination (used by the dedicated notifications page);
        # without ?page= the legacy plain-list shape is preserved.
        if 'page' in request.GET or 'page_size' in request.GET:
            status = (request.GET.get('status') or '').strip().lower()
            if status == 'unread':
                qs = qs.filter(is_read=False)
            elif status == 'read':
                qs = qs.filter(is_read=True)
            category = (request.GET.get('category') or '').strip()
            if category:
                qs = qs.filter(category=category)
            items, meta = paginate_queryset(
                qs, request.GET.get('page'), request.GET.get('page_size'),
                default_size=20, max_size=50,
            )
            return Response({
                **meta,
                'results': [_serialize_notification(n) for n in items],
                'unread_count': _visible_notifications(request.user).filter(is_read=False).count(),
            })
        return Response([_serialize_notification(n) for n in qs[:100]])


class NotificationReadAllView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        updated = _visible_notifications(request.user).filter(is_read=False).update(is_read=True)
        return Response({'message': 'All notifications marked as read.', 'updated': updated})


class NotificationReadView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, notification_id):
        notification = get_object_or_404(Notification, notificationID=notification_id,
                                         recipient=request.user, is_dismissed=False)
        notification.is_read = True
        notification.save(update_fields=['is_read'])
        return Response({'message': 'Notification marked as read.'})


class NotificationDismissView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, notification_id):
        notification = get_object_or_404(Notification, notificationID=notification_id,
                                         recipient=request.user, is_dismissed=False)
        notification.is_dismissed = True
        notification.dismissed_at = timezone.now()
        # Dismissed notifications are removed from the active list; mark read to keep counts clean.
        notification.is_read = True
        notification.save(update_fields=['is_dismissed', 'dismissed_at', 'is_read'])
        return Response({'message': 'Notification dismissed.'})


class NotificationClearAllView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        now = timezone.now()
        updated = _visible_notifications(request.user).update(
            is_dismissed=True, dismissed_at=now, is_read=True
        )
        return Response({'message': 'Notifications cleared.', 'updated': updated})


class DepartmentListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response([{
            'department_id': d.departmentID, 'name': d.name, 'code': d.code,
        } for d in Department.objects.all()])

    def post(self, request):
        if not is_admin(request.user):
            return _error('Only an Admin may manage departments.', 403)
        name = (request.data.get('name') or '').strip()
        if not name:
            return _error('name is required.')
        if Department.objects.filter(name__iexact=name).exists():
            return _error('A department with that name already exists.')
        obj = Department.objects.create(name=name, code=(request.data.get('code') or '').strip())
        log_audit(request.user, 'department.create', target=obj,
                  summary=f'Created department {name}.', request=request)
        return Response({'department_id': obj.departmentID, 'name': obj.name, 'code': obj.code}, status=201)


class DepartmentDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, department_id):
        if not is_admin(request.user):
            return _error('Only an Admin may manage departments.', 403)
        obj = get_object_or_404(Department, departmentID=department_id)
        if 'name' in request.data:
            obj.name = (request.data.get('name') or '').strip() or obj.name
        if 'code' in request.data:
            obj.code = (request.data.get('code') or '').strip()
        obj.save()
        log_audit(request.user, 'department.update', target=obj,
                  summary=f'Updated department {obj.name}.', request=request)
        return Response({'department_id': obj.departmentID, 'name': obj.name, 'code': obj.code})

    def delete(self, request, department_id):
        if not is_admin(request.user):
            return _error('Only an Admin may manage departments.', 403)
        obj = get_object_or_404(Department, departmentID=department_id)
        name = obj.name
        obj.delete()
        log_audit(request.user, 'department.delete', summary=f'Deleted department {name}.',
                  metadata={'department_id': department_id}, request=request)
        return Response({'message': 'Department deleted.'})


class SettingsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not can_manage_settings(request.user):
            return _error('Admin access required.', 403)
        return Response({s.key: s.value for s in SystemSetting.objects.all()})

    def put(self, request):
        if not can_manage_settings(request.user):
            return _error('Admin access required.', 403)
        if not isinstance(request.data, dict):
            return _error('Invalid settings payload.')
        updated = {}
        for key, value in request.data.items():
            setting, _ = SystemSetting.objects.get_or_create(key=key)
            setting.value = str(value)
            setting.updated_by = request.user
            setting.save()
            updated[key] = setting.value
        log_audit(request.user, 'settings.updated', summary='Updated shared RKIVE settings.',
                  metadata={'keys': sorted(updated)}, request=request)
        return Response(updated)


class OfficialTemplateListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not can_manage_settings(request.user):
            return _error('Admin access required.', 403)
        return Response([{
            'code': t.code,
            'name': t.name,
            'form_number': t.form_number,
            'revision': t.revision,
            'effective_date': t.effective_date.isoformat() if t.effective_date else None,
            'file': t.file.name if t.file else None,
            'is_active': t.is_active,
            'updated_at': t.updated_at.isoformat() if t.updated_at else None,
        } for t in OfficialTemplate.objects.all()])


class OfficialTemplateDetailView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def patch(self, request, code):
        if not can_manage_settings(request.user):
            return _error('Admin access required.', 403)
        template = get_object_or_404(OfficialTemplate, code=code)
        for field in ('name', 'form_number', 'revision'):
            if field in request.data:
                setattr(template, field, (request.data.get(field) or '').strip())
        if 'effective_date' in request.data:
            value = request.data.get('effective_date')
            try:
                template.effective_date = datetime.strptime(value, '%Y-%m-%d').date() if value else None
            except ValueError:
                return _error('effective_date must be YYYY-MM-DD.')
        if 'is_active' in request.data:
            template.is_active = str(request.data.get('is_active')).lower() in ('1', 'true', 'yes')
        file_obj = request.FILES.get('file')
        if file_obj:
            if not (file_obj.name or '').lower().endswith('.docx'):
                return _error('Official template must be a .docx file.')
            template.file.save(file_obj.name, file_obj, save=False)
        template.updated_by = request.user
        template.save()
        log_audit(request.user, 'template.updated', target=template,
                  summary=f'Updated official template {template.code}.',
                  metadata={'form_number': template.form_number, 'revision': template.revision,
                            'file': template.file.name if template.file else None}, request=request)
        return Response({
            'code': template.code, 'name': template.name,
            'form_number': template.form_number, 'revision': template.revision,
            'file': template.file.name if template.file else None,
        })


class WorkflowStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .workflow import get_workflow_config
        stages = []
        apps = list(ApplicationDefense.objects.filter(user=request.user))
        nomination = latest_nomination(request.user, None)
        nomination = sync_nomination_approval_from_invitations(nomination)
        probe = ApplicationDefense(user=request.user, nomination=nomination, research_title='')
        done = approved_stages(request.user, probe)
        for item in get_workflow_config()['defense_stages']:
            key = item['key']
            if key == 'panel_nomination':
                latest = nomination
                # Panel Nomination is only available to students whose
                # Academic Registration was approved by their assigned
                # Adviser (or who carry the explicit legacy exemption).
                registered, gate_message = student_registration_gate(request.user)
                available = registered
                missing = [] if available else ['student_registration']
                reason = gate_message if not available else nomination_status_reason(nomination)
            else:
                stage_apps = [a for a in apps if stage_of(a) == key and (not nomination
                              or a.nomination_id == nomination.pk or (not a.nomination_id
                              and a.research_title == nomination.research_title))]
                latest = max(stage_apps, key=lambda a: (a.created_at, a.applicationID)) if stage_apps else None
                probe.defense_type = key
                probe.research_title = latest.research_title if latest else ''
                gate = stage_gate(probe)
                missing = gate['missing']
                available = gate['satisfied']
                reason = gate['message']
                if not available and 'panel_nomination' in missing:
                    reason = nomination_status_reason(nomination)
            stages.append({
                'key': key,
                'label': item['label'],
                'requires': item['requires'],
                'available': available,
                'status': latest.status if latest else None,
                'status_label': ('Pending Adviser Endorsement' if key == 'panel_nomination' and latest
                                 and latest.status in ('submitted', 'pending') else None),
                'reason': reason if not available else '',
                'application_id': getattr(latest, 'applicationID', None),
                'nomination_id': getattr(latest, 'panelID', None),
                'prefill': defense_prefill(nomination, key) if available and not latest
                           and nomination and nomination.status == 'approved' else None,
            })
        return Response({
            'stages': stages,
            'account_type': get_account_type(request.user),
            'can_manage_system': is_admin(request.user),
            'can_manage_settings': can_manage_settings(request.user),
            'can_assign_panels': has_role(request.user, 'panel'),
        })
