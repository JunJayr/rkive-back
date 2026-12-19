"""Role-scoped academic administration APIs.

These endpoints cover the responsibilities that were missing from the legacy
document-generation layer: mentorship requests, adviser endorsement before
scheduling, CITC rubric scoring, revision verification and departmental
clearance. All authorization is enforced here, not only in the UI.
"""
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    ApplicationDefense, DefenseEndorsement, DepartmentalClearance, Faculty,
    GradingRubric, MentorshipRequest, PanelApproval, PanelScore, RevisionItem,
    RubricCriterion,
)
from .services import (
    can_administer_academics, get_account_type, get_faculty_profile,
    is_admin, log_audit,
)
from .workflow_services import (
    WorkflowError, _panel_registration_ok_for_faculty, active_assignment_for_panelist,
    can_manage_department, can_view_application, is_group_member, user_department,
)


def _error(message, status=400, **extra):
    payload = {'error': message}
    payload.update(extra)
    return JsonResponse(payload, status=status)


def _is_panel(user):
    return get_account_type(user) == 'panel' or bool(getattr(user, 'is_faculty', False))


def _panel_profile(user):
    return get_faculty_profile(user) if _is_panel(user) else None


def _assigned_panelist(user, app):
    """Faculty profile only when actively assigned, accepted, and approved
    through panel registration. Admin/superuser accounts never qualify."""
    if get_account_type(user) == 'admin':
        return None
    faculty = _panel_profile(user)
    if not faculty:
        return None
    assignment = active_assignment_for_panelist(app, faculty)
    if (not assignment or assignment.response != 'accepted' or assignment.position == 'adviser'
            or faculty.pk == (app.adviser_id or (app.nomination.adviser_id if app.nomination_id else None))):
        return None
    ok, _msg = _panel_registration_ok_for_faculty(faculty)
    if not ok:
        return None
    return faculty


def _assigned_adviser(user, app):
    faculty = _panel_profile(user)
    if not faculty:
        return None
    if app.adviser_id == faculty.facultyID:
        return faculty
    assignment = active_assignment_for_panelist(app, faculty)
    return faculty if assignment and assignment.position == 'adviser' else None


def _can_access_record(user, app):
    return bool(
        can_view_application(user, app)
        or is_group_member(user, app)
        or _assigned_panelist(user, app)
    )


def _serialize_mentorship(request):
    return {
        'id': request.requestID,
        'request_id': request.requestID,
        'research_title': request.research_title,
        'message': request.message,
        'status': request.status,
        'response_note': request.response_note,
        'panelist': request.panelist.name,
        'panelist_id': request.panelist_id,
        'requester': request.requester.email,
        'created_at': request.created_at.isoformat() if request.created_at else None,
        'responded_at': request.responded_at.isoformat() if request.responded_at else None,
    }


class MentorshipRequestListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if _is_panel(request.user):
            profile = _panel_profile(request.user)
            qs = MentorshipRequest.objects.filter(panelist=profile) if profile else MentorshipRequest.objects.none()
        else:
            qs = MentorshipRequest.objects.filter(requester=request.user)
        return Response([_serialize_mentorship(item) for item in qs.select_related('panelist', 'requester')[:100]])

    def post(self, request):
        if get_account_type(request.user) != 'student':
            return _error('Only a Student may send a mentorship request.', 403)
        faculty_id = request.data.get('faculty_id') or request.data.get('panelist_id')
        faculty = Faculty.objects.filter(facultyID=faculty_id).first()
        if not faculty:
            return _error('Panel / Adviser not found.', 404)
        if faculty.user_id and get_account_type(faculty.user) != 'panel':
            return _error('Selected account does not have the Panel / Adviser role.', 400)
        nomination_id = request.data.get('nomination_id') or None
        item = MentorshipRequest.objects.create(
            requester=request.user,
            panelist=faculty,
            nomination_id=nomination_id,
            research_title=(request.data.get('research_title') or '').strip(),
            message=(request.data.get('message') or '').strip(),
        )
        log_audit(request.user, 'mentorship.requested', target=item,
                  summary=f'Mentorship request sent to {faculty.name}.', request=request)
        return Response(_serialize_mentorship(item), status=201)


