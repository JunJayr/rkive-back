import os
from datetime import datetime
from io import BytesIO

import pythoncom
import zipfile
from win32com.client import Dispatch
from docxtpl import DocxTemplate
from docx2pdf import convert

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse, FileResponse, Http404
from djoser.social.views import ProviderAuthView
from rest_framework import viewsets
from rest_framework.permissions import IsAdminUser
from rest_framework import status
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import (
    TokenObtainPairView,
    TokenRefreshView,
    TokenVerifyView,
)
from .models import *
from .serializers import *
from .services import (
    REVIEW_DECISIONS,
    apply_repository_filters,
    apply_repository_sort,
    can_approve_manuscript,
    can_review_application,
    can_view_manuscript,
    find_final_defense_application,
    get_account_type,
    get_faculty_queue,
    get_related_manuscripts,
    is_privileged_user,
    paginate_queryset,
    record_application_review,
    record_manuscript_review,
    repository_queryset,
    search_repository,
    get_adviser_name,
    get_author_names,
    get_panel_member_names,
)

User = get_user_model()

# Authentication Views
class CustomProviderAuthView(ProviderAuthView):
    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        if response.status_code == 201:
            self._set_auth_cookies(response)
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
    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200:
            self._set_auth_cookies(response)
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
        user = request.user
        is_admin = bool(user.is_staff or user.is_superuser)
        is_panel = bool(user.is_faculty) and not is_admin
        # 3-account model: student (default), panel, admin.
        account_type = 'admin' if is_admin else ('panel' if user.is_faculty else 'student')
        return Response({
            'account_type': account_type,
            'is_admin': is_admin,
            'is_panel': bool(user.is_faculty),
            'is_active': user.is_active,
            # Legacy-compatible flags retained.
            'is_staff': user.is_staff,
            'is_superuser': user.is_superuser,
            'is_dean': user.is_dean,
            'is_headdept': user.is_headdept,
            'is_faculty': user.is_faculty,
            'is_student': bool(user.is_student) if not (is_admin or user.is_faculty) else False,
        })


class CustomTokenRefreshView(TokenRefreshView):
    def post(self, request, *args, **kwargs):
        refresh_token = request.COOKIES.get('refresh')
        if refresh_token:
            request.data['refresh'] = refresh_token
        
        response = super().post(request, *args, **kwargs)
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
    def post(self, request, *args, **kwargs):
        access_token = request.COOKIES.get('access')
        if access_token:
            request.data['token'] = access_token
        return super().post(request, *args, **kwargs)


class LogoutView(APIView):
    def post(self, request, *args, **kwargs):
        response = Response(status=status.HTTP_204_NO_CONTENT)
        response.delete_cookie('access')
        response.delete_cookie('refresh')
        return response

class FacultyListView(APIView):
    def get(self, request):
        faculty = Faculty.objects.all()
        serializer = FacultySerializer(faculty, many=True)
        return Response(serializer.data)


