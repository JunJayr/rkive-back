from django.test import override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from rest_framework.test import APITestCase
from django.urls import reverse
import json
import tempfile
import shutil

from .models import (
    UserAccount, Faculty, Manuscript, ApplicationDefense, SubmissionReview,
    ManuscriptBookmark, DepartmentalClearance,
)


def _make_pdf(name='test.pdf'):
    return SimpleUploadedFile(name, b'%PDF-1.4 test manuscript', content_type='application/pdf')


class MediaIsolatedTestCase:
    """Run file-saving tests against a temporary MEDIA_ROOT so uploads
    never land in (or linger in) the real working-tree media/ directory."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._test_media_root = tempfile.mkdtemp(prefix='rkive-test-media-')
        cls._media_override = override_settings(MEDIA_ROOT=cls._test_media_root)
        cls._media_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_override.disable()
        shutil.rmtree(cls._test_media_root, ignore_errors=True)
        super().tearDownClass()


class RepositoryTestsBase(MediaIsolatedTestCase, APITestCase):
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
        # Panel accounts auto-provision a Faculty profile via the post_save
        # signal; reuse it instead of creating a duplicate row.
        cls.faculty = Faculty.objects.filter(user=cls.adviser_account).first()
        if cls.faculty is None:
            cls.faculty = Faculty.objects.create(
                facultyID=1, name='Dr. John Smith',
                department='Information Technology', user=cls.adviser_account,
            )
        else:
            cls.faculty.name = 'Dr. John Smith'
            cls.faculty.department = 'Information Technology'
            cls.faculty.save(update_fields=['name', 'department'])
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
            status='approved',
        )
        # Publication requires departmental clearance after verified revisions.
        DepartmentalClearance.objects.create(
            application=cls.defense, head=cls.admin, final_grade='Passed',
            notes='Fixture clearance.', granted_at=timezone.now(),
        )

    def setUp(self):
        self._media_root = tempfile.mkdtemp()
        self.media = override_settings(MEDIA_ROOT=self._media_root)
        self.media.enable()
        self.addCleanup(self.media.disable)
        self.addCleanup(shutil.rmtree, self._media_root, True)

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

    def test_detail_returns_metadata_for_approved_visible(self):
        approved = self._manuscript(
            self.student,
            title='Approved Study',
            description='Abstract here',
            status='approved',
            visibility='institution',
            keywords='ai, education',
            department='IT',
        )
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{approved.manuscriptID}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['manuscriptID'], approved.manuscriptID)
        self.assertEqual(response.data['title'], 'Approved Study')
        self.assertEqual(response.data['keywords'], ['ai', 'education'])
        self.assertNotIn('pdf_url', response.data)
        self.assertIn('authors', response.data)

    def test_preview_serves_approved_visible_pdf_inline(self):
        approved = self._manuscript(self.student, status='approved', visibility='institution')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{approved.manuscriptID}/preview/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('inline', response['Content-Disposition'])

    def test_preview_404_for_unapproved(self):
        pending = self._manuscript(self.student, status='pending')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{pending.manuscriptID}/preview/')
        self.assertEqual(response.status_code, 404)

    def test_preview_404_for_restricted_unauthorized(self):
        restricted = self._manuscript(self.student, status='approved', visibility='restricted')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{restricted.manuscriptID}/preview/')
        self.assertEqual(response.status_code, 404)

    def test_preview_allows_restricted_author(self):
        restricted = self._manuscript(self.student, status='approved', visibility='restricted')
        self.client.force_authenticate(user=self.student)
        response = self.client.get(f'/api/repository/manuscripts/{restricted.manuscriptID}/preview/')
        self.assertEqual(response.status_code, 200)

    def test_detail_increments_view_count(self):
        approved = self._manuscript(self.student, status='approved', visibility='institution')
        self.client.force_authenticate(user=self.other_student)
        self.client.get(f'/api/repository/manuscripts/{approved.manuscriptID}/')
        approved.refresh_from_db()
        self.assertEqual(approved.view_count, 1)

    def test_download_allowed_when_enabled(self):
        approved = self._manuscript(self.student, status='approved', visibility='institution', allow_download=True)
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{approved.manuscriptID}/download/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment', response['Content-Disposition'])
        self.assertIn('application/pdf', response['Content-Type'])
        approved.refresh_from_db()
        self.assertEqual(approved.download_count, 1)

    def test_download_forbidden_when_not_enabled(self):
        approved = self._manuscript(self.student, status='approved', visibility='institution', allow_download=False)
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{approved.manuscriptID}/download/')
        self.assertEqual(response.status_code, 403)

    def test_download_404_for_unapproved(self):
        pending = self._manuscript(self.student, status='pending', allow_download=True)
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{pending.manuscriptID}/download/')
        self.assertEqual(response.status_code, 404)

    def test_download_404_for_unauthorized_restricted(self):
        restricted = self._manuscript(self.student, status='approved', visibility='restricted', allow_download=True)
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get(f'/api/repository/manuscripts/{restricted.manuscriptID}/download/')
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
        if not Faculty.objects.filter(user=outsider).exists():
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


class RepositoryFilterTests(RepositoryTestsBase):
    def setUp(self):
        super().setUp()
        self.m1 = self._manuscript(
            self.student, title='AI in Education', description='d1', status='approved',
            department='Information Technology', program='BSIT', year_completed=2024,
            keywords='ai, education', view_count=5, download_count=1,
        )
        self.m2 = self._manuscript(
            self.other_student, title='Water Quality Monitoring', description='d2', status='approved',
            department='Environmental Science', program='BSES', year_completed=2025,
            keywords='water, sensors', view_count=10, download_count=3,
        )

    def test_filter_by_department(self):
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'department': 'Information'})
        self.assertEqual([x['manuscriptID'] for x in r.data], [self.m1.manuscriptID])

    def test_filter_by_program(self):
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'program': 'BSES'})
        self.assertEqual(len(r.data), 1)
        self.assertEqual(r.data[0]['manuscriptID'], self.m2.manuscriptID)

    def test_filter_by_year(self):
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'year': '2024'})
        self.assertEqual(len(r.data), 1)
        self.assertEqual(r.data[0]['manuscriptID'], self.m1.manuscriptID)

    def test_filter_by_keyword(self):
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'keyword': 'sensors'})
        self.assertEqual(len(r.data), 1)
        self.assertEqual(r.data[0]['manuscriptID'], self.m2.manuscriptID)

    def test_filter_by_author(self):
        # m1 linked to final defense with lead_researcher 'Gomer Godmalin'
        self.m1.application = self.defense
        self.m1.save()
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'author': 'Gomer'})
        self.assertEqual(len(r.data), 1)
        self.assertEqual(r.data[0]['manuscriptID'], self.m1.manuscriptID)

    def test_sort_by_title(self):
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'sort': 'title'})
        titles = [x['title'] for x in r.data]
        self.assertEqual(titles, sorted(titles))

    def test_sort_most_viewed(self):
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'sort': 'most_viewed'})
        self.assertEqual(r.data[0]['manuscriptID'], self.m2.manuscriptID)

    def test_pagination_response_shape(self):
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'page': 1, 'page_size': 1})
        self.assertIn('results', r.data)
        self.assertEqual(r.data['count'], 2)
        self.assertEqual(r.data['page_size'], 1)
        self.assertEqual(len(r.data['results']), 1)
        self.assertTrue(r.data['has_next'])

    def test_filters_respect_visibility(self):
        restricted = self._manuscript(
            self.student, title='Secret AI', status='approved', visibility='restricted',
            department='Information Technology', keywords='ai',
        )
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'keyword': 'ai'})
        ids = [x['manuscriptID'] for x in r.data]
        self.assertIn(self.m1.manuscriptID, ids)
        self.assertNotIn(restricted.manuscriptID, ids)

    def test_related_returns_visible_approved_excludes_self(self):
        # m1 (IT, ai,education) relates to m2? different dept/keywords; create a related one
        related = self._manuscript(
            self.other_student, title='Machine Learning in Schools', status='approved',
            department='Information Technology', keywords='ai, learning',
        )
        hidden = self._manuscript(
            self.student, title='Secret AI Project', status='approved', visibility='restricted',
            department='Information Technology', keywords='ai',
        )
        pending = self._manuscript(
            self.other_student, title='Pending AI', status='pending',
            department='Information Technology', keywords='ai',
        )
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get(f'/api/repository/manuscripts/{self.m1.manuscriptID}/related/')
        self.assertEqual(r.status_code, 200)
        ids = [x['manuscriptID'] for x in r.data]
        self.assertNotIn(self.m1.manuscriptID, ids)
        self.assertIn(related.manuscriptID, ids)
        self.assertNotIn(hidden.manuscriptID, ids)
        self.assertNotIn(pending.manuscriptID, ids)

    def test_filter_by_category(self):
        self.m1.category = 'Capstone'
        self.m1.save(update_fields=['category'])
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get('/api/repository/manuscripts/', {'category': 'Capstone'})
        self.assertEqual([x['manuscriptID'] for x in r.data], [self.m1.manuscriptID])


class BookmarkTests(RepositoryTestsBase):
    def test_bookmark_add_list_remove(self):
        approved = self._manuscript(self.student, status='approved', visibility='institution')
        self.client.force_authenticate(user=self.other_student)

        r = self.client.post('/api/repository/bookmarks/', {'manuscriptID': approved.manuscriptID}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(ManuscriptBookmark.objects.filter(user=self.other_student, manuscript=approved).exists())

        r = self.client.get('/api/repository/bookmarks/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual([x['manuscriptID'] for x in r.data], [approved.manuscriptID])

        r = self.client.delete(f'/api/repository/bookmarks/{approved.manuscriptID}/')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(ManuscriptBookmark.objects.filter(user=self.other_student, manuscript=approved).exists())

    def test_cannot_bookmark_unapproved_or_invisible(self):
        pending = self._manuscript(self.student, status='pending')
        restricted = self._manuscript(self.student, status='approved', visibility='restricted')
        self.client.force_authenticate(user=self.other_student)

        r = self.client.post('/api/repository/bookmarks/', {'manuscriptID': pending.manuscriptID}, format='json')
        self.assertEqual(r.status_code, 404)
        r = self.client.post('/api/repository/bookmarks/', {'manuscriptID': restricted.manuscriptID}, format='json')
        self.assertEqual(r.status_code, 404)

    def test_detail_reports_bookmark_status(self):
        approved = self._manuscript(self.student, status='approved', visibility='institution')
        ManuscriptBookmark.objects.create(user=self.other_student, manuscript=approved)
        self.client.force_authenticate(user=self.other_student)
        r = self.client.get(f'/api/repository/manuscripts/{approved.manuscriptID}/')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data.get('is_bookmarked'))


class LegacyEndpointTests(RepositoryTestsBase):
    def test_legacy_search_no_longer_leaks_unapproved(self):
        self._manuscript(self.student, status='pending')
        self.client.force_authenticate(user=self.other_student)
        response = self.client.get('/api/manuscripts/?q=test')
        self.assertEqual(len(json.loads(response.content)), 0)
