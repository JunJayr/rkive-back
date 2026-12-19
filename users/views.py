import os
from datetime import datetime
from io import BytesIO

import zipfile
from django.conf import settings

try:
    import pythoncom
except Exception:  # pragma: no cover
    pythoncom = None
try:
    from win32com.client import Dispatch
except Exception:  # pragma: no cover
    Dispatch = None
try:
    from docxtpl import DocxTemplate
except Exception:  # pragma: no cover
    DocxTemplate = None
try:
    from docx2pdf import convert
except Exception:  # pragma: no cover
    convert = None
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse, FileResponse, Http404
from djoser.social.views import ProviderAuthView
from rest_framework import viewsets
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import IsAdminUser
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import (
    TokenObtainPairView,
    TokenRefreshView,
    TokenVerifyView,
)
from . import accounts_admin
from .applicant_access import (
    AuthThrottle, CredentialThrottle, TrustedOrigin, clear_application, clear_login,
    start_application,
)
from .models import *
from .serializers import *  # noqa: F401,F403
from .serializers import AuditLogSerializer
from .workflow import get_workflow_config
from .workflow_services import (
    approved_stages, can_create_department_accounts, departments_match,
    is_department_head, stage_of, user_department,
)
from .rbac import has_role
from .services import (
    REVIEW_DECISIONS,
    apply_repository_filters,
    apply_repository_sort,
    can_administer_academics,
    can_approve_manuscript,
    can_manage_system,
    can_review_application,
    can_view_manuscript,
    ensure_faculty_profile,
    find_final_defense_application,
    get_account_type,
    get_faculty_profile,
    get_faculty_queue,
    get_related_manuscripts,
    is_committee_chair_for,
    is_privileged_user,
    is_admin,
    is_research_admin,
    is_superadmin,
    log_audit,
    normalize_account_type,
    paginate_queryset,
    record_application_review,
    record_manuscript_review,
    repository_queryset,
    search_repository,
    get_adviser_name,
    get_author_names,
    get_panel_member_names,
)

DOCX_CONTENT_TYPE = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'

User = get_user_model()

# Authentication Views
class CustomProviderAuthView(ProviderAuthView):
    throttle_classes = [AuthThrottle]

    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        if response.status_code == 201:
            self._set_auth_cookies(response)
            clear_application(request, response)
        return response

    def _set_auth_cookies(self, response):
        access_token = response.data.get('access')
        refresh_token = response.data.get('refresh')
        cookie_settings = {
            'max_age': settings.AUTH_COOKIE_MAX_AGE,
            'path': settings.AUTH_COOKIE_PATH,
            'secure': settings.AUTH_COOKIE_SECURE,
            'httponly': settings.AUTH_COOKIE_HTTP_ONLY,
            'samesite': settings.AUTH_COOKIE_SAMESITE,
        }
        response.set_cookie('access', access_token, **cookie_settings)
        response.set_cookie('refresh', refresh_token, **cookie_settings)


class CustomTokenObtainPairView(TokenObtainPairView):
    permission_classes = [TrustedOrigin]
    throttle_classes = [AuthThrottle, CredentialThrottle]
    parser_classes = [JSONParser]

    def post(self, request, *args, **kwargs):
        response = Response({'detail': 'Incorrect email address or password.'}, status=401)
        clear_application(request, response)
        data = request.data if isinstance(request.data, dict) else {}
        email, password = data.get('email'), data.get('password')
        if not isinstance(email, str) or not isinstance(password, str) or not 0 < len(password) <= 4096:
            return clear_login(response)
        email = email.strip().lower()
        account = User.objects.filter(email__iexact=email).order_by('userID').first()
        if not account:
            pending = PendingRegistration.for_sign_in(email)
            if pending and check_password(password, pending.password_hash):
                return start_application(Response({'registration': True}, status=202), pending)
            if not pending:
                # Match Django's unknown-user password hashing cost.
                User().set_password(password)
            return clear_login(response)
        if not account.is_active:
            if check_password(password, account.password):
                response.status_code = 403
                response.data = {'detail': 'Your account is inactive. Contact your administrator.'}
            return clear_login(response)
        serializer = self.get_serializer(data={'email': account.email, 'password': password})
        serializer.fields['password'].trim_whitespace = False
        try:
            serializer.is_valid(raise_exception=True)
        except AuthenticationFailed:
            return clear_login(response)
        response.status_code = 200
        response.data = serializer.validated_data
        self._set_auth_cookies(response)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            response.data = {'authenticated': True}
        return response

    def _set_auth_cookies(self, response):
        access_token = response.data.get('access')
        refresh_token = response.data.get('refresh')
        cookie_settings = {
            'max_age': settings.AUTH_COOKIE_MAX_AGE,
            'path': settings.AUTH_COOKIE_PATH,
            'secure': settings.AUTH_COOKIE_SECURE,
            'httponly': settings.AUTH_COOKIE_HTTP_ONLY,
            'samesite': settings.AUTH_COOKIE_SAMESITE,
        }
        response.set_cookie('access', access_token, **cookie_settings)
        response.set_cookie('refresh', refresh_token, **cookie_settings)


class UserRoleView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from . import rbac
        from .workflow_services import (
            can_create_department_accounts, can_manage_settings,
            is_department_head, user_department, panel_registration_eligibility,
        )
        from .services import can_import_accounts, can_manage_accounts
        roles = sorted(rbac.get_active_roles(user=request.user))
        account_type = get_account_type(request.user) or ''
        faculty_profile = getattr(request.user, 'faculty_profile', None)
        is_panel = rbac.has_role(request.user, 'panel')
        is_admin_role = rbac.has_role(request.user, 'admin')
        panel_eligibility = panel_registration_eligibility(request.user)
        return Response({
            'account_type': account_type,
            'role': account_type,
            'roles': roles,
            'account_types': roles,
            'permissions': sorted(rbac.get_permissions(request.user)),
            'role_assignments': rbac.serialize_role_assignments(request.user),
            'is_superadmin': is_admin(request.user),
            'is_research_admin': is_research_admin(request.user),
            'is_admin': is_admin_role,
            'is_panel': is_panel,
            'is_faculty': is_panel,
            'is_active': bool(request.user.is_active),
            'faculty_id': getattr(faculty_profile, 'facultyID', None),
            'is_staff': bool(request.user.is_staff),
            'is_superuser': bool(request.user.is_superuser),
            'is_dean': (account_type == 'admin' and bool(getattr(request.user, 'is_dean', False)))
                       or rbac.has_role(request.user, 'dean'),
            'is_headdept': (account_type == 'admin' and bool(getattr(request.user, 'is_headdept', False)))
                           or rbac.has_role(request.user, 'department_head'),
            'is_student': rbac.has_role(request.user, 'student'),
            'program_scope': getattr(request.user, 'program_scope', None) or [],
            'can_manage_system': can_manage_system(request.user),
            'can_administer_academics': can_administer_academics(request.user),
            'is_department_head': is_department_head(request.user),
            'department': getattr(request.user, 'department', '') or '',
            'department_normalized': user_department(request.user),
            'can_manage_settings': can_manage_settings(request.user),
            'can_create_accounts': can_create_department_accounts(request.user),
            'can_manage_accounts': can_manage_accounts(request.user),
            'can_import_accounts': can_import_accounts(request.user),
            'can_assign_panels': bool(is_department_head(request.user)),
            'panel_registration_eligibility': panel_eligibility,
            'panel_registration_approved': bool(panel_eligibility['eligible']),
            'can_accept_panel_invitations': bool(panel_eligibility['eligible']),
        })


class CustomTokenRefreshView(TokenRefreshView):
    permission_classes = [TrustedOrigin]
    throttle_classes = [AuthThrottle]

    def post(self, request, *args, **kwargs):
        refresh_token = request.COOKIES.get('refresh')
        if refresh_token:
            request.data['refresh'] = refresh_token
        
        try:
            response = super().post(request, *args, **kwargs)
        except User.DoesNotExist:
            return clear_login(Response({'detail': 'Session expired.'}, status=401))
        if response.status_code == 200:
            access_token = response.data.get('access')
            response.set_cookie(
                'access',
                access_token,
                max_age=settings.AUTH_COOKIE_MAX_AGE,
                path=settings.AUTH_COOKIE_PATH,
                secure=settings.AUTH_COOKIE_SECURE,
                httponly=settings.AUTH_COOKIE_HTTP_ONLY,
                samesite=settings.AUTH_COOKIE_SAMESITE,
            )
        return response


class CustomTokenVerifyView(TokenVerifyView):
    throttle_classes = [AuthThrottle]

    def post(self, request, *args, **kwargs):
        access_token = request.COOKIES.get('access')
        if access_token:
            request.data['token'] = access_token
        return super().post(request, *args, **kwargs)


class LogoutView(APIView):
    authentication_classes = []
    permission_classes = [TrustedOrigin]

    def post(self, request, *args, **kwargs):
        return clear_application(request, clear_login(Response(status=status.HTTP_204_NO_CONTENT)))

class FacultyListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        faculty = Faculty.objects.all()
        serializer = FacultySerializer(faculty, many=True)
        return Response(serializer.data)


