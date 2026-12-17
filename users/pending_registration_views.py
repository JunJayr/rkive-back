"""Public pre-account registration endpoints.

Student and panel applicants submit here *before* any UserAccount exists;
accounts are created only when the assigned Adviser / the Department Head
of the selected department approves (see
``workflow_services.review_pending_registration``). The edit/recovery token
is returned exactly once, in the submission response.
"""
import os

from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Department, Faculty, PendingRegistration
from .services import get_account_type, is_admin
from .workflow_services import (
    WorkflowError, can_manage_department, get_pending_by_token, pending_panel_queue,
    pending_student_queue, resubmit_pending_registration, review_pending_registration,
    serialize_pending_registration, submit_pending_panel_registration,
    submit_pending_student_registration, verify_pending_edit_token,
)
from .workflow_views import _error, _signature_content_type, _workflow_error_response


def _decision_reason(request):
    data = request.data if isinstance(request.data, dict) else {}
    decision = (data.get('decision') or data.get('status') or '').strip().lower()
    reason = data.get('reason') or data.get('comments') or ''
    return decision, reason


def _token_from_request(request):
    header_token = request.headers.get('X-Registration-Token') if hasattr(request, 'headers') else None
    if header_token:
        return header_token
    data = request.data if isinstance(request.data, dict) else {}
    return data.get('edit_token') or data.get('token') or ''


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
            if not user.is_active or get_account_type(user) != 'panel':
                continue
            result.append({
                'faculty_id': faculty.facultyID,
                'name': faculty.name,
                'title': faculty.title or '',
                'department': faculty.department or user.department or '',
            })
        return Response(result)


class PublicStudentRegistrationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    def post(self, request):
        try:
            pending, token = submit_pending_student_registration(request.data)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        payload = serialize_pending_registration(pending)
        payload['edit_token'] = token
        return Response(payload, status=201)


class PublicPanelRegistrationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    def post(self, request):
        try:
            pending, token = submit_pending_panel_registration(
                request.data, request.FILES.get('signature'),
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        payload = serialize_pending_registration(pending)
        payload['edit_token'] = token
        return Response(payload, status=201)


class PendingRegistrationLookupView(APIView):
    """Token-gated retrieval so applicants without accounts can continue a
    revision-required (or rejected) registration. Never exposes credentials."""

    permission_classes = [AllowAny]
    authentication_classes = []
    parser_classes = (JSONParser, FormParser)

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        try:
            pending = get_pending_by_token(
                data.get('email') or '',
                data.get('edit_token') or data.get('token') or '',
            )
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_pending_registration(pending))


class _PendingResubmitView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    kind = None
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    def post(self, request, pending_id):
        pending = get_object_or_404(PendingRegistration, pendingID=pending_id, kind=self.kind)
        try:
            verify_pending_edit_token(pending, _token_from_request(request))
            signature_file = request.FILES.get('signature') if self.kind == 'panel' else None
            pending = resubmit_pending_registration(pending, request.data, signature_file)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response(serialize_pending_registration(pending))


class PendingStudentResubmitView(_PendingResubmitView):
    kind = 'student'


class PendingPanelResubmitView(_PendingResubmitView):
    kind = 'panel'


class PendingStudentQueueView(APIView):
    """Pending student applications assigned to the signed-in Adviser."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            queue = pending_student_queue(request.user)
        except WorkflowError as exc:
            return _workflow_error_response(exc, request)
        return Response([serialize_pending_registration(p) for p in queue[:200]])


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
        return Response([serialize_pending_registration(p) for p in queue[:200]])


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