class MentorshipRequestRespondView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, request_id):
        item = MentorshipRequest.objects.select_related('panelist', 'panelist__user').filter(requestID=request_id).first()
        if not item:
            return _error('Mentorship request not found.', 404)
        if item.status != 'pending':
            return _error('This mentorship request has already been answered.', 409)
        profile = _panel_profile(request.user)
        if not profile or profile.facultyID != item.panelist_id:
            return _error('Only the invited Panel / Adviser may respond.', 403)
        decision = (request.data.get('decision') or request.data.get('status') or '').strip().lower()
        if decision not in ('accept', 'accepted', 'decline', 'declined'):
            return _error('decision must be accept or decline.')
        item.status = 'accepted' if decision.startswith('accept') else 'declined'
        item.response_note = (request.data.get('note') or request.data.get('reason') or '').strip()
        item.responded_at = timezone.now()
        item.save(update_fields=['status', 'response_note', 'responded_at'])
        log_audit(request.user, 'mentorship.responded', target=item,
                  summary=f'Mentorship request {item.status}.', request=request)
        return Response(_serialize_mentorship(item))


class DefenseEndorsementView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id):
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app:
            return _error('Application not found.', 404)
        if not _can_access_record(request.user, app):
            return _error('You do not have access to this application.', 403)
        endorsement = app.endorsements.select_related('adviser', 'reviewer').first()
        if not endorsement:
            return Response(None)
        return Response({
            'id': endorsement.endorsementID,
            'endorsed': endorsement.endorsed,
            'comments': endorsement.comments,
            'adviser': endorsement.adviser.name if endorsement.adviser else None,
            'reviewer': endorsement.reviewer.email if endorsement.reviewer else None,
            'decided_at': endorsement.decided_at.isoformat() if endorsement.decided_at else None,
        })

    def post(self, request, application_id):
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app:
            return _error('Application not found.', 404)
        # Legacy-compatible endpoint, but MUST go through centralized workflow service.
        from .workflow_services import adviser_endorse_application, WorkflowError, serialize_application
        endorsed_raw = request.data.get('endorsed', True)
        if isinstance(endorsed_raw, str):
            endorsed = endorsed_raw.lower() not in ('false', '0', 'no')
        else:
            endorsed = bool(endorsed_raw)
        comments = (request.data.get('comments') or request.data.get('reason') or '').strip()
        try:
            updated = adviser_endorse_application(app, request.user, endorsed=endorsed, comments=comments,
                                                 attempt=request.data.get('attempt'))
        except WorkflowError as exc:
            code = {'forbidden': 403, 'locked': 409, 'conflict': 409, 'not_found': 404}.get(exc.code, 400)
            return _error(exc.message, code, code=exc.code)
        endorsement = updated.endorsements.select_related('adviser', 'reviewer').first()
        return Response({
            'id': endorsement.endorsementID if endorsement else None,
            'endorsed': bool(endorsement and endorsement.endorsed),
            'comments': endorsement.comments if endorsement else comments,
            'adviser': endorsement.adviser.name if endorsement and endorsement.adviser else None,
            'decided_at': endorsement.decided_at.isoformat() if endorsement and endorsement.decided_at else None,
            'application': serialize_application(updated, request.user),
        })


def _serialize_rubric(rubric):
    return {
        'id': rubric.rubricID,
        'rubric_id': rubric.rubricID,
        'name': rubric.name,
        'version': rubric.version,
        'description': rubric.description,
        'is_active': rubric.is_active,
        'criteria': [
            {
                'id': c.criterionID,
                'criterion_id': c.criterionID,
                'name': c.name,
                'description': c.description,
                'max_score': str(c.max_score),
                'order': c.order,
            }
            for c in rubric.criteria.all()
        ],
    }


class RubricListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response([_serialize_rubric(r) for r in GradingRubric.objects.prefetch_related('criteria').all()])

    def post(self, request):
        if not can_administer_academics(request.user):
            return _error('Admin access required.', 403)
        name = (request.data.get('name') or '').strip()
        if not name:
            return _error('name is required.')
        criteria = request.data.get('criteria') or []
        if not isinstance(criteria, list) or not criteria:
            return _error('At least one rubric criterion is required.')
        with transaction.atomic():
            rubric = GradingRubric.objects.create(
                name=name,
                version=(request.data.get('version') or '1.0').strip(),
                description=(request.data.get('description') or '').strip(),
                is_active=bool(request.data.get('is_active', True)),
                created_by=request.user,
            )
            for index, item in enumerate(criteria):
                criterion_name = (item.get('name') if isinstance(item, dict) else str(item) or '').strip()
                if not criterion_name:
                    continue
                try:
                    max_score = Decimal(str(item.get('max_score', 100))) if isinstance(item, dict) else Decimal(100)
                except (InvalidOperation, TypeError, ValueError):
                    max_score = Decimal(100)
                RubricCriterion.objects.create(
                    rubric=rubric, name=criterion_name,
                    description=(item.get('description') or '').strip() if isinstance(item, dict) else '',
                    max_score=max_score, order=index + 1,
                )
        log_audit(request.user, 'rubric.created', target=rubric,
                  summary=f'Created grading rubric {rubric.name} v{rubric.version}.', request=request)
        return Response(_serialize_rubric(rubric), status=201)