class FacultyAdminListView(APIView):
    """Admin management of faculty records and Faculty↔User (panel account) linking."""
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        if not is_privileged_user(request.user):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        faculty = Faculty.objects.select_related('user').all().order_by('name')
        serializer = FacultyAdminSerializer(faculty, many=True)
        return Response(serializer.data)

    def post(self, request, *args, **kwargs):
        if not is_privileged_user(request.user):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        name = (request.data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': 'name is required.'}, status=400)
        if Faculty.objects.filter(name__iexact=name).exists():
            return JsonResponse({'error': 'A faculty record with this name already exists.'}, status=400)
        user_id = request.data.get('user')
        user_obj = None
        if user_id not in (None, '', 0, '0'):
            try:
                user_obj = User.objects.get(userID=user_id)
            except User.DoesNotExist:
                return JsonResponse({'error': 'Linked user not found.'}, status=400)
            if Faculty.objects.filter(user=user_obj).exists():
                return JsonResponse({'error': 'That user is already linked to another faculty record.'}, status=400)
        obj = Faculty.objects.create(
            name=name,
            title=(request.data.get('title') or '').strip() or None,
            department=(request.data.get('department') or '').strip() or None,
            user=user_obj,
        )
        return Response(FacultyAdminSerializer(obj).data, status=201)


class FacultyAdminDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_obj(self, faculty_id):
        try:
            return Faculty.objects.select_related('user').get(facultyID=faculty_id)
        except Faculty.DoesNotExist:
            raise Http404('Faculty record not found.')

    def patch(self, request, faculty_id, *args, **kwargs):
        if not is_privileged_user(request.user):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        obj = self._get_obj(faculty_id)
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
            obj.department = (request.data.get('department') or '').strip() or None
        if 'user' in request.data:
            user_id = request.data.get('user')
            if user_id in (None, '', 0, '0'):
                obj.user = None
            else:
                try:
                    user_obj = User.objects.get(userID=user_id)
                except User.DoesNotExist:
                    return JsonResponse({'error': 'Linked user not found.'}, status=400)
                conflict = Faculty.objects.filter(user=user_obj).exclude(facultyID=obj.facultyID).first()
                if conflict:
                    return JsonResponse({'error': f'That user is already linked to faculty record: {conflict.name}.'}, status=400)
                obj.user = user_obj
        obj.save()
        return Response(FacultyAdminSerializer(obj).data, status=200)

    def delete(self, request, faculty_id, *args, **kwargs):
        if not is_privileged_user(request.user):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        obj = self._get_obj(faculty_id)
        obj.delete()
        return Response({'message': 'Faculty record deleted.'}, status=200)

# Document Generation Views
class ApplicationDocxView(APIView):
    def post(self, request, *args, **kwargs):
        context = request.data
        user = request.user
        template_path = os.path.join(
            settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_application.docx'
        )

        if not os.path.exists(template_path):
            return JsonResponse({'error': 'Template file not found.'}, status=404)

        try:
            pythoncom.CoInitialize()
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            docx_filename = f'Application-for-Oral-Defense_{timestamp}.docx'
            pdf_filename = docx_filename.replace('.docx', '.pdf')
            docx_file_path = os.path.join(settings.MEDIA_ROOT, 'defense_application', docx_filename)
            pdf_file_path = os.path.join(settings.MEDIA_ROOT, 'defense_application', pdf_filename)

            os.makedirs(os.path.dirname(docx_file_path), exist_ok=True)

            docx_context = self._prepare_docx_context(context)
            doc = DocxTemplate(template_path)
            doc.render(docx_context)
            doc.save(docx_file_path)

            self._convert_to_pdf(docx_file_path, pdf_file_path)
            doc_record = self._save_application_record(user, context, pdf_filename, 'concept')
            os.remove(docx_file_path)

            return self._serve_pdf_response(pdf_file_path, pdf_filename)

        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
        finally:
            pythoncom.CoUninitialize()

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
        context = request.data
        user = request.user
        template_path = os.path.join(
            settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_application_proposal.docx'
        )

        if not os.path.exists(template_path):
            return JsonResponse({'error': 'Template file not found.'}, status=404)

        try:
            pythoncom.CoInitialize()
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            docx_filename = f'Application-for-Oral-Defense_{timestamp}.docx'
            pdf_filename = docx_filename.replace('.docx', '.pdf')
            docx_file_path = os.path.join(settings.MEDIA_ROOT, 'defense_application', docx_filename)
            pdf_file_path = os.path.join(settings.MEDIA_ROOT, 'defense_application', pdf_filename)

            os.makedirs(os.path.dirname(docx_file_path), exist_ok=True)

            docx_context = self._prepare_docx_context(context)
            doc = DocxTemplate(template_path)
            doc.render(docx_context)
            doc.save(docx_file_path)

            self._convert_to_pdf(docx_file_path, pdf_file_path)
            doc_record = self._save_application_record(user, context, pdf_filename, 'proposal')
            os.remove(docx_file_path)

            return self._serve_pdf_response(pdf_file_path, pdf_filename)

        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
        finally:
            pythoncom.CoUninitialize()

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
        context = request.data
        user = request.user
        template_path = os.path.join(
            settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_application_final.docx'
        )

        if not os.path.exists(template_path):
            return JsonResponse({'error': 'Template file not found.'}, status=404)

        try:
            pythoncom.CoInitialize()
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            docx_filename = f'Application-for-Oral-Defense_{timestamp}.docx'
            pdf_filename = docx_filename.replace('.docx', '.pdf')
            docx_file_path = os.path.join(settings.MEDIA_ROOT, 'defense_application', docx_filename)
            pdf_file_path = os.path.join(settings.MEDIA_ROOT, 'defense_application', pdf_filename)

            os.makedirs(os.path.dirname(docx_file_path), exist_ok=True)

            docx_context = self._prepare_docx_context(context)
            doc = DocxTemplate(template_path)
            doc.render(docx_context)
            doc.save(docx_file_path)

            self._convert_to_pdf(docx_file_path, pdf_file_path)
            doc_record = self._save_application_record(user, context, pdf_filename, 'final')
            os.remove(docx_file_path)

            return self._serve_pdf_response(pdf_file_path, pdf_filename)

        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
        finally:
            pythoncom.CoUninitialize()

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
        context = request.data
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
    def post(self, request, *args, **kwargs):
        context = request.data
        user = request.user
        template_path = os.path.join(
            settings.BASE_DIR, 'rkive', 'templates', 'word_templates', 'template_panel.docx'
        )

        if not os.path.exists(template_path):
            return JsonResponse({'error': 'Template file not found.'}, status=404)

        try:
            pythoncom.CoInitialize()
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            docx_filename = f'Panel-Nomination_{timestamp}.docx'
            pdf_filename = docx_filename.replace('.docx', '.pdf')
            docx_file_path = os.path.join(settings.MEDIA_ROOT, 'panel_nomination', docx_filename)
            pdf_file_path = os.path.join(settings.MEDIA_ROOT, 'panel_nomination', pdf_filename)

            os.makedirs(os.path.dirname(docx_file_path), exist_ok=True)

            docx_context = self._prepare_docx_context(context)
            doc = DocxTemplate(template_path)
            doc.render(docx_context)
            doc.save(docx_file_path)

            self._convert_to_pdf(docx_file_path, pdf_file_path)
            panel_record = self._save_panel_record(user, context, docx_filename, pdf_filename)
            os.remove(docx_file_path)

            return self._serve_pdf_response(pdf_file_path, pdf_filename)

        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
        finally:
            pythoncom.CoUninitialize()

    def _prepare_docx_context(self, context):
        docx_context = context.copy()
        for key in ['adviser', 'panel_chair', 'panel1', 'panel2', 'panel3']:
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

    def _save_panel_record(self, user, context, docx_filename, pdf_filename):
        return PanelApplication.objects.create(
            user=user,
            research_title=context.get('research_title'),
            lead_researcher=context.get('lead_researcher'),
            co_researcher=context.get('co_researcher'),
            co_researcher1=context.get('co_researcher1'),
            co_researcher2=context.get('co_researcher2'),
            co_researcher3=context.get('co_researcher3'),
            co_researcher4=context.get('co_researcher4'),
            adviser=self._get_faculty_object(context.get('adviser')),
            panel_chair=self._get_faculty_object(context.get('panel_chair')),
            panel1=self._get_faculty_object(context.get('panel1')),
            panel2=self._get_faculty_object(context.get('panel2')),
            panel3=self._get_faculty_object(context.get('panel3')),
            docx_file=f'panel_nomination/{docx_filename}',
            pdf_file=f'panel_nomination/{pdf_filename}',
        )

    def _serve_pdf_response(self, pdf_path, pdf_filename):
        pdf_file = open(pdf_path, 'rb')
        response = FileResponse(pdf_file, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{pdf_filename}"'
        return response


class PanelAdminDocxView(APIView):
    def post(self, request, *args, **kwargs):
        context = request.data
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

        #person is not allowed to review this
        if not can_approve_manuscript(user, manuscript):
            return JsonResponse({'error': 'You are not authorized to review this manuscript.'}, status=403)

        review_status = (request.data.get('status') or '').strip()
        comments = (request.data.get('comments') or '').strip()

        if review_status not in REVIEW_DECISIONS:
            return JsonResponse({
                'error': "status must be one of: 'approved', 'rejected', 'revision_required'."
            }, status=400)

        review, manuscript = record_manuscript_review(
            manuscript=manuscript,
            status=review_status,
            actor=user,
            comments=comments,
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
    """List manuscripts for review/management (authorized staff/admin/dean/headdept)."""

    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        user = request.user
        if not is_privileged_user(user):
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
        if not (getattr(user, 'is_faculty', False) or getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False)):
            return JsonResponse({'error': 'Panel or admin access required.'}, status=403)
        return Response(get_faculty_queue(user), status=200)


class FacultyApplicationReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        app_type = (request.data.get('type') or '').strip()
        obj_id = request.data.get('id')
        review_status = (request.data.get('status') or '').strip()
        comments = (request.data.get('comments') or '').strip()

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

        if not can_review_application(request.user, obj):
            return JsonResponse({'error': 'You are not authorized to review this application.'}, status=403)

        review = record_application_review(obj, review_status, request.user, comments)
        return JsonResponse({
            'message': f'Application {review_status}.',
            'id': obj_id,
            'type': app_type,
            'status': review_status,
            'reviewID': review.reviewID,
        }, status=200)


# Utility Views
class DocumentCountView(APIView):
    def get(self, request, *args, **kwargs):
        generated_docs_path = os.path.join(settings.MEDIA_ROOT, 'generated_documents')
        manuscripts_path = os.path.join(settings.MEDIA_ROOT, 'manuscripts')

        generated_docs_count = len([
            f for f in os.listdir(generated_docs_path)
            if os.path.isfile(os.path.join(generated_docs_path, f))
        ])
        manuscripts_count = len([
            f for f in os.listdir(manuscripts_path)
            if os.path.isfile(os.path.join(manuscripts_path, f))
        ])

        return JsonResponse({
            'generated_documents_count': generated_docs_count,
            'manuscripts_count': manuscripts_count,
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


class ListUsersView(APIView):
    def get(self, request, *args, **kwargs):
        users = User.objects.all().values(
            'userID', 'first_name', 'last_name', 'email', 'is_active', 'is_staff',
            'is_superuser', 'is_dean', 'is_headdept', 'is_faculty', 'is_student',
        )
        return Response(list(users))

    def post(self, request, *args, **kwargs):
        data = request.data

        if User.objects.filter(email=data.get('email')).exists():
            return JsonResponse({'error': 'Email already exists.'}, status=400)

        password = data.get('password')
        repassword = data.get('repassword')
        if not password or password != repassword:
            return JsonResponse({'error': 'Password validation failed.'}, status=400)

        user = User(
            first_name=data.get('first_name', ''),
            last_name=data.get('last_name', ''),
            email=data.get('email'),
        )
        user.set_password(password)
        user.save()

        return JsonResponse({
            'message': 'User created successfully',
            'userID': user.userID,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'email': user.email,
        }, status=201)

    def put(self, request, *args, **kwargs):
        userID = kwargs.get('userID')
        try:
            user = User.objects.get(userID=userID)
        except User.DoesNotExist:
            return JsonResponse({'error': 'User not found.'}, status=404)

        user.first_name = request.data.get('first_name', user.first_name)
        user.last_name = request.data.get('last_name', user.last_name)
        user.email = request.data.get('email', user.email)
        # 3-account model: student, admin (staff/superuser), panel (faculty).
        account_type = request.data.get('account_type')
        if account_type in ('student', 'admin', 'panel'):
            user.is_student = account_type == 'student'
            user.is_staff = account_type == 'admin'
            user.is_superuser = account_type == 'admin'
            user.is_faculty = account_type == 'panel'
            user.is_dean = False
            user.is_headdept = False
        else:
            user.is_staff = request.data.get('is_staff', user.is_staff)
            user.is_superuser = request.data.get('is_superuser', user.is_superuser)
            user.is_dean = False
            user.is_headdept = False
            user.is_faculty = request.data.get('is_faculty', user.is_faculty)
            user.is_student = request.data.get('is_student', user.is_student)

        user.is_active = request.data.get('is_active', user.is_active)
        user.save()

        return JsonResponse({
            'message': 'User updated successfully',
            'userID': user.userID,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'email': user.email,
            'is_active': user.is_active,
            'is_staff': user.is_staff,
            'is_superuser': user.is_superuser,
            'is_dean': user.is_dean,
            'is_headdept': user.is_headdept,
            'is_faculty': user.is_faculty,
            'is_student': user.is_student,
        }, status=200)

    def delete(self, request, *args, **kwargs):
        userID = kwargs.get('userID')
        try:
            user = User.objects.get(userID=userID)
            user.delete()
            return JsonResponse({'message': 'User deleted successfully.'}, status=200)
        except User.DoesNotExist:
            return JsonResponse({'error': 'User not found.'}, status=404)


class SubmissionReviewViewSet(viewsets.ModelViewSet):
    queryset = SubmissionReview.objects.all()
    serializer_class = SubmissionReviewSerializer

    def get_permissions(self):
        # Reviews are the audit trail for approvals: writes are admin-only.
        if self.action in ['list', 'retrieve']:
            return [IsAuthenticated()]
        return [IsAdminUser()]

class ContentTypeViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ContentType.objects.all()
    serializer_class = ContentTypeSerializer
    permission_classes = [IsAdminUser]  # Optional: Restrict to admin users