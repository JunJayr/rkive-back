"""Public pre-account registration endpoints.

Student and panel applicants submit here *before* any UserAccount exists;
accounts are created only when the assigned Adviser / the Department Head
of the selected department approves (see
``workflow_services.review_pending_registration``).
"""
import os

from django.db import IntegrityError, transaction
from django.contrib.auth.hashers import check_password
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .applicant_access import (
    AuthThrottle, StatusThrottle, TrustedOrigin, clear_application, current_application,
)
from .models import Department, Faculty, PendingRegistration
from .services import get_account_type, is_admin, has_role, has_any_role
from .workflow_services import (
    with_review_history,
    WorkflowError, can_manage_department, pending_panel_queue,
    pending_student_queue, registration_heads, resubmit_pending_registration, review_pending_registration,
    serialize_pending_registration, submit_pending_panel_registration,
    submit_pending_student_registration,
)
from .workflow_views import _error, _signature_content_type, _workflow_error_response


def _decision_reason(request):
    data = request.data if isinstance(request.data, dict) else {}
    decision = (data.get('decision') or data.get('status') or '').strip().lower()
    reason = data.get('reason') or data.get('comments') or ''
    return decision, reason


def _valid_application_fields(data):
    if not isinstance(data, dict):
        return False
    for key in ('first_name', 'last_name', 'full_name', 'email', 'department', 'registration_department'):
        value = data.get(key, '')
        if not isinstance(value, str) or len(value.strip()) > 255 or '\0' in value:
            return False
    if len(f"{data.get('first_name', '')} {data.get('last_name', '')}".strip()) > 255:
        return False
    proponents = data.get('proponents', [])
    if isinstance(proponents, str):
        proponents = [proponents]
    if not isinstance(proponents, list):
        return False
    for row in proponents:
        if isinstance(row, str):
            row = {'name': row}
        if not isinstance(row, dict):
            return False
        for key, limit in (('name', 255), ('email', 255), ('student_number', 100)):
            value = row.get(key, '')
            if not isinstance(value, str) or len(value.strip()) > limit or '\0' in value:
                return False
    return True


class PublicDepartmentsView(APIView):
    """Department options for the public registration forms (names only)."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response([{
            'department_id': d.departmentID, 'name': d.name, 'code': d.code,
        } for d in Department.objects.all()])


class PublicAdvisersView(APIView):
    """Eligible Adviser options for the public student registration form.

    Only Faculty records linked to an active Panel/Adviser login account
    are listed — the same eligibility the backend enforces on submission.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        result = []
        faculty_qs = Faculty.objects.select_related('user').filter(user__isnull=False).order_by('name')
        for faculty in faculty_qs:
            user = faculty.user
            if not user.is_active or not has_role(user, 'panel') or is_admin(user):
                continue
            result.append({
                'faculty_id': faculty.facultyID,
                'name': faculty.name,
                'title': faculty.title or '',
                'department': faculty.department or user.department or '',
            })
        return Response(result)


class _PublicRegistrationView(APIView):
    permission_classes = [TrustedOrigin]
    authentication_classes = []
    throttle_classes = [AuthThrottle]
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    def post(self, request):
        if not _valid_application_fields(request.data):
            return _error('Check the format and length of your registration details.')
        try:
            self.submit(request)
        except WorkflowError as exc:
            if exc.code != 'conflict':
                return _workflow_error_response(exc, request)
        # Same acknowledgement for duplicate and new submissions. No status,
        # personal data or access cookie until credentials have been verified.
        return clear_application(request, Response({'received': True}, status=202))


class PublicStudentRegistrationView(_PublicRegistrationView):
    def submit(self, request):
        submit_pending_student_registration(request.data)


class PublicPanelRegistrationView(_PublicRegistrationView):
    def submit(self, request):
        submit_pending_panel_registration(request.data, request.FILES.get('signature'))