class PanelScoreView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id):
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app:
            return _error('Application not found.', 404)
        if not _can_access_record(request.user, app):
            return _error('You do not have access to this application.', 403)
        return Response([{
            'id': score.scoreID,
            'panelist': score.panelist.name if score.panelist else None,
            'criterion_id': score.criterion_id,
            'criterion_name': score.criterion_name,
            'score': str(score.score),
            'max_score': str(score.max_score),
            'rubric_id': score.rubric_id,
            'rubric': score.rubric_snapshot,
            'attempt': score.attempt,
            'recorded_at': score.recorded_at.isoformat() if score.recorded_at else None,
        } for score in app.panel_scores.select_related('panelist')])

    def post(self, request, application_id):
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app:
            return _error('Application not found.', 404)
        profile = _assigned_panelist(request.user, app)
        if not profile:
            return _error('Only an assigned panelist may enter scores.', 403)
        rubric = GradingRubric.objects.filter(rubricID=request.data.get('rubric_id'), is_active=True).first()
        if not rubric:
            return _error('An active rubric is required.')
        scores = request.data.get('scores') or []
        if not isinstance(scores, list) or not scores:
            return _error('scores must be a non-empty list.')
        snapshot = _serialize_rubric(rubric)
        saved = []
        try:
            with transaction.atomic():
                for item in scores:
                    criterion = RubricCriterion.objects.filter(
                        rubric=rubric, criterionID=item.get('criterion_id')
                    ).first()
                    if not criterion:
                        raise WorkflowError('A score references a criterion outside the selected rubric.')
                    try:
                        value = Decimal(str(item.get('score')))
                    except (InvalidOperation, TypeError, ValueError):
                        raise WorkflowError('Each score must be numeric.')
                    if value < 0 or value > criterion.max_score:
                        raise WorkflowError(
                            f'{criterion.name} score must be between 0 and {criterion.max_score}.'
                        )
                    score, _ = PanelScore.objects.update_or_create(
                        application=app, panelist=profile, rubric=rubric,
                        criterion=criterion, attempt=app.current_attempt,
                        defaults={
                            'score': value,
                            'max_score': criterion.max_score,
                            'criterion_name': criterion.name,
                            'rubric_snapshot': snapshot,
                            'reviewer': request.user,
                        },
                    )
                    saved.append(score.scoreID)
        except WorkflowError as exc:
            return _error(exc.message, 400)
        log_audit(request.user, 'panel.score', target=app,
                  summary=f'Recorded {len(saved)} rubric score(s).',
                  metadata={'rubric_id': rubric.rubricID, 'score_ids': saved}, request=request)
        return Response({'saved': saved, 'rubric': snapshot})


def _serialize_revision(item):
    return {
        'id': item.itemID,
        'item_id': item.itemID,
        'application_id': item.application_id,
        'requirement': item.requirement,
        'student_addressed': item.student_addressed,
        'student_note': item.student_note,
        'student_addressed_at': item.student_addressed_at.isoformat() if item.student_addressed_at else None,
        'panel_verified': item.panel_verified,
        'panel_note': item.panel_note,
        'panel_verified_at': item.panel_verified_at.isoformat() if item.panel_verified_at else None,
    }


class RevisionItemListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id):
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app:
            return _error('Application not found.', 404)
        if not _can_access_record(request.user, app) and not can_administer_academics(request.user):
            return _error('You do not have access to this application.', 403)
        return Response([_serialize_revision(item) for item in app.revision_items.all()])

    def post(self, request, application_id):
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app:
            return _error('Application not found.', 404)
        if not _assigned_panelist(request.user, app):
            return _error('Only an assigned panelist may record revision requirements.', 403)
        requirement = (request.data.get('requirement') or '').strip()
        if not requirement:
            return _error('requirement is required.')
        approval = None
        if request.data.get('approval_id'):
            approval = PanelApproval.objects.filter(
                approvalID=request.data['approval_id'], application=app
            ).first()
        item = RevisionItem.objects.create(
            application=app, approval=approval, requirement=requirement,
            panel_note=(request.data.get('note') or '').strip(),
        )
        log_audit(request.user, 'revision.created', target=item,
                  summary='Recorded a revision requirement.', request=request)
        return Response(_serialize_revision(item), status=201)


