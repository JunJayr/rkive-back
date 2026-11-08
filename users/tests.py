from django.test import override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib.contenttypes.models import ContentType
from rest_framework.test import APITestCase
from django.urls import reverse
import json
import tempfile
import shutil

from .models import UserAccount, Faculty, Manuscript, ApplicationDefense, SubmissionReview


def _make_pdf(name='test.pdf'):
    return SimpleUploadedFile(name, b'%PDF-1.4 test manuscript', content_type='application/pdf')


class RepositoryTestsBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = UserAccount.objects.create_superuser(
            email='admin@example.com', password='pass12345',
            first_name='Admin', last_name='User',
        )
        cls.student = UserAccount.objects.create_user(
            email='student@example.com', password='pass12345',
            first_name='Gomer', last_name='Godmalin',
        )
        cls.other_student = UserAccount.objects.create_user(
            email='other@example.com', password='pass12345',
            first_name='Other', last_name='Student',
        )

        cls.adviser_account = UserAccount.objects.create_user(
            email='adviser@example.com', password='pass12345',
            first_name='John', last_name='Smith', is_faculty=True,
        )
        cls.faculty = Faculty.objects.create(
            facultyID=1, name='Dr. John Smith', department='Information Technology',
            user=cls.adviser_account,
        )
        cls.outsider_faculty = Faculty.objects.create(
            facultyID=2, name='Dr. Nobody', department='Other',
        )

        cls.defense = ApplicationDefense.objects.create(
            user=cls.student,
            defense_type='final',
            department='Information Technology',
            research_title='Rkive Research System',
            lead_researcher='Gomer Godmalin',
            adviser=cls.faculty,
        )

    def setUp(self):
        self.media = override_settings(MEDIA_ROOT=tempfile.mkdtemp())
        self.media.enable()
        self.addCleanup(self.media.disable)
        self.addCleanup(shutil.rmtree, getattr(self, '_root', None), ignore_errors=True) if hasattr(self, '_root') else None

    def _upload(self, client, **extra):
        data = {
            'title': 'Rkive Research System',
            'description': 'A research repository system.',
            'pdf': _make_pdf(),
            **extra,
        }
        return client.post('/api/manuscripts/', data, format='multipart')

    def _manuscript(self, user, **extra):
        return Manuscript.objects.create(user=user, pdf=_make_pdf(), **extra)

    def _approve(self, manuscript, actor=None, authenticate=True):
        if authenticate:
            target = actor or self.admin
            self.client.force_authenticate(user=target)
        response = self.client.post(
            f'/api/manuscripts/{manuscript.manuscriptID}/review/',
            {'status': 'approved', 'comments': 'ok'},
            format='json',
        )
        return response

    def _url(self, path, **kwargs):
        return reverse(path, kwargs=kwargs) if kwargs else reverse(path)


class UploadTests(RepositoryTestsBase):
    def test_upload_creates_pending_revision_not_ready(self):
        self.client.force_authenticate(user=self.student)
        response = self._upload(self.client)
        self.assertEqual(response.status_code, 201)

        body = json.loads(response.content)
        manuscript = Manuscript.objects.get(manuscriptID=body['manuscriptID'])
        self.assertEqual(manuscript.status, 'pending')
        self.assertNotIn('pdf_url', body)

    def test_upload_ignores_user_supplied_status(self):
        self.client.force_authenticate(user=self.student)
        response = self._upload(self.client, status='approved')
        self.assertEqual(response.status_code, 201)
        body = json.loads(response.content)
        manuscript = Manuscript.objects.get(manuscriptID=body['manuscriptID'])
        self.assertEqual(manuscript.status, 'pending')

    def test_upload_links_final_defense_and_metadata(self):
        self.client.force_authenticate(user=self.student)
        response = self._upload(self.client, year_completed='2026', visibility='restricted')
        self.assertEqual(response.status_code, 201)
        body = json.loads(response.content)
        manuscript = Manuscript.objects.get(manuscriptID=body['manuscriptID'])
        self.assertEqual(manuscript.application, self.defense)
        self.assertEqual(manuscript.department, 'Information Technology')
        self.assertEqual(manuscript.year_completed, 2026)