class ApplicantStatusView(APIView):
    """A registration session can only read its own summary and returned form."""

    permission_classes = [TrustedOrigin]
    authentication_classes = []
    throttle_classes = [StatusThrottle]

    def get_throttles(self):
        # A rate-limited applicant must still be able to end their session.
        return [] if self.request.method == 'DELETE' else super().get_throttles()

    def get(self, request):
        row = current_application(request)
        editable = row.status in ('revision_required', 'rejected')
        if row.kind == 'student':
            authority = row.adviser.name if row.adviser else 'Assigned Adviser'
        elif row.reviewed_by:
            authority = f'{row.reviewed_by.first_name} {row.reviewed_by.last_name}'.strip()
        else:
            authority = ', '.join(
                f'{head.first_name} {head.last_name}'.strip() for head in registration_heads(row.department)
            )
        summary = {
            'kind': row.kind, 'status': row.status, 'full_name': row.full_name,
            'email': row.email, 'department': row.department,
            'authority': authority or 'Department Head', 'submitted_at': row.submitted_at,
            'reason': row.decision_reason if editable else '',
        }
        if editable and request.query_params.get('edit') == '1':
            summary['form'] = {
                'first_name': row.first_name, 'last_name': row.last_name,
                'proponents': row.proponents, 'has_signature': bool(row.signature),
            }
        return Response(summary, headers={'Cache-Control': 'private, no-store'})

    def delete(self, request):
        return clear_application(request, Response(status=204))


class ApplicantResubmitView(APIView):
    permission_classes = [TrustedOrigin]
    authentication_classes = []
    throttle_classes = [AuthThrottle]
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    @transaction.atomic
    def post(self, request):
        # Multipart requests (signature replacement) must also require CORS
        # preflight. Never accept an ordinary cross-site HTML form.
        if request.headers.get('X-Requested-With') != 'XMLHttpRequest':
            return _error('Sign in again to edit your registration.', 403)
        pending = current_application(request, lock=True)
        if not _valid_application_fields(request.data):
            return _error('Check the format and length of your registration details.')
        # An old form in a second tab must never overwrite a different application.
        email = str(request.data.get('email') or pending.email).strip().lower()
        if request.data.get('original_email', email) != pending.email:
            return _error('Sign in again to edit your registration.', 403)
        if request.data.get('password') or email != pending.email:
            password = request.data.get('current_password')
            if not isinstance(password, str) or not check_password(password, pending.password_hash):
                return _error('Enter your current password to change your credentials.')
        try:
            signature = request.FILES.get('signature') if pending.kind == 'panel' else None
            resubmit_pending_registration(pending, request.data, signature)
        except IntegrityError:
            return _error('Unable to use this email address.', 409)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return clear_application(request, Response({'received': True}))


class PendingStudentQueueView(APIView):
    """Pending student applications assigned to the signed-in Adviser."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            queue = pending_student_queue(request.user)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        rows = [dict(serialize_pending_registration(p),
                     my_review=p.reviewed_by_id in (None, request.user.pk)) for p in queue]
        return Response(with_review_history(rows, request.user, PendingRegistration,
                                            'pending_id', 'pending_registration.'))


class PendingStudentReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pending_id):
        pending = get_object_or_404(PendingRegistration, pendingID=pending_id, kind='student')
        decision, reason = _decision_reason(request)
        try:
            pending = review_pending_registration(pending, request.user, decision, reason)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_pending_registration(pending))


class PendingPanelQueueView(APIView):
    """Pending panel applications within the Department Head's scope."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            queue = pending_panel_queue(request.user)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response([serialize_pending_registration(p) for p in queue])


class PendingPanelReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pending_id):
        pending = get_object_or_404(PendingRegistration, pendingID=pending_id, kind='panel')
        decision, reason = _decision_reason(request)
        try:
            pending = review_pending_registration(pending, request.user, decision, reason)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_pending_registration(pending))


class PendingPanelSignatureView(APIView):
    """Serve a pending panel applicant's e-signature to its Department Head
    (or Admin, for monitoring). Review authority stays with the DH."""

    permission_classes = [IsAuthenticated]

    def get(self, request, pending_id):
        pending = get_object_or_404(PendingRegistration, pendingID=pending_id, kind='panel')
        if not pending.signature:
            raise Http404('No signature on file.')
        if not (is_admin(request.user) or can_manage_department(request.user, pending.department)):
            return _error('You do not have access to this signature.', 403)
        return FileResponse(
            pending.signature.open('rb'),
            content_type=_signature_content_type(pending.signature.name),
            filename=os.path.basename(pending.signature.name),
        )