class RevisionItemActionView(APIView):
    permission_classes = [IsAuthenticated]

    def _item(self, application_id, item_id):
        return RevisionItem.objects.filter(itemID=item_id, application_id=application_id).first()

    def post(self, request, application_id, item_id, action):
        item = self._item(application_id, item_id)
        if not item:
            return _error('Revision item not found.', 404)
        app = item.application
        if action == 'addressed':
            if not is_group_member(request.user, app):
                return _error('Only the research group may mark a revision addressed.', 403)
            # Student action is independent: it never clears panel verification.
            item.student_addressed = True
            item.student_note = (request.data.get('note') or '').strip()
            item.student_addressed_at = timezone.now()
            item.save(update_fields=['student_addressed', 'student_note', 'student_addressed_at'])
            log_audit(request.user, 'revision.student_addressed', target=item,
                      summary='Student marked a revision as addressed.', request=request)
            return Response(_serialize_revision(item))
        if action == 'verify':
            if not (_assigned_panelist(request.user, app) or _assigned_adviser(request.user, app)):
                return _error('Only the assigned adviser or a panelist may verify revisions.', 403)
            if not item.student_addressed:
                return _error('The student must mark this revision addressed before verification.', 409)
            item.panel_verified = True
            item.panel_note = (request.data.get('note') or item.panel_note or '').strip()
            item.panel_verified_at = timezone.now()
            item.save(update_fields=['panel_verified', 'panel_note', 'panel_verified_at'])
            log_audit(request.user, 'revision.panel_verified', target=item,
                      summary='Panel verified a revision.', request=request)
            return Response(_serialize_revision(item))
        return _error('Unknown revision action.', 404)


class DepartmentalClearanceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id):
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app:
            return _error('Application not found.', 404)
        if not (_can_access_record(request.user, app) or can_administer_academics(request.user)):
            return _error('You do not have access to this application.', 403)
        clearance = getattr(app, 'clearance', None)
        if not clearance:
            return Response(None)
        return Response({
            'id': clearance.clearanceID,
            'final_grade': clearance.final_grade,
            'notes': clearance.notes,
            'granted_at': clearance.granted_at.isoformat() if clearance.granted_at else None,
            'head': clearance.head.email if clearance.head else None,
            'pending_revisions': app.revision_items.filter(panel_verified=False).count(),
        })

    def post(self, request, application_id):
        app = ApplicationDefense.objects.filter(applicationID=application_id).first()
        if not app:
            return _error('Application not found.', 404)
        head = get_account_type(request.user) == 'department_head'
        if not head:
            return _error('Only a Department Head may grant departmental clearance.', 403)
        if not can_manage_department(request.user, app.department):
            return _error('This application is outside your department/program scope.', 403)
        if app.status != 'approved':
            return _error('Departmental clearance requires a Dean-approved application.', 409)
        final_grade = (request.data.get('final_grade') or '').strip()
        if not final_grade:
            return _error('final_grade is required.')
        pending = app.revision_items.filter(panel_verified=False).count()
        if pending:
            return _error(f'{pending} revision item(s) are not verified by the panel.', 409)
        approvals = app.panel_approvals.filter(attempt=app.current_attempt)
        if approvals.exists() and approvals.exclude(status='approved').exists():
            return _error('All panel decisions must be approved before clearance.', 409)
        clearance, _ = DepartmentalClearance.objects.update_or_create(
            application=app,
            defaults={
                'head': request.user,
                'final_grade': final_grade,
                'notes': (request.data.get('notes') or '').strip(),
                'granted_at': timezone.now(),
            },
        )
        log_audit(request.user, 'clearance.granted', target=clearance,
                  summary=f'Granted departmental clearance ({final_grade}).',
                  metadata={'application_id': app.applicationID}, request=request)
        return Response({
            'id': clearance.clearanceID,
            'final_grade': clearance.final_grade,
            'notes': clearance.notes,
            'granted_at': clearance.granted_at.isoformat() if clearance.granted_at else None,
        })