class RepositoryVisibilityTests(RepositoryTestsBase):
    def test_pending_not_visible_to_anyone(self):
        manuscript = self._manuscript(self.student, status='pending')
        for user in (self.other_student, self.admin):
            self.client.force_authenticate(user=user)
            response = self.client.get('/api/repository/manuscripts/')
            self.assertEqual(len(response.data), 0)

    def test_rejected_not_visible(self):
        self._manuscript(self.student, status='rejected')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get('/api/repository/manuscripts/')
        self.assertEqual(len(response.data), 0)

    def test_revision_required_not_visible(self):
        self._manuscript(self.student, status='revision_required')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get('/api/repository/manuscripts/')
        self.assertEqual(len(response.data), 0)

    def test_institution_visible_to_authenticated_users(self):
        self._manuscript(self.student, status='approved', visibility='institution')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get('/api/repository/manuscripts/')
        self.assertEqual(len(response.data), 1)

    def test_restricted_visible_to_author_and_admin_only(self):
        approved = self._manuscript(self.student, status='approved', visibility='restricted')

        self.client.force_authenticate(user=self.student)
        response = self.client.get('/api/repository/manuscripts/')
        self.assertEqual(len(response.data), 1)

        self.client.force_authenticate(user=self.admin)
        response = self.client.get('/api/repository/manuscripts/')
        self.assertEqual(len(response.data), 1)

        self.client.force_authenticate(user=self.other_student)
        response = self.client.get('/api/repository/manuscripts/')
        self.assertEqual(len(response.data), 0)

        #Direct detail access is also denied (404 rather than 403).
        response = self.client.get(f'/api/repository/manuscripts/{approved.manuscriptID}/')
        self.assertEqual(response.status_code, 404)

    def test_detail_404_for_unapproved_manuscript(self):
        pending = self._manuscript(self.student, status='pending')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{pending.manuscriptID}/')
        self.assertEqual(response.status_code, 404)


class ReviewDecisionTests(RepositoryTestsBase):
    def test_admin_can_approve_publication(self):
        manuscript = self._manuscript(self.student)
        response = self._approve(manuscript, actor=self.admin)
        self.assertEqual(response.status_code, 200)

        manuscript.refresh_from_db()
        self.assertEqual(manuscript.status, 'approved')
        self.assertIsNotNone(manuscript.approved_at)
        self.assertIsNotNone(manuscript.published_at)

        review = SubmissionReview.objects.filter(
            content_type=ContentType.objects.get_for_model(Manuscript),
            object_id=manuscript.manuscriptID,
        ).latest('reviewed_at')
        self.assertEqual(review.status, 'approved')
        self.assertEqual(review.reviewed_by, self.admin)

    def test_student_cannot_approve_own_manuscript(self):
        self.client.force_authenticate(user=self.student)
        manuscript = self._manuscript(self.student)
        response = self.client.post(
            f'/api/manuscripts/{manuscript.manuscriptID}/review/',
            {'status': 'approved'},
            format='json',
        )
        self.assertEqual(response.status_code, 403)
        manuscript.refresh_from_db()
        self.assertEqual(manuscript.status, 'pending')

    def test_adviser_can_approve_own_defense_manuscript(self):
        manuscript = self._manuscript(self.student, application=self.defense)
        self.client.force_authenticate(user=self.adviser_account)
        response = self.client.post(
            f'/api/manuscripts/{manuscript.manuscriptID}/review/',
            {'status': 'approved'},
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        manuscript.refresh_from_db()
        self.assertEqual(manuscript.status, 'approved')

        # review record linked to the faculty profile
        review = SubmissionReview.objects.latest('reviewed_at')
        self.assertEqual(review.reviewer.facultyID, self.faculty.facultyID)

    def test_unmapped_faculty_cannot_approve(self):
        manuscript = self._manuscript(self.student, application=self.defense)
        outsider = UserAccount.objects.create_user(
            email='outsider@example.com', password='pass12345',
            first_name='Out', last_name='Side', is_faculty=True,
        )
        Faculty.objects.filter(name='Dr. Nobody').update(user=outsider)

        self.client.force_authenticate(user=outsider)
        response = self.client.post(
            f'/api/manuscripts/{manuscript.manuscriptID}/review/',
            {'status': 'approved'},
            format='json',
        )
        self.assertEqual(response.status_code, 403)
        manuscript.refresh_from_db()
        self.assertEqual(manuscript.status, 'pending')

    def test_invalid_decision_rejected(self):
        manuscript = self._manuscript(self.student)
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(
            f'/api/manuscripts/{manuscript.manuscriptID}/review/',
            {'status': 'publish-now'},
            format='json',
        )
        self.assertEqual(response.status_code, 400)

    def test_approval_applies_final_defense_metadata(self):
        manuscript = self._manuscript(self.student, application=self.defense)
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(
            f'/api/manuscripts/{manuscript.manuscriptID}/review/',
            {'status': 'approved'},
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        manuscript.refresh_from_db()
        self.assertEqual(manuscript.department, 'Information Technology')

    def test_repository_output_has_no_pdf_url(self):
        self._manuscript(self.student, status='approved')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get('/api/repository/manuscripts/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertNotIn('pdf_url', response.data[0])


class LegacyEndpointTests(RepositoryTestsBase):
    def test_legacy_search_no_longer_leaks_unapproved(self):
        self._manuscript(self.student, status='pending')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get('/api/manuscripts/?q=test')
        self.assertEqual(len(json.loads(response.content)), 0)