class FacultyAdminListView(APIView):
    """Academic administration of faculty records and Faculty↔User linking."""
    permission_classes = [IsAuthenticated]

    def _head_department(self, user):
        if not is_department_head(user):
            return None
        return user_department(user) or None

    def get(self, request, *args, **kwargs):
        head_department = self._head_department(request.user)
        if not can_administer_academics(request.user) and not head_department:
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        faculty = Faculty.objects.select_related('user').all().order_by('name')
        if head_department:
            faculty = faculty.filter(department__iexact=head_department)
        serializer = FacultyAdminSerializer(faculty, many=True)
        return Response(serializer.data)

    def post(self, request, *args, **kwargs):
        head_department = self._head_department(request.user)
        if not can_administer_academics(request.user) and not head_department:
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        name = (request.data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': 'name is required.'}, status=400)
        if Faculty.objects.filter(name__iexact=name).exists():
            return JsonResponse({'error': 'A faculty record with this name already exists.'}, status=400)
        department = (request.data.get('department') or '').strip() or None
        if head_department:
            if department and department.casefold() != head_department:
                return JsonResponse({'error': 'You may only add faculty to your own department.'}, status=403)
            department = head_department
        user_id = request.data.get('user')
        user_obj = None
        if user_id not in (None, '', 0, '0'):
            try:
                user_obj = User.objects.get(userID=user_id)
            except User.DoesNotExist:
                return JsonResponse({'error': 'Linked user not found.'}, status=400)
            if head_department and user_department(user_obj) != head_department:
                return JsonResponse({'error': 'Linked user must belong to your department.'}, status=403)
            if Faculty.objects.filter(user=user_obj).exists():
                return JsonResponse({'error': 'That user is already linked to another faculty record.'}, status=400)
        obj = Faculty.objects.create(
            name=name,
            title=(request.data.get('title') or '').strip() or None,
            department=department,
            user=user_obj,
        )
        log_audit(request.user, 'faculty.create', target=obj, summary=f'Created faculty record {obj.name}.', metadata={'linked_user': getattr(user_obj, 'email', None)}, request=request)
        return Response(FacultyAdminSerializer(obj).data, status=201)


class FacultyAdminDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_obj(self, faculty_id):
        try:
            return Faculty.objects.select_related('user').get(facultyID=faculty_id)
        except Faculty.DoesNotExist:
            raise Http404('Faculty record not found.')

    def _check_scope(self, request, obj):
        if can_administer_academics(request.user):
            return None
        if is_department_head(request.user) and user_department(request.user):
            own = user_department(request.user)
            current = (getattr(obj, 'department', '') or '').strip().casefold()
            if current and current != own:
                return JsonResponse({'error': 'You may only manage faculty in your own department.'}, status=403)
            return None
        return JsonResponse({'error': 'Not authorized.'}, status=403)

    def patch(self, request, faculty_id, *args, **kwargs):
        obj = self._get_obj(faculty_id)
        scoped = self._check_scope(request, obj)
        if scoped:
            return scoped
        if 'name' in request.data:
            name = (request.data.get('name') or '').strip()
            if not name:
                return JsonResponse({'error': 'name cannot be empty.'}, status=400)
            if Faculty.objects.filter(name__iexact=name).exclude(facultyID=obj.facultyID).exists():
                return JsonResponse({'error': 'A faculty record with this name already exists.'}, status=400)
            obj.name = name
        if 'title' in request.data:
            obj.title = (request.data.get('title') or '').strip() or None
        if 'department' in request.data:
            department = (request.data.get('department') or '').strip() or None
            if is_department_head(request.user) and not can_administer_academics(request.user):
                own = user_department(request.user)
                if not department or department.casefold() != own:
                    return JsonResponse({'error': 'You may only assign faculty to your own department.'}, status=403)
            obj.department = department
        if 'user' in request.data:
            user_id = request.data.get('user')
            if user_id in (None, '', 0, '0'):
                obj.user = None
            else:
                try:
                    user_obj = User.objects.get(userID=user_id)
                except User.DoesNotExist:
                    return JsonResponse({'error': 'Linked user not found.'}, status=400)
                if is_department_head(request.user) and not can_administer_academics(request.user):
                    if user_department(user_obj) != user_department(request.user):
                        return JsonResponse({'error': 'Linked user must belong to your department.'}, status=403)
                conflict = Faculty.objects.filter(user=user_obj).exclude(facultyID=obj.facultyID).first()
                if conflict:
                    return JsonResponse({'error': f'That user is already linked to faculty record: {conflict.name}.'}, status=400)
                obj.user = user_obj
        obj.save()
        log_audit(request.user, 'faculty.update', target=obj, summary=f'Updated faculty record {obj.name}.', request=request)
        return Response(FacultyAdminSerializer(obj).data, status=200)

    def delete(self, request, faculty_id, *args, **kwargs):
        obj = self._get_obj(faculty_id)
        scoped = self._check_scope(request, obj)
        if scoped:
            return scoped
        name = obj.name
        obj.delete()
        log_audit(request.user, 'faculty.delete', summary=f'Deleted faculty record {name}.', metadata={'faculty_id': faculty_id}, request=request)
        return Response({'message': 'Faculty record deleted.'}, status=200)

# Document Generation Views
class ApplicationDocxView(APIView):
    def post(self, request, *args, **kwargs):
        from .workflow_services import WorkflowError, render_application_preview
        try:
            path, filename, content_type, app = render_application_preview(
                request.user, request.data, 'concept',
                application_id=request.data.get('application_id'),
            )
        except WorkflowError as exc:
            code = 403 if exc.code == 'forbidden' else 404 if exc.code == 'invalid' else 400
            return JsonResponse({'error': exc.message}, status=code)
        response = FileResponse(open(path, 'rb'), content_type=content_type)
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        response['X-Application-ID'] = str(app.applicationID)
        response['Cache-Control'] = 'no-store'
        return response

    def _prepare_docx_context(self, context):
        docx_context = context.copy()
        for key in ['panel_chair', 'adviser', 'panel1', 'panel2', 'panel3']:
            docx_context[key] = self._get_faculty_name(context.get(key))
        return docx_context

    def _get_faculty_name(self, faculty_id):
        faculty = Faculty.objects.filter(facultyID=faculty_id).first()
        return faculty.name if faculty else 'Unknown'

    def _get_faculty_object(self, faculty_id):
        return Faculty.objects.filter(facultyID=faculty_id).first()

    def _convert_to_pdf(self, docx_path, pdf_path):
        word = Dispatch('Word.Application')
        word.Visible = False
        doc = word.Documents.Open(docx_path)
        doc.SaveAs(pdf_path, FileFormat=17)
        doc.Close()
        word.Quit()

    def _save_application_record(self, user, context, pdf_filename, defense_type):
        return ApplicationDefense.objects.create(
            user=user,
            defense_type=defense_type,
            department=context.get('department'),
            lead_researcher=context.get('lead_researcher'),
            lead_contactno=context.get('lead_contactno'),
            co_researcher=context.get('co_researcher'),
            co_researcher1=context.get('co_researcher1'),
            co_researcher2=context.get('co_researcher2'),
            co_researcher3=context.get('co_researcher3'),
            co_researcher4=context.get('co_researcher4'),
            research_title=context.get('research_title'),
            datetime_defense=context.get('datetime_defense'),
            place_defense=context.get('place_defense'),
            panel_chair=self._get_faculty_object(context.get('panel_chair')),
            adviser=self._get_faculty_object(context.get('adviser')),
            panel1=self._get_faculty_object(context.get('panel1')),
            panel2=self._get_faculty_object(context.get('panel2')),
            panel3=self._get_faculty_object(context.get('panel3')),
            documenter=context.get('documenter'),
            pdf_file=f'defense_application/{pdf_filename}',
        )

    def _serve_pdf_response(self, pdf_path, pdf_filename):
        pdf_file = open(pdf_path, 'rb')
        response = FileResponse(pdf_file, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{pdf_filename}"'
        return response

class ProposalApplicationDocxView(APIView):
    def post(self, request, *args, **kwargs):
        from .workflow_services import WorkflowError, render_application_preview
        try:
            path, filename, content_type, app = render_application_preview(
                request.user, request.data, 'proposal',
                application_id=request.data.get('application_id'),
            )
        except WorkflowError as exc:
            code = 403 if exc.code == 'forbidden' else 404 if exc.code == 'invalid' else 400
            return JsonResponse({'error': exc.message}, status=code)
        response = FileResponse(open(path, 'rb'), content_type=content_type)
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        response['X-Application-ID'] = str(app.applicationID)
        response['Cache-Control'] = 'no-store'
        return response

    def _prepare_docx_context(self, context):
        docx_context = context.copy()
        for key in ['panel_chair', 'adviser', 'panel1', 'panel2', 'panel3']:
            docx_context[key] = self._get_faculty_name(context.get(key))
        return docx_context

    def _get_faculty_name(self, faculty_id):
        faculty = Faculty.objects.filter(facultyID=faculty_id).first()
        return faculty.name if faculty else 'Unknown'

    def _get_faculty_object(self, faculty_id):
        return Faculty.objects.filter(facultyID=faculty_id).first()

    def _convert_to_pdf(self, docx_path, pdf_path):
        word = Dispatch('Word.Application')
        word.Visible = False
        doc = word.Documents.Open(docx_path)
        doc.SaveAs(pdf_path, FileFormat=17)
        doc.Close()
        word.Quit()

    def _save_application_record(self, user, context, pdf_filename, defense_type):
        return ApplicationDefense.objects.create(
            user=user,
            defense_type=defense_type,
            department=context.get('department'),
            lead_researcher=context.get('lead_researcher'),
            lead_contactno=context.get('lead_contactno'),
            co_researcher=context.get('co_researcher'),
            co_researcher1=context.get('co_researcher1'),
            co_researcher2=context.get('co_researcher2'),
            co_researcher3=context.get('co_researcher3'),
            co_researcher4=context.get('co_researcher4'),
            research_title=context.get('research_title'),
            datetime_defense=context.get('datetime_defense'),
            place_defense=context.get('place_defense'),
            panel_chair=self._get_faculty_object(context.get('panel_chair')),
            adviser=self._get_faculty_object(context.get('adviser')),
            panel1=self._get_faculty_object(context.get('panel1')),
            panel2=self._get_faculty_object(context.get('panel2')),
            panel3=self._get_faculty_object(context.get('panel3')),
            documenter=context.get('documenter'),
            pdf_file=f'defense_application/{pdf_filename}',
        )

    def _serve_pdf_response(self, pdf_path, pdf_filename):
        pdf_file = open(pdf_path, 'rb')
        response = FileResponse(pdf_file, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{pdf_filename}"'
        return response

class FinalApplicationDocxView(APIView):
    def post(self, request, *args, **kwargs):
        from .workflow_services import WorkflowError, render_application_preview
        try:
            path, filename, content_type, app = render_application_preview(
                request.user, request.data, 'final',
                application_id=request.data.get('application_id'),
            )
        except WorkflowError as exc:
            code = 403 if exc.code == 'forbidden' else 404 if exc.code == 'invalid' else 400
            return JsonResponse({'error': exc.message}, status=code)
        response = FileResponse(open(path, 'rb'), content_type=content_type)
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        response['X-Application-ID'] = str(app.applicationID)
        response['Cache-Control'] = 'no-store'
        return response

    def _prepare_docx_context(self, context):
        docx_context = context.copy()
        for key in ['panel_chair', 'adviser', 'panel1', 'panel2', 'panel3']:
            docx_context[key] = self._get_faculty_name(context.get(key))
        return docx_context

    def _get_faculty_name(self, faculty_id):
        faculty = Faculty.objects.filter(facultyID=faculty_id).first()
        return faculty.name if faculty else 'Unknown'

    def _get_faculty_object(self, faculty_id):
        return Faculty.objects.filter(facultyID=faculty_id).first()

    def _convert_to_pdf(self, docx_path, pdf_path):
        word = Dispatch('Word.Application')
        word.Visible = False
        doc = word.Documents.Open(docx_path)
        doc.SaveAs(pdf_path, FileFormat=17)
        doc.Close()
        word.Quit()

    def _save_application_record(self, user, context, pdf_filename, defense_type):
        return ApplicationDefense.objects.create(
            user=user,
            defense_type=defense_type,
            department=context.get('department'),
            lead_researcher=context.get('lead_researcher'),
            lead_contactno=context.get('lead_contactno'),
            co_researcher=context.get('co_researcher'),
            co_researcher1=context.get('co_researcher1'),
            co_researcher2=context.get('co_researcher2'),
            co_researcher3=context.get('co_researcher3'),
            co_researcher4=context.get('co_researcher4'),
            research_title=context.get('research_title'),
            datetime_defense=context.get('datetime_defense'),
            place_defense=context.get('place_defense'),
            panel_chair=self._get_faculty_object(context.get('panel_chair')),
            adviser=self._get_faculty_object(context.get('adviser')),
            panel1=self._get_faculty_object(context.get('panel1')),
            panel2=self._get_faculty_object(context.get('panel2')),
            panel3=self._get_faculty_object(context.get('panel3')),
            documenter=context.get('documenter'),
            pdf_file=f'defense_application/{pdf_filename}',
        )

    def _serve_pdf_response(self, pdf_path, pdf_filename):
        pdf_file = open(pdf_path, 'rb')
        response = FileResponse(pdf_file, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{pdf_filename}"'
        return response

class ApplicationAdminDocxView(APIView):
    def post(self, request, *args, **kwargs):
        from .workflow_services import can_manage_settings
        if not can_manage_settings(request.user):
            return JsonResponse({'error': 'Admin access required.'}, status=403)
        context = request.data
        for key in ('rev', 'date'):
            if key in context:
                setting, _ = SystemSetting.objects.get_or_create(key=f'iso_{"revision" if key == "rev" else "effective_date"}')
                setting.value = str(context.get(key) or '')
                setting.updated_by = request.user
                setting.save()
        if context.get('form_number'):
            OfficialTemplate.objects.filter(code='application').update(
                form_number=str(context['form_number']), updated_by=request.user,
            )
        template_path = os.path.join(
            settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_application_ISO.docx'
        )
        output_path = os.path.join(
            settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_application.docx'
        )

        if not os.path.exists(template_path):
            return JsonResponse({'error': 'Template file (template_application_ISO.docx) not found.'}, status=404)

        try:
            zip_data = self._read_docx_template(template_path)
            updated = self._update_xml_content(zip_data, context)
            if not updated:
                return JsonResponse({'error': 'Could not find {{rev}} or {{date}} in any XML file.'}, status=500)

            self._write_updated_docx(zip_data, output_path)
            return self._serve_docx_response(output_path)

        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)

    def _read_docx_template(self, template_path):
        zip_data = {}
        with zipfile.ZipFile(template_path, 'r') as zip_ref:
            for item in zip_ref.infolist():
                zip_data[item.filename] = zip_ref.read(item.filename)
        return zip_data

    def _update_xml_content(self, zip_data, context):
        new_rev = context.get('rev', '{{rev}}')
        new_date = context.get('date', '{{date}}')
        updated = False
        for filename in zip_data.keys():
            if filename.endswith('.xml'):
                xml_content = zip_data[filename].decode('utf-8', errors='ignore')
                if '{{rev}}' in xml_content or '{{date}}' in xml_content:
                    updated_xml = xml_content.replace('{{rev}}', new_rev).replace('{{date}}', new_date)
                    zip_data[filename] = updated_xml.encode('utf-8')
                    updated = True
        return updated

    def _write_updated_docx(self, zip_data, output_path):
        output = BytesIO()
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as zip_out:
            for filename, content in zip_data.items():
                zip_out.writestr(filename, content)
        with open(output_path, 'wb') as f:
            f.write(output.getvalue())

    def _serve_docx_response(self, output_path):
        docx_file = open(output_path, 'rb')
        response = FileResponse(
            docx_file,
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        )
        response['Content-Disposition'] = 'inline; filename="template_application.docx"'
        return response


class PanelDocxView(APIView):
    """Generate the official nomination form from the persisted nomination.

    Repeated clicks reuse the same draft (or approved record) instead of
    creating duplicate PanelApplication rows. Submitted values are written to
    the database before the document is returned.
    """
    def post(self, request, *args, **kwargs):
        from .workflow_services import (
            PanelApplication, WorkflowError, latest_nomination,
            render_panel_nomination_docx,
        )

        payload = dict(request.data or {})
        nomination_id = payload.pop('nomination_id', None)
        submit = bool(payload.pop('submit', False))
        nomination = None
        if nomination_id:
            nomination = PanelApplication.objects.filter(panelID=nomination_id).first()
            if not nomination:
                return JsonResponse({'error': 'Nomination not found.'}, status=404)
        else:
            nomination = latest_nomination(
                request.user, (payload or {}).get('research_title'),
            )

        if nomination is None or nomination.status != 'approved':
            return JsonResponse({
                'error': (
                    'The official Panel Nomination form becomes downloadable '
                    'only after the nomination is approved.'
                ),
                'code': 'approval_required',
            }, status=409)

        docx_file_path = None
        pdf_file_path = None
        try:
            docx_file_path, docx_filename, nomination = render_panel_nomination_docx(
                request.user, payload, nomination=nomination, submit=submit,
            )
            pdf_filename = docx_filename.replace('.docx', '.pdf')
            pdf_file_path = os.path.join(
                settings.MEDIA_ROOT, 'panel_nomination', pdf_filename
            )
            if self._convert_to_pdf(docx_file_path, pdf_file_path):
                nomination.pdf_file = f'panel_nomination/{pdf_filename}'
                nomination.save(update_fields=['pdf_file'])
                os.remove(docx_file_path)
                response = self._serve_file_response(pdf_file_path, pdf_filename, 'application/pdf')
            else:
                # Word automation is optional: keep the generated DOCX.
                response = self._serve_file_response(
                    docx_file_path, docx_filename, DOCX_CONTENT_TYPE
                )
            response['X-Nomination-ID'] = str(nomination.panelID)
            return response
        except WorkflowError as exc:
            for path in (docx_file_path, pdf_file_path):
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            status = {
                'forbidden': 403, 'locked': 409, 'conflict': 409, 'not_found': 404,
            }.get(exc.code, 400)
            return JsonResponse({'error': exc.message, 'code': exc.code}, status=status)
        except Exception as exc:
            for path in (docx_file_path, pdf_file_path):
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            return JsonResponse({'error': str(exc)}, status=500)

    def _convert_to_pdf(self, docx_path, pdf_path):
        if Dispatch is None:
            return False
        word = None
        initialized = False
        try:
            if pythoncom is not None:
                pythoncom.CoInitialize()
                initialized = True
            word = Dispatch('Word.Application')
            word.Visible = False
            doc = word.Documents.Open(docx_path)
            try:
                doc.SaveAs(pdf_path, FileFormat=17)
            finally:
                doc.Close()
            return os.path.exists(pdf_path)
        except Exception:
            return False
        finally:
            if word is not None:
                try:
                    word.Quit()
                except Exception:
                    pass
            if initialized and pythoncom is not None:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    def _serve_file_response(self, file_path, filename, content_type):
        response = FileResponse(open(file_path, 'rb'), content_type=content_type)
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response


class PanelAdminDocxView(APIView):
    def post(self, request, *args, **kwargs):
        from .workflow_services import can_manage_settings
        if not can_manage_settings(request.user):
            return JsonResponse({'error': 'Admin access required.'}, status=403)
        context = request.data
        for key in ('rev', 'date'):
            if key in context:
                setting, _ = SystemSetting.objects.get_or_create(key=f'iso_{"revision" if key == "rev" else "effective_date"}')
                setting.value = str(context.get(key) or '')
                setting.updated_by = request.user
                setting.save()
        if context.get('form_number'):
            OfficialTemplate.objects.filter(code='panel').update(
                form_number=str(context['form_number']), updated_by=request.user,
            )
        template_path = os.path.join(
            settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_panel_ISO.docx'
        )
        output_path = os.path.join(
            settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_panel.docx'
        )

        if not os.path.exists(template_path):
            return JsonResponse({'error': 'Template file (template_panel_ISO.docx) not found.'}, status=404)

        try:
            zip_data = self._read_docx_template(template_path)
            updated = self._update_xml_content(zip_data, context)
            if not updated:
                return JsonResponse({'error': 'Could not find {{rev}} or {{date}} in any XML file.'}, status=500)

            self._write_updated_docx(zip_data, output_path)
            return self._serve_docx_response(output_path)

        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)

    def _read_docx_template(self, template_path):
        zip_data = {}
        with zipfile.ZipFile(template_path, 'r') as zip_ref:
            for item in zip_ref.infolist():
                zip_data[item.filename] = zip_ref.read(item.filename)
        return zip_data

    def _update_xml_content(self, zip_data, context):
        new_rev = context.get('rev', '{{rev}}')
        new_date = context.get('date', '{{date}}')
        updated = False
        for filename in zip_data.keys():
            if filename.endswith('.xml'):
                xml_content = zip_data[filename].decode('utf-8', errors='ignore')
                if '{{rev}}' in xml_content or '{{date}}' in xml_content:
                    updated_xml = xml_content.replace('{{rev}}', new_rev).replace('{{date}}', new_date)
                    zip_data[filename] = updated_xml.encode('utf-8')
                    updated = True
        return updated

    def _write_updated_docx(self, zip_data, output_path):
        output = BytesIO()
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as zip_out:
            for filename, content in zip_data.items():
                zip_out.writestr(filename, content)
        with open(output_path, 'wb') as f:
            f.write(output.getvalue())

    def _serve_docx_response(self, output_path):
        docx_file = open(output_path, 'rb')
        response = FileResponse(
            docx_file,
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        )
        response['Content-Disposition'] = 'inline; filename="template_panel.docx"'
        return response


# Manuscript Views
class ManuscriptSubmissionView(APIView):
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request, *args, **kwargs):
        user = request.user
        title = request.data.get('title')
        description = request.data.get('description', '').strip()
        pdf = request.FILES.get('pdf')

        if not title or not pdf:
            return JsonResponse({'error': 'Title and PDF file are required.'}, status=400)

        # Optional repository metadata. Students cannot self-set approval state.
        keywords = (request.data.get('keywords') or '').strip()[:500]
        category = (request.data.get('category') or '').strip()[:255]
        department = (request.data.get('department') or '').strip()
        program = (request.data.get('program') or '').strip()

        year_completed = request.data.get('year_completed')
        if year_completed:
            try:
                year_completed = int(year_completed)
            except (TypeError, ValueError):
                return JsonResponse({'error': 'year_completed must be a number.'}, status=400)
        else:
            year_completed = None

        visibility = (request.data.get('visibility') or 'institution').strip()
        valid_visibility = {choice[0] for choice in Manuscript.VISIBILITY_CHOICES}
        if visibility not in valid_visibility:
            return JsonResponse({'error': 'Invalid visibility value.'}, status=400)

        allow_download = str(request.data.get('allow_download', 'false')).lower() in ('1', 'true', 'yes', 'on')

        # Link the final defense record, optional manual ID first.
        application = None
        application_id = request.data.get('applicationID') or request.data.get('application_id')
        if application_id:
            application = ApplicationDefense.objects.filter(
                applicationID=application_id,
                user=user,
            ).first()
            if not application:
                return JsonResponse({'error': 'Final defense application not found for this user.'}, status=400)
        else:
            application = find_final_defense_application(user, title)
            if application and not department:
                department = application.department or ''

        if not application:
            return JsonResponse({
                'error': 'An approved Final Defense application is required before manuscript submission.',
                'code': 'final_defense_required',
            }, status=403)
        if stage_of(application) != 'final':
            return JsonResponse({
                'error': 'The linked defense application must be for the Final Defense stage.',
                'code': 'final_defense_required',
            }, status=400)
        if 'final' not in approved_stages(user, application):
            return JsonResponse({
                'error': 'Final Defense must be approved before the manuscript can be submitted.',
                'code': 'final_defense_not_approved',
            }, status=403)

        if not year_completed and application:
            year_completed = application.created_at.year

        manuscript = Manuscript.objects.create(
            user=user,
            title=title,
            description=description,
            pdf=pdf,
            status=Manuscript.STATUS_CHOICES[0][0],  # always pending on upload
            keywords=keywords,
            category=category,
            department=department,
            program=program,
            year_completed=year_completed,
            visibility=visibility,
            allow_download=allow_download,
            application=application,
        )

        return JsonResponse({
            'message': 'Manuscript submitted successfully',
            'manuscriptID': manuscript.manuscriptID,
            'title': manuscript.title,
            'description': manuscript.description,
            'status': manuscript.status,
            'created_at': manuscript.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        }, status=201)

    def get(self, request, *args, **kwargs):
        # Backwards-compatible endpoint: only APPROVED, visible manuscripts are returned.
        search_query = request.GET.get('q', '').strip()
        manuscripts = repository_queryset(request.user)

        if search_query:
            manuscripts = search_repository(manuscripts, search_query)

        manuscripts = manuscripts.distinct().order_by('-published_at', '-created_at')

        data = [{
            'manuscriptID': manuscript.manuscriptID,
            'title': manuscript.title,
            'description': manuscript.description,
            'authors': get_author_names(manuscript),
            'adviser': get_adviser_name(manuscript),
            'panel_members': get_panel_member_names(manuscript),
            'department': manuscript.department,
            'program': manuscript.program,
            'year_completed': manuscript.year_completed or manuscript.created_at.year,
            'keywords': [k.strip() for k in (manuscript.keywords or '').split(',') if k.strip()],
            'status': manuscript.status,
            'visibility': manuscript.visibility,
            'allow_download': manuscript.allow_download,
            'approved_at': manuscript.approved_at.strftime('%Y-%m-%d %H:%M:%S') if manuscript.approved_at else None,
            'published_at': manuscript.published_at.strftime('%Y-%m-%d %H:%M:%S') if manuscript.published_at else None,
            'created_at': manuscript.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        } for manuscript in manuscripts]

        return JsonResponse(data, safe=False, status=200)


class ManuscriptPdfView(APIView):
    def get(self, request, manuscript_id, *args, **kwargs):
        try:
            manuscript = Manuscript.objects.get(id=manuscript_id)
            pdf_path = manuscript.pdf.path
            response = FileResponse(open(pdf_path, 'rb'), content_type='application/pdf')
            response['Content-Disposition'] = 'inline; filename="manuscript.pdf"'
            return response
        except Manuscript.DoesNotExist:
            raise Http404('Manuscript not found.')


# Research Repository Views
class ResearchRepositoryListView(APIView):
    """Approved, visibility-filtered repository listing."""

    def get(self, request, *args, **kwargs):
        manuscripts = repository_queryset(request.user)
        manuscripts = apply_repository_filters(manuscripts, request.GET)
        manuscripts = apply_repository_sort(manuscripts, request.GET.get('sort'))

        use_pagination = request.GET.get('page') or request.GET.get('page_size') or request.GET.get('paginated')
        if use_pagination:
            items, meta = paginate_queryset(
                manuscripts,
                request.GET.get('page'),
                request.GET.get('page_size'),
            )
            serializer = ManuscriptRepositorySerializer(items, many=True)
            return Response({**meta, 'results': serializer.data}, status=200)

        # Backward-compatible plain array response.
        serializer = ManuscriptRepositorySerializer(manuscripts, many=True)
        return Response(serializer.data, status=200)


class ManuscriptRepositoryDetailView(APIView):
    """Single approved manuscript detail (metadata only)."""

    def get(self, request, manuscript_id, *args, **kwargs):
        try:
            manuscript = Manuscript.objects.select_related(
                'user', 'application', 'application__adviser',
                'application__panel_chair', 'application__panel1',
                'application__panel2', 'application__panel3',
            ).get(manuscriptID=manuscript_id)
        except Manuscript.DoesNotExist:
            raise Http404('Manuscript not found.')

        #restricted = unauthorized users
        if manuscript.status != 'approved' or not can_view_manuscript(request.user, manuscript):
            raise Http404('Manuscript not found.')

        Manuscript.objects.filter(manuscriptID=manuscript.manuscriptID).update(view_count=F('view_count') + 1)
        manuscript.view_count = (manuscript.view_count or 0) + 1

        serializer = ManuscriptRepositorySerializer(manuscript)
        data = dict(serializer.data)
        data['is_bookmarked'] = ManuscriptBookmark.objects.filter(
            user=request.user, manuscript_id=manuscript.manuscriptID
        ).exists()
        return Response(data, status=200)


class ManuscriptPreviewView(APIView):
    """Protected inline PDF preview for approved, visible manuscripts."""

    permission_classes = [IsAuthenticated]

    def get(self, request, manuscript_id, *args, **kwargs):
        try:
            manuscript = Manuscript.objects.select_related(
                'user', 'application', 'application__adviser',
                'application__panel_chair', 'application__panel1',
                'application__panel2', 'application__panel3',
            ).get(manuscriptID=manuscript_id)
        except Manuscript.DoesNotExist:
            raise Http404('Manuscript not found.')

        if manuscript.status != 'approved' or not can_view_manuscript(request.user, manuscript):
            raise Http404('Manuscript not found.')

        if not manuscript.pdf:
            raise Http404('Manuscript file not found.')

        try:
            file_handle = manuscript.pdf.open('rb')
        except (FileNotFoundError, OSError, ValueError):
            raise Http404('Manuscript file not found.')

        filename = os.path.basename(manuscript.pdf.name) or f'manuscript-{manuscript.manuscriptID}.pdf'
        response = FileResponse(file_handle, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        response['X-Content-Type-Options'] = 'nosniff'
        return response


class ManuscriptDownloadView(APIView):
    """Protected PDF download for approved, visible manuscripts with download enabled."""

    permission_classes = [IsAuthenticated]

    def get(self, request, manuscript_id, *args, **kwargs):
        try:
            manuscript = Manuscript.objects.select_related(
                'user', 'application', 'application__adviser',
                'application__panel_chair', 'application__panel1',
                'application__panel2', 'application__panel3',
            ).get(manuscriptID=manuscript_id)
        except Manuscript.DoesNotExist:
            raise Http404('Manuscript not found.')

        if manuscript.status != 'approved' or not can_view_manuscript(request.user, manuscript):
            raise Http404('Manuscript not found.')

        if not manuscript.allow_download:
            return JsonResponse({'error': 'Download is not permitted for this manuscript.'}, status=403)

        if not manuscript.pdf:
            raise Http404('Manuscript file not found.')

        try:
            file_handle = manuscript.pdf.open('rb')
        except (FileNotFoundError, OSError, ValueError):
            raise Http404('Manuscript file not found.')

        Manuscript.objects.filter(manuscriptID=manuscript.manuscriptID).update(
            download_count=F('download_count') + 1
        )

        filename = os.path.basename(manuscript.pdf.name) or f'manuscript-{manuscript.manuscriptID}.pdf'
        response = FileResponse(file_handle, as_attachment=True, filename=filename, content_type='application/pdf')
        response['X-Content-Type-Options'] = 'nosniff'
        return response


class ManuscriptRelatedView(APIView):
    """Related approved manuscripts (visibility-filtered)."""

    permission_classes = [IsAuthenticated]

    def get(self, request, manuscript_id, *args, **kwargs):
        try:
            manuscript = Manuscript.objects.get(manuscriptID=manuscript_id)
        except Manuscript.DoesNotExist:
            raise Http404('Manuscript not found.')

        if manuscript.status != 'approved' or not can_view_manuscript(request.user, manuscript):
            raise Http404('Manuscript not found.')

        related = get_related_manuscripts(request.user, manuscript)
        serializer = ManuscriptRepositorySerializer(related, many=True)
        return Response(serializer.data, status=200)


class BookmarkListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        bookmarks = ManuscriptBookmark.objects.filter(user=request.user).select_related(
            'manuscript', 'manuscript__user', 'manuscript__application',
            'manuscript__application__adviser', 'manuscript__application__panel_chair',
            'manuscript__application__panel1', 'manuscript__application__panel2',
            'manuscript__application__panel3',
        ).order_by('-created_at')
        # Only return manuscripts still visible/approved.
        manuscripts = [b.manuscript for b in bookmarks if b.manuscript.status == 'approved' and can_view_manuscript(request.user, b.manuscript)]
        serializer = ManuscriptRepositorySerializer(manuscripts, many=True)
        return Response(serializer.data, status=200)

    def post(self, request, *args, **kwargs):
        manuscript_id = request.data.get('manuscriptID') or request.data.get('manuscript_id')
        if not manuscript_id:
            return JsonResponse({'error': 'manuscriptID is required.'}, status=400)
        try:
            manuscript = Manuscript.objects.get(manuscriptID=manuscript_id)
        except Manuscript.DoesNotExist:
            raise Http404('Manuscript not found.')
        if manuscript.status != 'approved' or not can_view_manuscript(request.user, manuscript):
            raise Http404('Manuscript not found.')
        obj, created = ManuscriptBookmark.objects.get_or_create(user=request.user, manuscript=manuscript)
        return Response({'bookmarked': True, 'created': created, 'manuscriptID': manuscript.manuscriptID}, status=200)


class BookmarkDeleteView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, manuscript_id, *args, **kwargs):
        ManuscriptBookmark.objects.filter(user=request.user, manuscript_id=manuscript_id).delete()
        return Response({'bookmarked': False, 'manuscriptID': manuscript_id}, status=200)


class ManuscriptReviewView(APIView):
    """Officially approve / reject / request-revision a manuscript."""
    permission_classes = [IsAuthenticated]

    def post(self, request, manuscript_id, *args, **kwargs):
        user = request.user

        try:
            manuscript = Manuscript.objects.select_related(
                'user', 'application', 'application__adviser',
                'application__panel_chair', 'application__panel1',
                'application__panel2', 'application__panel3',
            ).get(manuscriptID=manuscript_id)
        except Manuscript.DoesNotExist:
            raise Http404('Manuscript not found.')

        if not can_approve_manuscript(user, manuscript):
            return JsonResponse({'error': 'You are not authorized to review this manuscript. Academic decisions are limited to assigned faculty or assigned faculty.'}, status=403)

        review_status = (request.data.get('status') or '').strip()
        comments = (request.data.get('comments') or '').strip()

        if review_status not in REVIEW_DECISIONS:
            return JsonResponse({
                'error': "status must be one of: 'approved', 'rejected', 'revision_required'."
            }, status=400)

        application = manuscript.application
        if review_status == 'approved' and application is not None:
            clearance = getattr(application, 'clearance', None)
            if not clearance or not clearance.granted_at:
                return JsonResponse({
                    'error': 'Departmental clearance is required before publication.'
                }, status=409)
            if application.revision_items.filter(panel_verified=False).exists():
                return JsonResponse({
                    'error': 'All revision requirements must be verified by the panel before publication.'
                }, status=409)

        review, manuscript = record_manuscript_review(
            manuscript=manuscript,
            status=review_status,
            actor=user,
            comments=comments,
        )
        log_audit(
            user,
            'manuscript.review',
            target=manuscript,
            summary=f'Manuscript {review_status}.',
            metadata={'status': review_status, 'reviewID': review.reviewID},
            request=request,
        )

        return JsonResponse({
            'message': f'Manuscript {review_status}.',
            'manuscriptID': manuscript.manuscriptID,
            'status': manuscript.status,
            'reviewID': review.reviewID,
            'reviewed_by': getattr(review.reviewed_by, 'email', None),
            'reviewed_at': review.reviewed_at.strftime('%Y-%m-%d %H:%M:%S') if review.reviewed_at else None,
        }, status=200)


class ManuscriptAdminListView(APIView):
    """List manuscripts for review/management (academic administration / monitoring)."""

    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        user = request.user
        if not can_administer_academics(user):
            return JsonResponse({'error': 'Not authorized to manage manuscripts.'}, status=403)

        qs = Manuscript.objects.select_related(
            'user', 'application', 'application__adviser',
            'application__panel_chair', 'application__panel1',
            'application__panel2', 'application__panel3',
        ).all()

        status_filter = (request.GET.get('status') or '').strip()
        if status_filter:
            qs = qs.filter(status=status_filter)
        q = (request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(title__icontains=q)
                | Q(description__icontains=q)
                | Q(keywords__icontains=q)
                | Q(category__icontains=q)
                | Q(user__first_name__icontains=q)
                | Q(user__last_name__icontains=q)
                | Q(user__email__icontains=q)
            )

        qs = qs.order_by('-created_at')

        data = []
        for m in qs:
            item = ManuscriptRepositorySerializer(m).data
            item['created_at'] = m.created_at.strftime('%Y-%m-%d %H:%M:%S') if m.created_at else None
            item['submitted_by'] = getattr(m.user, 'email', None)
            data.append(item)
        return Response(data, status=200)


# Panel / Faculty Review Views
class FacultyQueueView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        user = request.user
        if not (has_role(user, 'panel') or can_administer_academics(user)):
            return JsonResponse({'error': 'Faculty or academic administrator access required.'}, status=403)
        return Response(get_faculty_queue(user), status=200)


class FacultyApplicationReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        app_type = (request.data.get('type') or '').strip()
        obj_id = request.data.get('id')
        review_status = (request.data.get('status') or '').strip()
        comments = (request.data.get('comments') or '').strip()
        committee_decision = bool(request.data.get('committee_decision'))

        if review_status not in REVIEW_DECISIONS:
            return JsonResponse({'error': "status must be one of: 'approved', 'rejected', 'revision_required'."}, status=400)
        if not obj_id:
            return JsonResponse({'error': 'id is required.'}, status=400)

        try:
            if app_type == 'panel_nomination':
                obj = PanelApplication.objects.select_related('adviser', 'panel_chair', 'panel1', 'panel2', 'panel3').get(panelID=obj_id)
            else:
                obj = ApplicationDefense.objects.select_related('adviser', 'panel_chair', 'panel1', 'panel2', 'panel3').get(applicationID=obj_id)
        except (PanelApplication.DoesNotExist, ApplicationDefense.DoesNotExist):
            raise Http404('Application not found.')

        if committee_decision and not is_committee_chair_for(request.user, obj):
            return JsonResponse({'error': 'Only the assigned Committee Chairperson can record a formal committee outcome.'}, status=403)

        if not can_review_application(request.user, obj):
            return JsonResponse({'error': 'You are not authorized to review this application. Academic decisions are limited to assigned faculty.'}, status=403)

        from .services import committee_review_completeness
        completeness = committee_review_completeness(obj)
        is_chair = is_committee_chair_for(request.user, obj)
        formal = bool(committee_decision or is_chair)

        # Panel nomination decisions must follow the centralized workflow order:
        # Adviser review first, then Department Head final approval.
        if app_type == 'panel_nomination':
            from .workflow_services import (
                WorkflowError, adviser_review_nomination, department_head_review_nomination,
            )
            try:
                if not formal:
                    return JsonResponse({'error': 'Informal legacy reviews are disabled. Use the formal Adviser/Panel/Department Head workflow.'}, status=403)
                else:
                    if review_status == 'approved':
                        # Final nomination approval is DH-only and requires adviser/invitation flow.
                        obj = department_head_review_nomination(obj, request.user, 'approved', comments)
                    elif can_manage_department(request.user, obj.department) and obj.status in ('adviser_approved', 'panel_invited'):
                        obj = department_head_review_nomination(obj, request.user, review_status, comments)
                    else:
                        # Adviser (or authorized legacy reviewer) handles pre-DH decisions.
                        obj = adviser_review_nomination(obj, request.user, review_status, comments)
                    review = record_application_review(obj, review_status, request.user, comments, committee_decision=committee_decision)
            except WorkflowError as exc:
                return JsonResponse({'error': exc.message, 'code': exc.code}, status=409 if exc.code in ('locked','conflict') else 403 if exc.code=='forbidden' else 400)
        else:
            # Defense decisions must go through the formal chain service
            # (endorsement -> assigned panelist + signature -> DH -> Dean).
            if not formal:
                return JsonResponse({'error': 'Informal legacy reviews are disabled. Use the formal panel review workflow.'}, status=403)
            from .workflow_services import WorkflowError, record_panel_decision
            try:
                review, obj = record_panel_decision(
                    obj, request.user, review_status, comments=comments, reason=comments,
                )
            except WorkflowError as exc:
                return JsonResponse({'error': exc.message, 'code': exc.code}, status=409 if exc.code in ('locked','conflict') else 403 if exc.code=='forbidden' else 400)
        log_audit(
            request.user,
            'application.committee_decision' if (committee_decision or is_chair) else 'application.review',
            target=obj,
            summary=f'Application {review_status}.' + (' (committee decision)' if committee_decision or is_chair else ''),
            metadata={'type': app_type, 'status': review_status, 'reviewID': getattr(review, 'reviewID', getattr(review, 'approvalID', None)), 'committee_chair': is_chair, 'committee_decision': committee_decision or is_chair, 'completeness': completeness},
            request=request,
        )
        return JsonResponse({
            'message': f'Application {review_status}.',
            'id': obj_id,
            'type': app_type,
            'status': review_status,
            'reviewID': getattr(review, 'reviewID', getattr(review, 'approvalID', None)),
            'committee_decision': committee_decision or is_chair,
            'completeness': completeness,
        }, status=200)


# Utility Views
class AuditLogListView(APIView):
    """Audit trail. Consolidated Admin has full monitoring visibility."""
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        if not can_administer_academics(request.user):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        qs = AuditLog.objects.select_related('actor').all()
        action = (request.GET.get('action') or '').strip()
        if action:
            qs = qs.filter(action__icontains=action)
        target_id = (request.GET.get('target_id') or '').strip()
        if target_id:
            qs = qs.filter(
                Q(target_id=target_id)
                | Q(metadata__userID=target_id)
                | Q(summary__icontains=target_id)
            )
        limit = min(max(int(request.GET.get('limit') or 100), 1), 500)
        qs = qs.order_by('-created_at')[:limit]
        return Response(AuditLogSerializer(qs, many=True).data, status=200)


class WorkflowConfigView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        if not can_administer_academics(request.user):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        return Response(get_workflow_config(), status=200)


class DocumentCountView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        # Backward-compatible file counts.
        generated_docs_path = os.path.join(settings.MEDIA_ROOT, 'generated_documents')
        manuscripts_path = os.path.join(settings.MEDIA_ROOT, 'manuscripts')
        try:
            generated_docs_count = len([f for f in os.listdir(generated_docs_path) if os.path.isfile(os.path.join(generated_docs_path, f))])
        except Exception:
            generated_docs_count = 0
        try:
            manuscripts_count = len([f for f in os.listdir(manuscripts_path) if os.path.isfile(os.path.join(manuscripts_path, f))])
        except Exception:
            manuscripts_count = 0

        # Operational research stats (for academic administration monitoring).
        if not can_administer_academics(request.user):
            return JsonResponse({
                'generated_documents_count': generated_docs_count,
                'manuscripts_count': manuscripts_count,
            }, status=200)

        app_qs = ApplicationDefense.objects.all()
        panel_qs = PanelApplication.objects.all()
        manuscript_qs = Manuscript.objects.all()
        pending_reviews = SubmissionReview.objects.filter(status='pending').count()
        return JsonResponse({
            'generated_documents_count': generated_docs_count,
            'manuscripts_count': manuscripts_count,
            'research_groups': panel_qs.values('research_title').distinct().count() or app_qs.values('research_title').distinct().count(),
            'pending_reviews': pending_reviews,
            'completed_defenses': app_qs.filter(defense_type='final').count(),
            'published_manuscripts': manuscript_qs.filter(status='approved').count(),
            'stages': {
                'concept': app_qs.filter(defense_type='concept').count(),
                'proposal': app_qs.filter(defense_type='proposal').count(),
                'final_defense': app_qs.filter(defense_type='final').count(),
                'manuscript': manuscript_qs.count(),
            },
        }, status=200)


class ListDocumentFilesView(APIView):
    def get(self, request, *args, **kwargs):
        base_generated_documents_path = os.path.join(settings.MEDIA_ROOT, 'generated_documents')
        base_manuscripts_path = os.path.join(settings.MEDIA_ROOT, 'manuscripts')

        generated_documents_files = self._list_files(base_generated_documents_path)
        manuscripts_files = self._list_files(base_manuscripts_path)

        return JsonResponse({
            'generated_documents_files': generated_documents_files,
            'manuscripts_files': manuscripts_files,
        })

    def _list_files(self, directory_path):
        if os.path.exists(directory_path):
            return [
                file for file in os.listdir(directory_path)
                if os.path.isfile(os.path.join(directory_path, file))
            ]
        return []


class AccountTemplateView(APIView):
    """Download the canonical CSV template for high-volume account imports."""
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        from .services import can_manage_accounts
        if not can_manage_accounts(request.user):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        response = HttpResponse(accounts_admin.csv_template(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="rkive-account-template.csv"'
        return response


class AccountImportView(APIView):
    """Preview and commit CSV account imports with row-level validation."""
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request, *args, **kwargs):
        from .services import can_import_accounts
        if not can_import_accounts(request.user):
            return JsonResponse({'error': 'Only an Admin may import accounts.'}, status=403)

        action = (request.data.get('action') or 'preview').strip().lower()
        upload = request.FILES.get('file')
        content = request.data.get('content')
        rows = request.data.get('rows')
        if upload is not None:
            rows, parse_errors = accounts_admin.parse_csv(upload.read())
        elif rows is not None:
            if isinstance(rows, str):
                rows, parse_errors = accounts_admin.parse_csv(rows)
            elif isinstance(rows, list):
                parse_errors = []
            else:
                rows, parse_errors = [], ['rows must be a list.']
        else:
            rows, parse_errors = accounts_admin.parse_csv(content)

        if parse_errors:
            return JsonResponse({'rows': [], 'errors': parse_errors}, status=400)

        validated = accounts_admin.validate_rows(rows, request.user)
        if action != 'commit':
            return Response({
                'rows': validated,
                'summary': {
                    'total': len(validated),
                    'valid': sum(1 for row in validated if row['status'] == 'valid'),
                    'invalid': sum(1 for row in validated if row['status'] == 'invalid'),
                },
                'headers': accounts_admin.CSV_HEADERS,
            })

        results = []
        for row in validated:
            if row['status'] != 'valid':
                results.append(row)
                continue
            user, error = accounts_admin.create_account(row, request.user, request=request)
            item = dict(row)
            if error:
                item.update({'status': 'failed', 'errors': [error]})
            else:
                item.update({
                    'status': 'success',
                    'userID': user.userID,
                    'role_label': row.get('role_label') or row['account_type'],
                })
            results.append(item)
        return Response({
            'rows': results,
            'summary': {
                'total': len(results),
                'created': sum(1 for row in results if row['status'] == 'success'),
                'failed': sum(1 for row in results if row['status'] != 'success'),
            },
        })


class ListUsersView(APIView):
    """Account administration with department-scoped Department Heads.

    The consolidated Admin role keeps full account-administration control
    (including privileged role assignment as a system-management act);
    Admin has no academic approval authority. Department Heads may manage
    only their own department's student/panel accounts and can never grant
    privileged roles. The removed Superadmin role cannot be granted.
    """
    permission_classes = [IsAuthenticated]

    VALID_TYPES = ('student', 'panel', 'department_head', 'dean', 'admin')
    DEPARTMENT_TYPES = ('student', 'panel')
    # Privileged roles can only be granted by an Admin. In particular,
    # 'dean' (final defense approver) can never be self-assigned by a
    # Department Head through account management.
    PRIVILEGED_TYPES = ('admin', 'department_head', 'dean')
    ROLE_FIELDS = {
        'account_type', 'department', 'is_staff', 'is_superuser', 'is_dean',
        'is_headdept', 'is_department_head', 'is_faculty', 'is_student',
        'password', 'repassword',
    }

    def _is_root(self, user):
        # Consolidated Admin (legacy superuser/staff accounts included).
        return is_admin(user)

    def _is_head(self, user):
        return is_department_head(user)

    def _is_admin(self, user):
        return is_admin(user)

    def _raw_department(self, user):
        raw = (getattr(user, 'department', '') or '').strip()
        if raw:
            return raw
        faculty = get_faculty_profile(user)
        return (getattr(faculty, 'department', '') or '').strip()

    def _department_values(self, user):
        values = []
        direct = (getattr(user, 'department', '') or '').strip()
        if direct:
            values.append(direct)
        faculty = get_faculty_profile(user)
        faculty_department = (getattr(faculty, 'department', '') or '').strip()
        if faculty_department:
            values.append(faculty_department)
        return values

    def _in_scope(self, actor, target):
        own = user_department(actor)
        if not own:
            return False
        departments = list(Department.objects.all())
        return any(
            departments_match(own, value, departments)
            for value in self._department_values(target)
        )

    def _validate_department(self, department):
        """Reject departments that match no Department record, when records exist.

        Matching is canonical (name, code, or legacy program code such as
        ``BSIT`` for Information Technology), so stored legacy labels remain
        valid. When no Department records exist (legacy/test databases) the
        historical free-text behaviour is preserved.
        """
        if not (department or '').strip():
            return None
        departments = list(Department.objects.all())
        if not departments:
            return None
        if any(departments_match(department, record.name, departments) for record in departments):
            return None
        return JsonResponse(
            {'error': 'Department does not match an existing department record.'},
            status=400,
        )

    @staticmethod
    def _is_privileged(target):
        from . import rbac
        return bool(
            getattr(target, 'is_staff', False)
            or getattr(target, 'is_superuser', False)
            or rbac.has_any_role(target, 'department_head', 'dean')
            or getattr(target, 'is_dean', False)
        )

    def _serialize(self, user):
        from . import rbac
        from .workflow_services import panel_registration_eligibility
        roles = sorted(rbac.get_assigned_roles(user))
        return {
            'userID': user.userID,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'email': user.email,
            'is_active': user.is_active,
            'is_staff': user.is_staff,
            'is_superuser': user.is_superuser,
            'is_dean': 'dean' in roles,
            'is_headdept': 'department_head' in roles,
            'is_department_head': 'department_head' in roles,
            'department': user.department,
            'department_normalized': user_department(user),
            'is_faculty': 'panel' in roles,
            'is_student': 'student' in roles,
            'is_panel': 'panel' in roles,
            'account_type': get_account_type(user),
            'role': get_account_type(user),
            'roles': roles,
            'role_details': rbac.serialize_role_assignments(user),
            'permissions': sorted(rbac.get_permissions(user)),
            'program_scope': getattr(user, 'program_scope', None) or [],
            'role_needs_review': bool(getattr(user, 'role_needs_review', False)),
            'registration_status': getattr(user, 'registration_status', '') or 'draft',
            'registration_legacy_exempt': bool(getattr(user, 'registration_legacy_exempt', False)),
            'panel_registration_eligibility': panel_registration_eligibility(user),
        }

    def _apply_account_type(self, user, account_type):
        account_type = normalize_account_type(account_type)
        user.account_type = account_type
        user.is_staff = account_type == 'admin'
        user.is_superuser = False
        is_head = account_type == 'department_head'
        user.is_department_head = is_head
        user.is_headdept = is_head
        user.is_faculty = account_type == 'panel'
        user.is_student = account_type == 'student'
        user.is_dean = account_type == 'dean'

    @staticmethod
    def _normalize_role_specs(raw_roles):
        from . import rbac
        specs = []
        if isinstance(raw_roles, str):
            raw_roles = [part.strip() for part in raw_roles.replace(';', ',').split(',') if part.strip()]
        if not isinstance(raw_roles, list):
            raise ValueError('roles must be a list.')
        seen = set()
        for item in raw_roles:
            if isinstance(item, str):
                role = normalize_account_type(item)
                expires_at = None
            elif isinstance(item, dict):
                role = normalize_account_type(item.get('role') or item.get('account_type'))
                expires_at = item.get('expires_at', item.get('expiration'))
                if expires_at not in (None, ''):
                    expires_at = rbac.parse_expires_at(expires_at)
                    if expires_at <= timezone.now():
                        raise ValueError('Expiration must be in the future.')
            else:
                raise ValueError('Invalid role entry.')
            if role not in rbac.FACULTY_ROLES:
                raise ValueError('Only panel, department_head and dean roles can be assigned together.')
            if role in seen:
                continue
            seen.add(role)
            specs.append({'role': role, 'expires_at': expires_at})
        return specs

    def get(self, request, *args, **kwargs):
        actor = request.user
        if not (self._is_root(actor) or self._is_admin(actor) or self._is_head(actor)):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        departments = list(Department.objects.all())
        users = User.objects.select_related('faculty_profile').order_by('userID')

        query = (request.GET.get('search') or '').strip()
        if query:
            users = users.filter(
                Q(first_name__icontains=query) | Q(last_name__icontains=query)
                | Q(email__icontains=query)
            )
        program = (request.GET.get('program') or '').strip()
        if program:
            users = users.filter(program_scope__icontains=program)
        status = (request.GET.get('status') or '').strip().lower()
        if status in ('active', 'inactive'):
            users = users.filter(is_active=(status == 'active'))
        users = list(users.distinct())

        if self._is_head(actor):
            if not user_department(actor):
                return JsonResponse({'error': 'No department is assigned to your account.'}, status=403)
            own_department = self._raw_department(actor)
            users = [
                user for user in users
                if any(
                    departments_match(own_department, value, departments)
                    for value in self._department_values(user)
                )
            ]
        # Role filtering uses the canonical role resolution (stored type
        # wins, legacy flags resolve default student records), so legacy
        # flag-only panel/admin accounts are not missed by exact stored
        # account_type matching.
        role = normalize_account_type(request.GET.get('role') or request.GET.get('account_type'))
        if role:
            from . import rbac
            users = [user for user in users if role in rbac.get_assigned_roles(user)]
        # Department filtering is canonical too: a stored legacy code such
        # as BSIT matches the Information Technology department filter.
        department = (request.GET.get('department') or '').strip()
        if department:
            users = [
                user for user in users
                if any(
                    departments_match(department, value, departments)
                    for value in self._department_values(user)
                )
            ]
        return Response([self._serialize(u) for u in users])

    def post(self, request, *args, **kwargs):
        actor = request.user
        if not can_create_department_accounts(actor):
            return JsonResponse({'error': 'Only an Admin or Department Head may create accounts.'}, status=403)
        root = self._is_root(actor)
        head = self._is_head(actor)
        data = request.data

        email = (data.get('email') or '').strip()
        if not email:
            return JsonResponse({'error': 'Email is required.'}, status=400)
        if User.objects.filter(email__iexact=email).exists():
            return JsonResponse({'error': 'Email already exists.'}, status=400)
        if PendingRegistration.open_applications().filter(email__iexact=email).exists():
            return JsonResponse({'error': 'This email is awaiting academic approval.'}, status=400)
        activation_required = bool(data.get('activation_required'))
        password = (data.get('password') or '').strip() or None
        repassword = (data.get('repassword') or '').strip() or None
        if password or repassword:
            if not password or password != repassword:
                return JsonResponse({'error': 'Password validation failed.'}, status=400)
        elif not activation_required:
            return JsonResponse({'error': 'A password is required when the activation email is disabled.'}, status=400)

        from . import rbac
        raw_account_type = (data.get('account_type') or '').strip().lower()
        if raw_account_type == 'superadmin':
            return JsonResponse({'error': 'The Superadmin role was removed. Create an Admin account instead.'}, status=403)
        role_specs = None
        if 'roles' in data:
            try:
                role_specs = self._normalize_role_specs(data.get('roles'))
            except ValueError as exc:
                return JsonResponse({'error': str(exc)}, status=400)
        if raw_account_type in ('student', 'admin'):
            if role_specs:
                return JsonResponse({'error': 'Student and Admin accounts cannot hold faculty roles.'}, status=400)
            account_type = normalize_account_type(raw_account_type)
        elif role_specs is not None:
            if not role_specs and not raw_account_type:
                account_type = 'student'
            elif raw_account_type:
                account_type = normalize_account_type(raw_account_type)
                if account_type not in rbac.FACULTY_ROLES:
                    return JsonResponse({'error': 'Invalid account type.'}, status=400)
            else:
                account_type = sorted((spec['role'] for spec in role_specs), key=lambda r: {'dean': 0, 'department_head': 1, 'panel': 2}.get(r, 9))[0]
        else:
            account_type = normalize_account_type(raw_account_type or 'student')
            if account_type in rbac.FACULTY_ROLES:
                role_specs = [{'role': account_type, 'expires_at': None}]
        if account_type not in self.VALID_TYPES:
            return JsonResponse({'error': 'Invalid account type.'}, status=400)
        if role_specs:
            requested_roles = {spec['role'] for spec in role_specs}
            if 'dean' in requested_roles and not root:
                return JsonResponse({'error': 'Only an Admin may create Dean accounts.'}, status=403)
            if not root and requested_roles - {'panel'}:
                return JsonResponse({'error': 'Department Heads cannot create Admin, Department Head or Dean accounts.'}, status=403)
        if not root and account_type in self.PRIVILEGED_TYPES:
            return JsonResponse({'error': 'Department Heads cannot create Admin, Department Head or Dean accounts.'}, status=403)
        if not root and account_type not in self.DEPARTMENT_TYPES:
            return JsonResponse({'error': 'Invalid department account type.'}, status=403)

        department = (data.get('department') or '').strip()
        department_records = list(Department.objects.all())
        if head:
            own_department = self._raw_department(actor)
            if not own_department:
                return JsonResponse({'error': 'No department is assigned to your account.'}, status=403)
            if department and not departments_match(department, own_department, department_records):
                return JsonResponse({'error': 'You may only create accounts in your own department.'}, status=403)
            department = department or own_department
        elif not root:
            return JsonResponse({'error': 'Not authorized to create accounts.'}, status=403)
        invalid_department = self._validate_department(department)
        if invalid_department is not None:
            return invalid_department

        programs = data.get('program_scope') or []
        if isinstance(programs, str):
            programs = [part.strip() for part in programs.replace('|', ';').split(';') if part.strip()]
        user = User(
            first_name=(data.get('first_name') or '').strip(),
            last_name=(data.get('last_name') or '').strip(),
            email=email,
            department=department,
            program_scope=programs,
            is_active=bool(data.get('is_active', True)),
        )
        self._apply_account_type(user, account_type)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        if activation_required:
            user.is_active = False
        with transaction.atomic():
            user.save()
            if role_specs and account_type in rbac.FACULTY_ROLES:
                if role_specs:
                    rbac.set_user_roles(user, role_specs, actor=actor, reason='Account creation', request=request)
                else:
                    rbac.set_user_roles(user, [], actor=actor, reason='Account creation', request=request)
            faculty = ensure_faculty_profile(user)
            panel_registration = (
                accounts_admin.provision_admin_panel_registration(user, actor, request=request)
                if root and 'panel' in rbac.get_active_roles(user) else None
            )
        if activation_required:
            from djoser.email import ActivationEmail
            try:
                ActivationEmail(context={'user': user}).send(to=[user.email])
            except Exception:
                pass
        log_audit(actor, 'user.create', target=user,
                  summary=f'Created {account_type} account {user.email}.',
                  metadata={
                      'account_type': account_type, 'roles': sorted(rbac.get_active_roles(user)),
                      'department': department,
                      'program_scope': programs, 'activation_required': activation_required,
                      'faculty_roster_id': faculty.facultyID if faculty else None,
                      'panel_registration_id': panel_registration.registrationID if panel_registration else None,
                      'registration_source': 'ADMIN_CREATED' if panel_registration else None,
                      'approval_method': 'admin_account_creation' if panel_registration else None,
                  }, request=request)
        return JsonResponse({'message': 'User created successfully', **self._serialize(user)}, status=201)

    def put(self, request, *args, **kwargs):
        from . import rbac
        actor = request.user
        if not (self._is_root(actor) or self._is_admin(actor) or self._is_head(actor)):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        try:
            user = User.objects.get(userID=kwargs.get('userID'))
        except User.DoesNotExist:
            return JsonResponse({'error': 'User not found.'}, status=404)

        root = self._is_root(actor)
        head = self._is_head(actor)
        admin = self._is_admin(actor)
        data = request.data
        role_fields = {'roles', 'revoke_roles', 'revoke_role', 'expires_at', 'expiration'}

        if admin and not root:
            disallowed = sorted(self.ROLE_FIELDS.union(role_fields).intersection(data.keys()))
            if disallowed:
                return JsonResponse({
                    'error': 'Admin may only edit basic profile fields.',
                    'fields': disallowed,
                }, status=403)
            if self._is_privileged(user):
                return JsonResponse({'error': 'Admin cannot edit privileged accounts.'}, status=403)
        elif head:
            if not user_department(actor):
                return JsonResponse({'error': 'No department is assigned to your account.'}, status=403)
            if not self._in_scope(actor, user):
                return JsonResponse({'error': 'You may only manage accounts in your own department.'}, status=403)
            if self._is_privileged(user):
                return JsonResponse({'error': 'Department Heads cannot edit privileged accounts.'}, status=403)
            legacy_fields = sorted({'is_staff', 'is_superuser', 'is_dean', 'is_headdept', 'is_department_head'}.intersection(data.keys()))
            if legacy_fields:
                return JsonResponse({'error': 'Role flags cannot be set directly.', 'fields': legacy_fields}, status=403)

        # Parse role payload before self-change checks.
        role_specs = None
        if 'roles' in data:
            try:
                role_specs = self._normalize_role_specs(data.get('roles'))
            except ValueError as exc:
                return JsonResponse({'error': str(exc)}, status=400)
        revoke_roles = []
        raw_revoke = data.get('revoke_roles', data.get('revoke_role'))
        if raw_revoke:
            if isinstance(raw_revoke, str):
                raw_revoke = [part.strip() for part in raw_revoke.replace(';', ',').split(',') if part.strip()]
            if not isinstance(raw_revoke, list):
                return JsonResponse({'error': 'revoke_roles must be a list.'}, status=400)
            for item in raw_revoke:
                r = normalize_account_type(item.get('role') if isinstance(item, dict) else item)
                if r not in rbac.FACULTY_ROLES:
                    return JsonResponse({'error': 'Invalid role to revoke.'}, status=400)
                revoke_roles.append(r)

        if head:
            forbidden_roles = set()
            if role_specs is not None:
                forbidden_roles |= {spec['role'] for spec in role_specs}
            forbidden_roles |= set(revoke_roles)
            if forbidden_roles - {'panel'}:
                return JsonResponse({'error': 'Department Heads cannot grant or revoke privileged faculty roles.'}, status=403)

        # An administrator may edit their own basic profile, but never their
        # own privileges or activation state (no self-promotion/lockout).
        if user.userID == getattr(actor, 'userID', None):
            if 'account_type' in data:
                requested_type = normalize_account_type((data.get('account_type') or '').strip().lower())
                if requested_type and requested_type != get_account_type(user):
                    return JsonResponse({'error': 'You cannot change your own role.'}, status=403)
            if role_specs is not None:
                requested_set = {spec['role'] for spec in role_specs}
                if requested_set != set(rbac.get_active_roles(user)):
                    return JsonResponse({'error': 'You cannot change your own roles.'}, status=403)
            if revoke_roles:
                return JsonResponse({'error': 'You cannot revoke your own roles.'}, status=403)
            for field in (
                'is_staff', 'is_superuser', 'is_dean', 'is_department_head',
                'is_headdept', 'is_faculty', 'is_student',
            ):
                if field in data and bool(data.get(field)) != bool(getattr(user, field, False)):
                    return JsonResponse({'error': 'You cannot change your own privileges.'}, status=403)
            if 'is_active' in data and not bool(data.get('is_active')):
                return JsonResponse({'error': 'You cannot deactivate your own account.'}, status=403)

        requested_panel = False
        role_change_requested = False
        if 'account_type' in data:
            raw_account_type = (data.get('account_type') or '').strip().lower()
            if raw_account_type == 'superadmin':
                return JsonResponse({'error': 'The Superadmin role was removed and cannot be granted.'}, status=403)
            account_type = normalize_account_type(raw_account_type)
            if account_type not in self.VALID_TYPES:
                return JsonResponse({'error': 'Invalid account type.'}, status=400)
            if account_type == 'dean' and not root:
                return JsonResponse({'error': 'Only an Admin may assign Dean access.'}, status=403)
            if not root and account_type in self.PRIVILEGED_TYPES:
                return JsonResponse({'error': 'You cannot grant Admin, Department Head or Dean access.'}, status=403)
            if head and account_type not in self.DEPARTMENT_TYPES:
                return JsonResponse({'error': 'Department Heads may only manage student and faculty accounts.'}, status=403)
            if account_type in ('student', 'admin'):
                if role_specs:
                    return JsonResponse({'error': 'Student and Admin accounts cannot hold faculty roles.'}, status=400)
                # Leaving the faculty account type clears faculty role assignments.
                if rbac.get_active_roles(user):
                    role_change_requested = True
                    role_specs = []
            else:
                role_change_requested = True
                existing_spec_by_role = {spec['role']: spec for spec in (role_specs or [])}
                if role_specs is None:
                    role_specs = [{'role': account_type, 'expires_at': data.get('expires_at')}]
                elif not role_specs:
                    role_specs = [{'role': account_type, 'expires_at': None}]
                elif account_type not in existing_spec_by_role:
                    role_specs.insert(0, {'role': account_type, 'expires_at': None})
                if any(spec['role'] == 'dean' for spec in role_specs) and not root:
                    return JsonResponse({'error': 'Only an Admin may assign Dean access.'}, status=403)
                if not root and {spec['role'] for spec in role_specs} - {'panel'}:
                    return JsonResponse({'error': 'You cannot grant Admin, Department Head or Dean access.'}, status=403)
                requested_panel = any(spec['role'] == 'panel' for spec in role_specs)
            self._apply_account_type(user, account_type)
        elif role_specs is not None:
            requested_roles = {spec['role'] for spec in role_specs}
            if 'dean' in requested_roles and not root:
                return JsonResponse({'error': 'Only an Admin may assign Dean access.'}, status=403)
            if not root and requested_roles - {'panel'}:
                return JsonResponse({'error': 'You cannot grant Admin, Department Head or Dean access.'}, status=403)
            existing_faculty = normalize_account_type(getattr(user, 'account_type', '')) in rbac.FACULTY_ROLES
            if not existing_faculty and requested_roles:
                if normalize_account_type(getattr(user, 'account_type', '')) == 'admin' or getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False):
                    return JsonResponse({'error': 'Admin accounts cannot hold faculty roles.'}, status=400)
                if role_specs[0]['role'] == 'dean' and not root:
                    return JsonResponse({'error': 'Only an Admin may assign Dean access.'}, status=403)
                self._apply_account_type(user, role_specs[0]['role'])
                existing_faculty = True
            if existing_faculty:
                role_change_requested = True
                requested_panel = 'panel' in requested_roles
        elif root:
            # Legacy boolean payloads remain supported for Admin only.
            legacy_fields = {'is_staff', 'is_superuser', 'is_dean', 'is_headdept', 'is_department_head', 'is_faculty', 'is_student'}
            if legacy_fields.intersection(data.keys()):
                if bool(data.get('is_superuser')) and not user.is_superuser:
                    return JsonResponse({'error': 'Superuser access cannot be granted from account management.'}, status=403)
                user.is_staff = bool(data.get('is_staff', user.is_staff))
                user.is_superuser = bool(data.get('is_superuser', user.is_superuser))
                is_head = bool(data.get('is_department_head', data.get('is_headdept', user.is_department_head)))
                user.is_department_head = is_head
                user.is_headdept = is_head
                user.is_faculty = bool(data.get('is_faculty', user.is_faculty))
                user.is_student = bool(data.get('is_student', user.is_student))
                user.is_dean = bool(data.get('is_dean', user.is_dean))
                if user.is_superuser:
                    user.is_staff = True
                if not (user.is_staff or user.is_superuser):
                    desired = set()
                    if is_head:
                        desired.add('department_head')
                    if user.is_dean:
                        desired.add('dean')
                    if user.is_faculty:
                        desired.add('panel')
                    if desired and normalize_account_type(user.account_type) in rbac.FACULTY_ROLES:
                        role_change_requested = True
                        role_specs = [{'role': r, 'expires_at': None} for r in desired]
                        requested_panel = 'panel' in desired

        if 'department' in data:
            department = (data.get('department') or '').strip()
            department_records = list(Department.objects.all())
            if head:
                own_department = self._raw_department(actor)
                if not departments_match(department, own_department, department_records):
                    return JsonResponse({'error': 'You may only assign accounts to your own department.'}, status=403)
            invalid_department = self._validate_department(department)
            if invalid_department is not None:
                return invalid_department
            user.department = department
        elif head:
            user.department = self._raw_department(actor)

        email = (data.get('email') or user.email).strip()
        if User.objects.filter(email__iexact=email).exclude(userID=user.userID).exists():
            return JsonResponse({'error': 'Email already exists.'}, status=400)
        if email.lower() != user.email.lower() and PendingRegistration.open_applications().filter(email__iexact=email).exists():
            return JsonResponse({'error': 'This email is awaiting academic approval.'}, status=400)
        user.email = email
        user.first_name = (data.get('first_name') or '').strip() or user.first_name
        user.last_name = (data.get('last_name') or '').strip() or user.last_name
        if 'is_active' in data:
            user.is_active = bool(data.get('is_active'))

        with transaction.atomic():
            user.save()
            if role_change_requested and role_specs is not None:
                try:
                    rbac.set_user_roles(user, role_specs, actor=actor, reason=data.get('role_reason') or 'Account role update', request=request)
                except ValueError as exc:
                    return JsonResponse({'error': str(exc)}, status=400)
            for r in revoke_roles:
                rbac.revoke_role(user, r, actor=actor, reason=data.get('role_reason') or '', request=request)
            faculty = ensure_faculty_profile(user)
            panel_registration = None
            active_roles = rbac.get_active_roles(user)
            if (
                'panel' in active_roles and root and user.is_active
                and not PendingRegistration.objects.filter(email__iexact=user.email).exists()
            ):
                panel_registration = accounts_admin.provision_admin_panel_registration(
                    user, actor, request=request, method='admin_role_assignment',
                )
        log_audit(actor, 'user.update', target=user, summary=f'Updated account {user.email}.',
                  metadata={
                      'account_type': get_account_type(user),
                      'roles': sorted(rbac.get_active_roles(user)),
                      'is_active': user.is_active,
                      'faculty_roster_id': faculty.facultyID if faculty else None,
                      'panel_registration_id': panel_registration.registrationID if panel_registration else None,
                  }, request=request)
        return JsonResponse({'message': 'User updated successfully', **self._serialize(user)}, status=200)

    def delete(self, request, *args, **kwargs):
        actor = request.user
        if not (self._is_root(actor) or self._is_head(actor)):
            return JsonResponse({'error': 'Only an Admin or Department Head may delete accounts.'}, status=403)
        try:
            user = User.objects.get(userID=kwargs.get('userID'))
        except User.DoesNotExist:
            return JsonResponse({'error': 'User not found.'}, status=404)
        if self._is_head(actor):
            if not self._in_scope(actor, user) or self._is_privileged(user):
                return JsonResponse({'error': 'You may only delete non-privileged accounts in your own department.'}, status=403)
        if user.userID == getattr(actor, 'userID', None):
            return JsonResponse({'error': 'You cannot delete your own account.'}, status=400)
        email = user.email
        userID = user.userID
        user.delete()
        log_audit(actor, 'user.delete', summary=f'Deleted account {email}.', metadata={'userID': userID}, request=request)
        return JsonResponse({'message': 'User deleted successfully.'}, status=200)


class UserRoleAssignmentView(APIView):
    """List, grant, update or revoke explicit faculty role assignments.

    Only Admin accounts may grant/revoke faculty roles (privilege escalation
    guard). Assignments support optional expiration and manual revocation and
    every change is audited.
    """
    permission_classes = [IsAuthenticated]

    def _target(self, userID):
        return User.objects.filter(userID=userID).first()

    def _can_manage(self, actor):
        return is_admin(actor)

    def get(self, request, userID):
        if not (is_admin(request.user) or is_department_head(request.user)):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        target = self._target(userID)
        if not target:
            return JsonResponse({'error': 'User not found.'}, status=404)
        if is_department_head(request.user) and not is_admin(request.user):
            if not user_department(request.user) or not ListUsersView()._in_scope(request.user, target):
                return JsonResponse({'error': 'You may only manage accounts in your own department.'}, status=403)
        from . import rbac
        return Response({
            'userID': target.userID,
            'roles': sorted(rbac.get_active_roles(target)),
            'role_assignments': rbac.serialize_role_assignments(target),
        })

    def post(self, request, userID):
        if not self._can_manage(request.user):
            return JsonResponse({'error': 'Only an Admin may assign faculty roles.'}, status=403)
        target = self._target(userID)
        if not target:
            return JsonResponse({'error': 'User not found.'}, status=404)
        from . import rbac
        data = request.data if isinstance(request.data, dict) else {}
        role = normalize_account_type(data.get('role') or data.get('account_type'))
        if role not in rbac.FACULTY_ROLES:
            return JsonResponse({'error': 'Invalid faculty role.'}, status=400)
        try:
            expires_at = rbac.parse_expires_at(data.get('expires_at', data.get('expiration')))
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        if expires_at is not None and expires_at <= timezone.now():
            return JsonResponse({'error': 'Expiration must be in the future.'}, status=400)
        if normalize_account_type(getattr(target, 'account_type', '')) not in rbac.FACULTY_ROLES:
            stored = normalize_account_type(getattr(target, 'account_type', ''))
            if stored == 'admin' or target.is_staff or target.is_superuser:
                return JsonResponse({'error': 'Admin accounts cannot hold faculty roles.'}, status=400)
            if stored == 'student' and not (target.is_faculty or target.is_dean or target.is_department_head or target.is_headdept):
                # Convert a student account to a faculty account only when explicitly requested.
                if not data.get('convert_account'):
                    return JsonResponse({'error': 'Student accounts cannot hold faculty roles. Change the account type to faculty first.'}, status=400)
                target.account_type = role
                target.is_student = False
                target.save(update_fields=['account_type', 'is_student'])
        try:
            rbac.assign_role(target, role, actor=request.user, expires_at=expires_at,
                             reason=data.get('reason') or '', request=request)
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        try:
            ensure_faculty_profile(target)
            if role == 'panel' and is_admin(request.user) and target.is_active:
                accounts_admin.provision_admin_panel_registration(
                    target, request.user, request=request, method='admin_role_assignment',
                )
        except Exception:
            pass
        return Response({
            'message': 'Role assigned.',
            'userID': target.userID,
            'roles': sorted(rbac.get_active_roles(target)),
            'role_assignments': rbac.serialize_role_assignments(target),
        }, status=201)

    def delete(self, request, userID):
        if not self._can_manage(request.user):
            return JsonResponse({'error': 'Only an Admin may revoke faculty roles.'}, status=403)
        target = self._target(userID)
        if not target:
            return JsonResponse({'error': 'User not found.'}, status=404)
        from . import rbac
        data = request.data if isinstance(request.data, dict) else {}
        role = normalize_account_type(
            data.get('role') or data.get('account_type') or request.query_params.get('role')
        )
        if role not in rbac.FACULTY_ROLES:
            return JsonResponse({'error': 'Invalid faculty role.'}, status=400)
        if target.userID == getattr(request.user, 'userID', None):
            return JsonResponse({'error': 'You cannot revoke your own roles.'}, status=403)
        revoked = rbac.revoke_role(target, role, actor=request.user,
                                   reason=data.get('reason') or '', request=request)
        if not revoked:
            return JsonResponse({'error': 'Role assignment not found.'}, status=404)
        return Response({
            'message': 'Role revoked.',
            'userID': target.userID,
            'roles': sorted(rbac.get_active_roles(target)),
            'role_assignments': rbac.serialize_role_assignments(target),
        })


class BulkDeleteAccountsView(APIView):
    """Delete many accounts in one audited request (Admin only)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        if not is_admin(request.user):
            return JsonResponse({'error': 'Only an Admin may delete accounts.'}, status=403)

        raw_ids = request.data.get('userIDs')
        if not isinstance(raw_ids, list) or not raw_ids:
            return JsonResponse({'error': 'Select at least one account to delete.'}, status=400)
        if len(raw_ids) > 500:
            return JsonResponse({'error': 'Delete at most 500 accounts at a time.'}, status=400)

        user_ids = []
        invalid_ids = []
        for value in raw_ids:
            try:
                user_ids.append(int(value))
            except (TypeError, ValueError):
                invalid_ids.append(str(value))

        actor_id = request.user.userID
        users = {user.userID: user for user in User.objects.filter(userID__in=user_ids)}
        deleted = []
        skipped = [
            {'userID': value, 'reason': 'Invalid account ID.'} for value in invalid_ids
        ]

        with transaction.atomic():
            for user_id in user_ids:
                if user_id == actor_id:
                    skipped.append({'userID': user_id, 'reason': 'You cannot delete your own account.'})
                    continue
                user = users.get(user_id)
                if user is None:
                    skipped.append({'userID': user_id, 'reason': 'Account not found.'})
                    continue
                deleted.append({'userID': user_id, 'email': user.email})
                user.delete()

        log_audit(
            request.user, 'user.bulk_delete',
            summary=f'Deleted {len(deleted)} account(s).',
            metadata={'deleted': deleted, 'skipped': skipped, 'requested': len(raw_ids)},
            request=request,
        )
        return JsonResponse({
            'message': f'Deleted {len(deleted)} account(s).',
            'deleted': deleted,
            'skipped': skipped,
            'counts': {
                'requested': len(raw_ids),
                'deleted': len(deleted),
                'skipped': len(skipped),
            },
        }, status=200)


class UserActivationView(APIView):
    """Resend an activation link to an inactive account (Admin only)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, userID, *args, **kwargs):
        if not is_admin(request.user):
            return JsonResponse({'error': 'Only an Admin may resend activation links.'}, status=403)
        try:
            user = User.objects.get(userID=userID)
        except User.DoesNotExist:
            return JsonResponse({'error': 'User not found.'}, status=404)
        if user.is_active:
            return JsonResponse({'error': 'This account is already active.'}, status=400)

        from djoser.email import ActivationEmail
        try:
            ActivationEmail(context={'user': user}).send(to=[user.email])
        except Exception:
            log_audit(request.user, 'user.activation_resent', target=user,
                      summary=f'Activation resend failed for {user.email}.', request=request)
            return JsonResponse({'error': 'The activation email could not be sent. Check mail settings.'}, status=502)
        log_audit(request.user, 'user.activation_resent', target=user,
                  summary=f'Activation link resent to {user.email}.', request=request)
        return JsonResponse({'message': f'Activation link resent to {user.email}.'}, status=200)


class SubmissionReviewViewSet(viewsets.ModelViewSet):
    """Legacy review records are read-only history.

    Academic decisions must go through the formal workflow services;
    direct writes here previously bypassed sequencing and are disabled.
    """
    queryset = SubmissionReview.objects.all()
    serializer_class = SubmissionReviewSerializer

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [IsAuthenticated()]
        return [IsAdminUser()]

    def _disabled(self, request, *args, **kwargs):
        return JsonResponse({
            'error': 'Legacy review administration is disabled. Record decisions through the formal RKIVE workflow.'
        }, status=403)

    create = _disabled
    update = _disabled
    partial_update = _disabled
    destroy = _disabled

    def get_queryset(self):
        user = self.request.user
        if is_admin(user) or is_department_head(user):
            return SubmissionReview.objects.all()
        return SubmissionReview.objects.filter(reviewer=user)

class ContentTypeViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ContentType.objects.all()
    serializer_class = ContentTypeSerializer
    permission_classes = [IsAdminUser]  # Optional: Restrict to admin users
