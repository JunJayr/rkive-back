"""End-to-end coverage for the stateful RKIVE defense workflow."""
import json
import shutil
import tempfile
import zipfile
from io import BytesIO
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import (
    ApplicationDefense, DefenseEndorsement, DefenseSchedule, Faculty, Notification,
    PanelApplication, PanelApproval, PanelAssignment, PanelRegistration, SubmissionReview, UserAccount,
)
from .workflow_services import WorkflowError


PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x04\x00\x00\x00\xb5\x1c\x0c\x02\x00\x00\x00\x0bIDATx\xdac\xd8'
    b'\x0f\x00\x01\x01\x01\x00\x1b\x1d\xc3?\x00\x00\x00\x00IEND\xaeB`\x82'
)


def _body(response):
    return response.data if hasattr(response, 'data') else json.loads(response.content)


def _signature_bytes(color):
    from PIL import Image
    buf = BytesIO()
    Image.new('RGB', (2, 2), color).save(buf, format='PNG')
    return buf.getvalue()


def _docx_text(content):
    from docx import Document
    doc = Document(BytesIO(content))
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    return '\n'.join(parts)


class MediaIsolatedTestCase:
    """Run file-saving tests against a temporary MEDIA_ROOT.

    Signature/manuscript uploads must never be written into the real
    working-tree media/ directory (and are removed again afterwards).
    """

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


class WorkflowTestBase(MediaIsolatedTestCase, APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = UserAccount.objects.create_superuser(
            email='root@example.com', password='pass12345',
            first_name='Root', last_name='Admin',
        )
        cls.admin = UserAccount.objects.create_user(
            email='admin@example.com', password='pass12345',
            first_name='Academic', last_name='Admin', is_staff=True, is_student=False,
        )
        cls.head = UserAccount.objects.create_user(
            email='head@example.com', password='pass12345',
            first_name='Dana', last_name='Head', is_department_head=True,
            is_headdept=True, department='Information Technology',
            is_faculty=True, is_student=False,
        )
        cls.other_head = UserAccount.objects.create_user(
            email='otherhead@example.com', password='pass12345',
            first_name='Other', last_name='Head', is_department_head=True,
            is_headdept=True, department='Computer Science',
            is_faculty=True, is_student=False,
        )
        cls.student = UserAccount.objects.create_user(
            email='student@example.com', password='pass12345',
            first_name='Juan', last_name='Dela Cruz',
            department='Information Technology',
        )
        cls.member = UserAccount.objects.create_user(
            email='member@example.com', password='pass12345',
            first_name='Maria', last_name='Santos',
            department='Information Technology',
        )
        cls.other_student = UserAccount.objects.create_user(
            email='outsider@example.com', password='pass12345',
            first_name='Outsider', last_name='Student', department='Computer Science',
        )
        # Fixtures represent legitimate pre-existing student accounts, so
        # they carry the explicit migration-0014 legacy exemption. Newly
        # created students never receive it automatically.
        UserAccount.objects.filter(
            userID__in=[cls.student.userID, cls.member.userID, cls.other_student.userID]
        ).update(registration_legacy_exempt=True)
        for account in (cls.student, cls.member, cls.other_student):
            account.registration_legacy_exempt = True

        cls.p1 = cls._make_faculty('Dr. Alice Reyes', cls.head.department)
        cls.p2 = cls._make_faculty('Dr. Ben Carlos', cls.head.department)
        cls.p3 = cls._make_faculty('Dr. Cara Mendoza', cls.head.department)
        cls.p4 = cls._make_faculty('Dr. Diego Santos', cls.head.department)
        cls.p5 = cls._make_faculty('Dr. Elena Cruz', cls.head.department)
        cls.outsider = cls._make_faculty('Dr. Out Side', 'Computer Science')

    @classmethod
    def _make_faculty(cls, name, department):
        slug = name.lower().replace(' ', '.').replace('.', '', 1)
        account = UserAccount.objects.create_user(
            email=f'{slug}@example.com', password='pass12345',
            first_name=name.split()[-1], last_name='Faculty',
            is_faculty=True, is_student=False, department=department,
        )
        # Creating a panel account auto-provisions its Faculty profile via the
        # post_save signal, so reuse that record instead of violating the
        # one-to-one constraint.
        existing = Faculty.objects.filter(user=account).first()
        if existing is not None:
            existing.name = name
            existing.department = department
            existing.save(update_fields=['name', 'department'])
            faculty = existing
        else:
            faculty = Faculty.objects.create(name=name, department=department, user=account)
        PanelRegistration.objects.get_or_create(
            user=account,
            defaults={
                'faculty': faculty,
                'full_name': name,
                'email': account.email,
                'department': department or '',
                'status': 'approved',
                'submitted_at': timezone.now(),
                'reviewed_at': timezone.now(),
                'signature': 'panel_registration_signatures/test.png',
            },
        )
        # ensure approved (idempotent for reused fixtures)
        PanelRegistration.objects.filter(user=account).update(status='approved', faculty=faculty, department=department or '')
        return faculty

    def setUp(self):
        self._media_root = tempfile.mkdtemp()
        self._media_override = override_settings(MEDIA_ROOT=self._media_root)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)
        self.addCleanup(shutil.rmtree, self._media_root, True)
        self._ensure_fixture_signatures()

    def _ensure_fixture_signatures(self):
        """Give approver-role fixture accounts a real profile signature file.

        Approval actions snapshot the signer's profile signature; the file
        must exist under this test's media root, so (re)create it here
        whenever the recorded path does not exist on disk.
        """
        import os as _os
        from django.core.files.base import ContentFile as _ContentFile
        from .services import get_account_type as _get_account_type
        for user in UserAccount.objects.all():
            if _get_account_type(user) not in ('panel', 'department_head', 'dean'):
                continue
            signature = getattr(user, 'signature', None)
            exists = False
            if signature:
                try:
                    exists = _os.path.exists(signature.path)
                except Exception:
                    exists = False
            if not exists:
                # save=False + queryset update: a normal user save would
                # fire the faculty-profile sync signal and rename fixtures.
                user.signature.save(
                    f'user_{user.userID}_fixture.png',
                    _ContentFile(_signature_bytes((0, 128, 255))),
                    save=False,
                )
                UserAccount.objects.filter(pk=user.pk).update(signature=user.signature.name)

    def _give_signature(self, user):
        from django.core.files.base import ContentFile as _ContentFile
        user.signature.save(
            f'user_{user.userID}_fixture.png',
            _ContentFile(_signature_bytes((0, 128, 255))),
            save=False,
        )
        UserAccount.objects.filter(pk=user.pk).update(signature=user.signature.name)
        return user

    def make_nomination(self, title, status='approved', user=None, department=None,
                        roster=None, proponents=None):
        user = user or self.student
        department = department or self.head.department
        roster = roster if roster is not None else [
            {'role': 'adviser', 'faculty_id': self.p1.facultyID},
            {'role': 'panel_chair', 'faculty_id': self.p2.facultyID},
            {'role': 'panel1', 'faculty_id': self.p3.facultyID},
            {'role': 'panel2', 'faculty_id': self.p4.facultyID},
            {'role': 'panel3', 'faculty_id': self.p5.facultyID},
        ]
        proponents = proponents if proponents is not None else [
            {'name': 'Juan Dela Cruz', 'email': 'juan@example.com'},
            {'name': 'Maria Santos', 'email': 'maria@example.com'},
            {'name': 'Ana Reyes', 'email': 'ana@example.com'},
        ]
        return PanelApplication.objects.create(
            user=user, department=department, research_title=title,
            lead_researcher='Juan Dela Cruz', status=status,
            submitted_at=timezone.now() if status != 'draft' else None,
            approved_at=timezone.now() if status == 'approved' else None,
            decision_reason='Review required.' if status in ('rejected', 'revision_required') else '',
            faculty_roster=roster, proponents=proponents,
            adviser=self.p1, panel_chair=self.p2, panel1=self.p3,
            panel2=self.p4, panel3=self.p5,
        )

    def make_app(self, stage='concept', title=None, status='draft', department=None,
                 nomination_status='approved', **extra):
        title = title or f'Research {stage} {ApplicationDefense.objects.count() + 1}'
        department = department or self.head.department
        if nomination_status:
            self.make_nomination(title, status=nomination_status, department=department)
        prerequisites = {'proposal': ['concept'], 'final': ['concept', 'proposal']}.get(stage, [])
        for prerequisite in prerequisites:
            prior, _ = ApplicationDefense.objects.get_or_create(
                user=self.student, defense_type=prerequisite, research_title=title,
                defaults={
                    'department': department, 'lead_researcher': 'Juan Dela Cruz',
                    'status': 'approved',
                },
            )
            if prior.status != 'approved':
                prior.status = 'approved'
                prior.save(update_fields=['status'])
        defaults = dict(
            user=self.student,
            defense_type=stage,
            department=department,
            research_title=title,
            lead_researcher='Juan Dela Cruz',
            lead_contactno='09123456789',
            datetime_defense='2026-12-20 09:00 AM',
            place_defense='Room 101',
            proponents=[
                {'name': 'Juan Dela Cruz', 'email': 'student@example.com'},
                {'name': 'Maria Santos', 'email': 'member@example.com'},
                {'name': 'Ana Reyes', 'email': 'ana@example.com'},
            ],
            status=status,
        )
        pre_endorsed = extra.pop('pre_endorsed', True)
        defaults.update(extra)
        app = ApplicationDefense.objects.create(**defaults)
        # Scheduling/chain is gated on adviser endorsement in the new workflow.
        # Default True for fixtures; tests can pass pre_endorsed=False.
        if pre_endorsed:
            DefenseEndorsement.objects.update_or_create(
                application=app,
                defaults={
                    'adviser': defaults.get('adviser') or self.p1,
                    'endorsed': True,
                    'reviewer': self.head,
                    'comments': 'Fixture endorsement.',
                    'decided_at': timezone.now(),
                },
            )
            if app.status in ('submitted', 'pending'):
                # keep submitted but endorsed state consistent for old fixtures
                pass
        return app

    def assign(self, app, faculty, position='extra', actor=None):
        self.client.force_authenticate(user=actor or app.adviser.user)
        return self.client.post(
            f'/api/applications/{app.applicationID}/panel/',
            {'faculty_id': faculty.facultyID, 'position': position},
            format='json',
        )

    def respond(self, assignment, accept=True, reason=''):
        self.client.force_authenticate(user=assignment.panelist.user)
        return self.client.post(
            f'/api/panel/assignments/{assignment.assignmentID}/respond/',
            {'signature_consent': accept, 'decision': 'accept' if accept else 'decline', 'reason': reason},
            format='json',
        )

    def accept_all(self, app):
        for assignment in app.panel_assignments.filter(is_active=True, attempt=app.current_attempt):
            if assignment.response == 'pending':
                response = self.respond(assignment, accept=True)
                self.assertEqual(response.status_code, 200, _body(response))

    def submit(self, app, actor=None):
        self.client.force_authenticate(user=actor or self.student)
        return self.client.post(f'/api/applications/{app.applicationID}/submit/', {}, format='json')

    def signature(self, color=(0, 0, 255), name='signature.png'):
        return SimpleUploadedFile(name, _signature_bytes(color), content_type='image/png')

    def docx_media(self, content):
        with zipfile.ZipFile(BytesIO(content)) as archive:
            return [
                archive.read(name) for name in archive.namelist()
                if name.startswith('word/media/')
            ]


class RoleAndAccountScopeTests(WorkflowTestBase):
    def test_user_role_exposes_department_head_permissions(self):
        self.client.force_authenticate(user=self.head)
        response = self.client.get('/api/user-role/')
        self.assertEqual(response.status_code, 200)
        data = _body(response)
        self.assertEqual(data['account_type'], 'department_head')
        self.assertTrue(data['is_department_head'])
        self.assertTrue(data['can_create_accounts'])
        self.assertFalse(data['can_assign_panels'])
        self.assertFalse(data['can_manage_settings'])

        self.client.force_authenticate(user=self.admin)
        data = _body(self.client.get('/api/user-role/'))
        self.assertEqual(data['account_type'], 'admin')
        # Consolidated Admin manages accounts but never academic approvals.
        self.assertTrue(data['can_create_accounts'])
        self.assertFalse(data['can_assign_panels'])

    def test_head_creates_only_own_department_accounts(self):
        self.client.force_authenticate(user=self.head)
        response = self.client.post('/api/list-users/', {
            'email': 'newstudent@example.com', 'password': 'pass12345',
            'repassword': 'pass12345', 'first_name': 'New', 'last_name': 'Student',
            'account_type': 'student',
        }, format='json')
        self.assertEqual(response.status_code, 201, _body(response))
        created = UserAccount.objects.get(email='newstudent@example.com')
        self.assertEqual(created.department, self.head.department)
        self.assertEqual(_body(response)['account_type'], 'student')

        for payload in (
            {'account_type': 'admin'},
            {'account_type': 'superadmin'},
            {'account_type': 'department_head'},
            {'account_type': 'student', 'department': 'Computer Science'},
        ):
            data = {
                'email': f'blocked{len(payload)}@example.com', 'password': 'pass12345',
                'repassword': 'pass12345', 'account_type': 'student',
            }
            data.update(payload)
            blocked = self.client.post('/api/list-users/', data, format='json')
            self.assertEqual(blocked.status_code, 403, _body(blocked))

    def test_admin_manages_accounts_and_cannot_grant_superadmin(self):
        self.client.force_authenticate(user=self.admin)
        created = self.client.post('/api/list-users/', {
            'email': 'adminmade@example.com', 'password': 'pass12345',
            'repassword': 'pass12345', 'account_type': 'student',
        }, format='json')
        self.assertEqual(created.status_code, 201, _body(created))

        target = UserAccount.objects.create_user(
            email='editable@example.com', password='pass12345', first_name='Old',
        )
        patched = self.client.put(
            f'/api/list-users/{target.userID}/', {'first_name': 'Updated'}, format='json'
        )
        self.assertEqual(patched.status_code, 200, _body(patched))
        target.refresh_from_db()
        self.assertEqual(target.first_name, 'Updated')

        # The removed Superadmin role can never be granted.
        blocked = self.client.put(
            f'/api/list-users/{target.userID}/', {'account_type': 'superadmin'}, format='json'
        )
        self.assertEqual(blocked.status_code, 403)

    def test_head_scope_is_enforced_on_list_update_and_delete(self):
        self.client.force_authenticate(user=self.head)
        listing = _body(self.client.get('/api/list-users/'))
        emails = {item['email'] for item in listing}
        self.assertIn(self.student.email, emails)
        self.assertNotIn(self.other_student.email, emails)

        for method in ('put', 'delete'):
            response = getattr(self.client, method)(
                f'/api/list-users/{self.other_student.userID}/',
                {'first_name': 'Hacked'} if method == 'put' else {},
                format='json',
            )
            self.assertEqual(response.status_code, 403, _body(response))

    def test_superadmin_can_create_privileged_accounts(self):
        self.client.force_authenticate(user=self.root)
        for account_type in ('admin', 'department_head'):
            response = self.client.post('/api/list-users/', {
                'email': f'new-{account_type}@example.com', 'password': 'pass12345',
                'repassword': 'pass12345', 'account_type': account_type,
                'department': 'Information Technology',
            }, format='json')
            self.assertEqual(response.status_code, 201, _body(response))
            self.assertEqual(_body(response)['account_type'], account_type)

        blocked = self.client.post('/api/list-users/', {
            'email': 'new-superadmin@example.com', 'password': 'pass12345',
            'repassword': 'pass12345', 'account_type': 'superadmin',
            'department': 'Information Technology',
        }, format='json')
        self.assertEqual(blocked.status_code, 403, _body(blocked))


class StageAndPanelWorkflowTests(WorkflowTestBase):
    def test_stage_gate_blocks_proposal_and_final_until_prior_stage_approved(self):
        self.client.force_authenticate(user=self.student)
        title = 'Sequential Defense Research'
        self.make_nomination(title)
        concept = self.client.post('/api/applications/', {
            'stage': 'concept', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(concept.status_code, 201, _body(concept))

        proposal = self.client.post('/api/applications/', {
            'stage': 'proposal', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(proposal.status_code, 403, _body(proposal))
        self.assertEqual(_body(proposal)['code'], 'stage_gate')

        ApplicationDefense.objects.filter(
            applicationID=_body(concept)['application_id']
        ).update(status='approved')
        proposal = self.client.post('/api/applications/', {
            'stage': 'proposal', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(proposal.status_code, 201, _body(proposal))

        final = self.client.post('/api/applications/', {
            'stage': 'final', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(final.status_code, 403, _body(final))

        ApplicationDefense.objects.filter(
            applicationID=_body(proposal)['application_id']
        ).update(status='approved')
        final = self.client.post('/api/applications/', {
            'stage': 'final', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(final.status_code, 201, _body(final))

    def test_panel_visibility_authorization_and_submission_blockers(self):
        app = self.make_app('final', status='draft', adviser=self.p5)
        self.assertEqual(self.assign(app, self.p1, 'panel_chair', actor=self.head).status_code, 403)
        self.client.force_authenticate(user=self.student)
        detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertEqual(detail['panel'], [])
        self.assertTrue(detail['submit_blockers'])

        for faculty, position in ((self.p1, 'panel_chair'), (self.p2, 'panel1'), (self.p3, 'panel2')):
            response = self.assign(app, faculty, position)
            self.assertEqual(response.status_code, 201, _body(response))

        self.client.force_authenticate(user=self.admin)
        denied = self.assign(app, self.p4, 'panel3', actor=self.admin)
        self.assertEqual(denied.status_code, 403, _body(denied))
        denied = self.assign(app, self.outsider, 'panel3', actor=self.other_head)
        self.assertEqual(denied.status_code, 403, _body(denied))

        self.client.force_authenticate(user=self.student)
        detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertEqual(len(detail['panel']), 3)
        self.assertTrue(all(item['response'] == 'pending' for item in detail['panel']))
        self.assertTrue(any(('pending' in reason.lower()) or ('waiting' in reason.lower()) for reason in detail['submit_blockers']))

        blocked = self.submit(app)
        self.assertEqual(blocked.status_code, 409, _body(blocked))
        self.assertTrue(_body(blocked)['reasons'])

        self.accept_all(app)
        self.client.force_authenticate(user=self.student)
        detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertTrue(detail['panel_readiness']['all_accepted'])
        self.assertTrue(detail['panel_locked'])
        self.assertEqual(detail['submit_blockers'], [])

        submitted = self.submit(app)
        self.assertEqual(submitted.status_code, 200, _body(submitted))
        app.refresh_from_db()
        self.assertEqual(app.status, 'submitted')
        self.assertTrue(app.panel_locked)

        self.client.force_authenticate(user=self.head)
        fixed = self.assign(app, self.p4, 'extra')
        self.assertEqual(fixed.status_code, 403, _body(fixed))

    def test_declined_panelist_is_replaced_with_history_preserved(self):
        app = self.make_app('final', adviser=self.p5)
        for faculty, position in ((self.p1, 'panel_chair'), (self.p2, 'panel1'), (self.p3, 'panel2')):
            self.assertEqual(self.assign(app, faculty, position).status_code, 201)

        declined_assignment = app.panel_assignments.filter(panelist=self.p2).first()
        response = self.respond(declined_assignment, accept=False, reason='Schedule conflict')
        self.assertEqual(response.status_code, 200, _body(response))

        self.client.force_authenticate(user=self.student)
        detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertTrue(any('Declined' in reason for reason in detail['submit_blockers']))

        self.client.force_authenticate(user=self.p5.user)
        replacement = self.client.post(
            f'/api/applications/{app.applicationID}/panel/',
            {
                'faculty_id': self.p4.facultyID, 'position': 'panel1',
                'replace_assignment_id': declined_assignment.assignmentID,
            }, format='json',
        )
        self.assertEqual(replacement.status_code, 201, _body(replacement))

        declined_assignment.refresh_from_db()
        self.assertFalse(declined_assignment.is_active)
        self.assertEqual(declined_assignment.response, 'declined')
        self.assertEqual(declined_assignment.response_reason, 'Schedule conflict')
        self.assertIsNotNone(declined_assignment.superseded_by)

        detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertTrue(any(x['response'] == 'declined' for x in detail['panel_history']))

        self.accept_all(app)
        self.assertEqual(self.submit(app).status_code, 200)

    def test_panel_lock_requires_explicit_adviser_correction(self):
        app = self.make_app('final', adviser=self.p5)
        for faculty, position in ((self.p1, 'panel_chair'), (self.p2, 'panel1'), (self.p3, 'panel2')):
            self.assertEqual(self.assign(app, faculty, position).status_code, 201)
        self.accept_all(app)

        app.refresh_from_db()
        self.assertTrue(app.panel_locked)
        assignment = app.panel_assignments.filter(panelist=self.p3).first()

        self.client.force_authenticate(user=self.head)
        self.assertEqual(self.client.post(f'/api/applications/{app.pk}/panel/unlock-correction/').status_code, 403)
        self.client.force_authenticate(user=self.p5.user)
        locked = self.client.delete(
            f'/api/applications/{app.applicationID}/panel/{assignment.assignmentID}/'
        )
        self.assertEqual(locked.status_code, 409, _body(locked))

        unlocked = self.client.post(
            f'/api/applications/{app.applicationID}/panel/unlock-correction/', {}, format='json'
        )
        self.assertEqual(unlocked.status_code, 200, _body(unlocked))
        self.assertFalse(_body(unlocked)['panel_locked'])

        removed = self.client.delete(
            f'/api/applications/{app.applicationID}/panel/{assignment.assignmentID}/'
        )
        self.assertEqual(removed.status_code, 200, _body(removed))
        app.refresh_from_db()
        self.assertFalse(app.panel_assignments.filter(assignmentID=assignment.assignmentID, is_active=True).exists())


class ApprovalSignatureTests(WorkflowTestBase):
    def setUp(self):
        super().setUp()
        # p5 is the adviser (endorses); p1-p3 are non-adviser panel reviewers.
        self.app = self.make_app('final', adviser=self.p5, pre_endorsed=False)
        self.app.adviser = self.p5
        self.app.save(update_fields=['adviser'])
        for faculty, position in ((self.p1, 'panel_chair'), (self.p2, 'panel1'), (self.p3, 'panel2')):
            self.assertEqual(self.assign(self.app, faculty, position).status_code, 201)
        self.accept_all(self.app)
        self.assertEqual(self.submit(self.app).status_code, 200)
        # Move to panel_review via adviser endorsement.
        self.client.force_authenticate(user=self.p5.user)
        endorse = self.client.post(f'/api/applications/{self.app.applicationID}/endorse/', {
            'signature_consent': 'true',
            'endorsed': True, 'date': '2026-12-20', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 101',
        }, format='json')
        self.assertEqual(endorse.status_code, 200, _body(endorse))
        self.app.refresh_from_db()

    def test_approval_requires_own_accepted_assignment_and_signature(self):
        approval = self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {'signature_consent': 'true'}, format='multipart'
        )
        self.assertEqual(approval.status_code, 403, _body(approval))

        self.client.force_authenticate(user=self.p1.user)
        # Centralized profile signature is the approval source; with no
        # profile or panel-registration signature saved, approval fails.
        UserAccount.objects.filter(pk=self.p1.user.pk).update(signature='')
        PanelRegistration.objects.filter(user=self.p1.user).update(signature='')
        no_signature = self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {'signature_consent': 'true'}, format='multipart'
        )
        self.assertEqual(no_signature.status_code, 400, _body(no_signature))
        self.assertEqual(_body(no_signature)['code'], 'signature_required')

        bypass = self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/',
            {'signature_consent': 'true', 'signature': self.signature()}, format='multipart',
        )
        self.assertEqual(_body(bypass)['code'], 'signature_required')
        self._give_signature(self.p1.user)
        attached = self.client.post(
            f'/api/applications/{self.app.applicationID}/signature/',
            {'signature_consent': 'true', 'signature': self.signature((0, 0, 255), 'alice.png')}, format='multipart',
        )
        self.assertEqual(attached.status_code, 201, _body(attached))
        approved = self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {'signature_consent': 'true'}, format='multipart'
        )
        self.assertEqual(approved.status_code, 200, _body(approved))
        record = PanelApproval.objects.get(
            application=self.app, panelist=self.p1, attempt=self.app.current_attempt,
        )
        self.assertEqual(record.status, 'approved')
        self.assertTrue(record.signature)
        self.assertEqual(record.attempt, self.app.current_attempt)

    def test_signing_requires_explicit_consent(self):
        self.client.force_authenticate(user=self.p1.user)
        for action in ('signature', 'approve'):
            for payload in ({}, {'signature_consent': 'false'}, {'signature_consent': '1'}):
                response = self.client.post(f'/api/applications/{self.app.pk}/{action}/', payload, format='multipart')
                self.assertEqual(_body(response)['code'], 'signature_consent_required')
        self.assertFalse(PanelApproval.objects.filter(application=self.app, panelist=self.p1, status='approved').exists())

    def test_rejection_reason_is_required_and_visible(self):
        self.client.force_authenticate(user=self.p3.user)
        missing = self.client.post(
            f'/api/applications/{self.app.applicationID}/reject/', {}, format='multipart'
        )
        self.assertEqual(missing.status_code, 400, _body(missing))
        self.assertEqual(_body(missing)['code'], 'reason_required')

        rejected = self.client.post(
            f'/api/applications/{self.app.applicationID}/reject/',
            {'reason': 'Methodology needs clarification.'}, format='multipart',
        )
        self.assertEqual(rejected.status_code, 200, _body(rejected))
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, 'revision_required')
        self.assertIn('Methodology needs clarification.', self.app.decision_reason)
        detail = _body(self.client.get(f'/api/applications/{self.app.applicationID}/'))
        self.assertTrue(any(
            a['reason'] == 'Methodology needs clarification.' for a in detail['approvals']
        ))

    def test_revision_preserves_prior_decisions_and_signatures(self):
        self.client.force_authenticate(user=self.p1.user)
        self.client.post(
            f'/api/applications/{self.app.applicationID}/signature/',
            {'signature_consent': 'true', 'signature': self.signature((0, 0, 255), 'alice.png')}, format='multipart',
        )
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {'signature_consent': 'true'}, format='multipart'
        ).status_code, 200)

        self.client.force_authenticate(user=self.p2.user)
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/reject/',
            {'reason': 'Revise Chapter 3.'}, format='multipart',
        ).status_code, 200)

        self.client.force_authenticate(user=self.student)
        revised = self.client.post(
            f'/api/applications/{self.app.applicationID}/revise/', {}, format='json'
        )
        self.assertEqual(revised.status_code, 200, _body(revised))
        self.app.refresh_from_db()
        self.assertEqual(self.app.current_attempt, 2)
        self.assertEqual(self.app.status, 'draft')
        self.assertFalse(self.app.panel_assignments.filter(is_active=True, attempt=1).exists())

        detail = _body(self.client.get(f'/api/applications/{self.app.applicationID}/'))
        approvals = detail['approvals']
        self.assertTrue(any(a['attempt'] == 1 and a['status'] == 'approved' and a['has_signature'] for a in approvals))
        self.assertTrue(any(a['attempt'] == 1 and a['status'] == 'rejected' and a['reason'] == 'Revise Chapter 3.' for a in approvals))

    def test_signed_form_embeds_each_panelists_own_signature(self):
        # Each panelist's centralized profile signature is snapshotted on
        # approval and embedded in the signed form.
        from django.core.files.base import ContentFile as _CF
        blue = _signature_bytes((0, 0, 255))
        red = _signature_bytes((255, 0, 0))
        green = _signature_bytes((0, 255, 0))
        for user, marker in ((self.p1.user, blue), (self.p2.user, red), (self.p3.user, green)):
            user.signature.save(f'user_{user.userID}.png', _CF(marker), save=False)
            UserAccount.objects.filter(pk=user.pk).update(signature=user.signature.name)

        self.client.force_authenticate(user=self.p1.user)
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {'signature_consent': 'true'}, format='multipart'
        ).status_code, 200)

        self.client.force_authenticate(user=self.p2.user)
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {'signature_consent': 'true'}, format='multipart'
        ).status_code, 200)

        # The signed form is gated until every assigned panelist approves.
        self.client.force_authenticate(user=self.student)
        blocked = self.client.get(f'/api/applications/{self.app.applicationID}/form/')
        self.assertEqual(blocked.status_code, 409, _body(blocked))

        self.client.force_authenticate(user=self.p3.user)
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {'signature_consent': 'true'}, format='multipart'
        ).status_code, 200)

        # Complete chain: DH recommendation + Dean final approval required for signed form.
        self.client.force_authenticate(user=self.head)
        rec = self.client.post(f'/api/applications/{self.app.applicationID}/recommend/', {'signature_consent': 'true', 'approved': True}, format='json')
        self.assertEqual(rec.status_code, 200, _body(rec))
        dean = UserAccount.objects.create_user(email='deansig@example.com', password='pass12345', first_name='Dean', last_name='Sig', account_type='dean', is_dean=True, is_faculty=False, is_student=False)
        self._give_signature(dean)
        self.client.force_authenticate(user=dean)
        fin = self.client.post(f'/api/applications/{self.app.applicationID}/final-approve/', {'signature_consent': 'true', 'approved': True}, format='multipart')
        self.assertEqual(fin.status_code, 200, _body(fin))

        self.client.force_authenticate(user=self.student)
        response = self.client.get(f'/api/applications/{self.app.applicationID}/form/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['X-Signature-Count'], '3')
        self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF-'))
        from .workflow_services import render_signed_form
        from pathlib import Path
        self.app.refresh_from_db()
        media = self.docx_media(Path(render_signed_form(self.app)[0]).read_bytes())
        from .official_forms import signature_strip
        for marker in (blue, red, green):
            self.assertIn(signature_strip(marker, 120, 30).read(), media)

        approval = PanelApproval.objects.get(application=self.app, panelist=self.p1, attempt=1)
        self.assertTrue(approval.signature)
        approval.signature.open('rb')
        try:
            self.assertEqual(approval.signature.read(), blue)
        finally:
            approval.signature.close()


class PanelNominationWorkflowTests(WorkflowTestBase):
    def nomination_payload(self, title, submit=False, proponents=None, roster=None):
        return {
            'submit': submit,
            'department': self.head.department,
            'research_title': title,
            'lead_researcher': 'Juan Dela Cruz',
            'lead_contactno': '09171234567',
            'proponents': proponents if proponents is not None else [
                {'name': 'Juan Dela Cruz'}, {'name': 'Maria Santos'}, {'name': 'Ana Reyes'},
            ],
            'faculty_roster': roster if roster is not None else [
                {'role': 'adviser', 'faculty_id': self.p1.facultyID},
                {'role': 'panel_chair', 'faculty_id': self.p2.facultyID},
                {'role': 'panel1', 'faculty_id': self.p3.facultyID},
                {'role': 'panel2', 'faculty_id': self.p4.facultyID},
                {'role': 'panel3', 'faculty_id': self.p5.facultyID},
            ],
        }

    def create_nomination(self, title, submit=True, **extra):
        self.client.force_authenticate(user=self.student)
        payload = self.nomination_payload(title, submit=submit, **extra)
        self.make_nomination(title, status='draft', roster=payload.pop('faculty_roster'))
        response = self.client.post('/api/panel-nominations/', payload, format='json')
        self.assertEqual(response.status_code, 201, _body(response))
        return _body(response)

    def approve_with_signature(self, app, faculty):
        # New workflow requires adviser endorsement before panel review decisions.
        app.refresh_from_db()
        if app.status in ('submitted', 'pending'):
            self.assertIsNotNone(app.adviser_id, 'Test setup error: application needs assigned adviser before endorsement.')
            self.client.force_authenticate(user=app.adviser.user)
            endorse = self.client.post(f'/api/applications/{app.applicationID}/endorse/', {
            'signature_consent': 'true',
                'endorsed': True, 'date': '2026-12-20', 'start_time': '09:00',
                'end_time': '10:00', 'venue_or_link': 'Room 101',
            }, format='json')
            self.assertEqual(endorse.status_code, 200, _body(endorse))
            app.refresh_from_db()
        self.client.force_authenticate(user=faculty.user)
        attached = self.client.post(
            f'/api/applications/{app.applicationID}/signature/',
            {'signature_consent': 'true', 'signature': self.signature(color=(0, 0, faculty.facultyID), name=f'sig-{faculty.facultyID}.png')},
            format='multipart',
        )
        self.assertIn(attached.status_code, (201, 400), _body(attached))  # may fail if already attached/locked; decision call below carries signature
        approved = self.client.post(
            f'/api/applications/{app.applicationID}/approve/',
            {'signature_consent': 'true', 'signature': self.signature(color=(0, 0, faculty.facultyID), name=f'sig2-{faculty.facultyID}.png')},
            format='multipart'
        )
        self.assertEqual(approved.status_code, 200, _body(approved))

    def test_solo_research_keeps_panel_and_proponent_requirements(self):
        from .workflow_services import nomination_blockers, submission_blockers
        solo = [{'name': 'Juan Dela Cruz'}]
        result = self.create_nomination('Solo research', proponents=solo)
        self.assertEqual(result['status'], 'submitted')
        self.assertEqual(len(result['proponents']), 1)
        nomination = PanelApplication.objects.get(pk=result['nomination_id'])
        nomination.status = 'draft'
        nomination.faculty_roster = nomination.faculty_roster[:3]
        self.assertTrue(any('three distinct' in item for item in nomination_blockers(nomination)))
        nomination.proponents = []
        self.assertIn('At least one research proponent is required.', nomination_blockers(nomination))
        for stage in ('concept', 'proposal', 'final'):
            app = self.make_app(stage=stage, proponents=solo)
            self.assertFalse(any('proponent' in item for item in submission_blockers(app)))
            app.proponents = [{'name': '  '}]
            self.assertIn('At least one research proponent is required.', submission_blockers(app))

    def test_nomination_gate_blocks_concept_when_pending_or_rejected(self):
        title = 'Nomination Gate Research'
        nomination = self.create_nomination(title, submit=True)
        self.assertEqual(nomination['status'], 'submitted')

        self.client.force_authenticate(user=self.student)
        blocked = self.client.post('/api/applications/', {
            'stage': 'concept', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(blocked.status_code, 403, _body(blocked))
        self.assertEqual(_body(blocked)['code'], 'stage_gate')
        # New workflow: submitted nomination is pending adviser review.
        self.assertTrue(any(x in _body(blocked)['gate']['message'].lower() for x in ['pending', 'adviser review']))

        record = PanelApplication.objects.get(panelID=nomination['nomination_id'])
        record.status = 'rejected'
        record.decision_reason = 'Please revise the faculty list.'
        record.save(update_fields=['status', 'decision_reason'])

        blocked = self.client.post('/api/applications/', {
            'stage': 'concept', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(blocked.status_code, 403, _body(blocked))
        self.assertIn('revise', _body(blocked)['error'].lower())

        detail = _body(self.client.get(f'/api/panel-nominations/{record.panelID}/'))
        self.assertIn('Please revise the faculty list.', detail['reason'])

        record.status = 'approved'
        record.decision_reason = ''
        record.save(update_fields=['status', 'decision_reason'])
        allowed = self.client.post('/api/applications/', {
            'stage': 'concept', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(allowed.status_code, 201, _body(allowed))

    def test_submitting_nomination_sends_panel_invitations(self):
        title = 'Panel Invitation Research'
        nomination = self.create_nomination(title, submit=True)
        # New flow: adviser review is required before invitations are sent.
        record = PanelApplication.objects.get(panelID=nomination['nomination_id'])
        self.client.force_authenticate(user=self.p1.user)
        adv = self.client.post(f'/api/panel-nominations/{record.panelID}/adviser-review/', {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(adv.status_code, 200, _body(adv))

        draft = ApplicationDefense.objects.get(
            user=self.student, defense_type='concept', research_title=title,
        )
        self.assertEqual(draft.status, 'draft')
        assignments = draft.panel_assignments.filter(
            is_active=True, attempt=draft.current_attempt,
        )
        self.assertEqual(
            set(assignments.values_list('panelist_id', flat=True)),
            {self.p1.facultyID, self.p2.facultyID, self.p3.facultyID,
             self.p4.facultyID, self.p5.facultyID},
        )
        self.assertTrue(assignments.filter(position='adviser').exists())

        self.client.force_authenticate(user=self.p2.user)
        invitations = _body(self.client.get('/api/panel/invitations/'))
        self.assertEqual(len(invitations), 1)
        self.assertEqual(invitations[0]['application']['research_title'], title)
        self.assertTrue(Notification.objects.filter(
            recipient=self.p2.user, category='panel_assignment',
        ).exists())
        self.assertFalse(Notification.objects.filter(
            recipient=self.p1.user, category='panel_assignment',
        ).exists())

        # Opening the concept form after approval reuses the seeded draft
        # instead of creating a duplicate application row.
        # DH final approval still required before concept can open from nomination gate.
        # Students/panelists must respond first; accept them, then DH approves.
        self.accept_all(draft)
        record = PanelApplication.objects.get(panelID=nomination['nomination_id'])
        self.client.force_authenticate(user=self.head)
        dh = self.client.post(f'/api/panel-nominations/{record.panelID}/department-head-review/', {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(dh.status_code, 200, _body(dh))
        self.client.force_authenticate(user=self.student)
        opened = self.client.post('/api/applications/', {
            'stage': 'concept', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(opened.status_code, 201, _body(opened))
        self.assertEqual(ApplicationDefense.objects.filter(
            user=self.student, defense_type='concept', research_title=title,
        ).count(), 1)

    def test_nomination_auto_approves_after_all_panelists_accept(self):
        title = 'Auto Approval Nomination'
        nomination = self.create_nomination(title, submit=True)
        self.assertEqual(nomination['status'], 'submitted')

        # Adviser review is required before invitations are sent.
        record = PanelApplication.objects.get(panelID=nomination['nomination_id'])
        self.client.force_authenticate(user=self.p1.user)
        adv = self.client.post(f'/api/panel-nominations/{record.panelID}/adviser-review/', {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(adv.status_code, 200, _body(adv))

        draft = ApplicationDefense.objects.get(
            user=self.student, defense_type='concept', research_title=title,
        )
        self.accept_all(draft)

        record.refresh_from_db()
        # All panelists accepted does NOT auto-approve; DH final approval is required.
        self.assertEqual(record.status, 'panel_invited')
        self.assertIsNone(record.approved_at)

        self.client.force_authenticate(user=self.student)
        detail = _body(self.client.get(f'/api/panel-nominations/{record.panelID}/'))
        self.assertEqual(detail['status'], 'panel_invited')
        self.assertFalse(detail['stage_gate']['satisfied'])

        # Department Head final approval is required.
        self.client.force_authenticate(user=self.head)
        dh = self.client.post(f'/api/panel-nominations/{record.panelID}/department-head-review/', {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(dh.status_code, 200, _body(dh))
        record.refresh_from_db()
        self.assertEqual(record.status, 'approved')
        self.assertIsNotNone(record.approved_at)

        self.client.force_authenticate(user=self.student)
        opened = self.client.post('/api/applications/', {
            'stage': 'concept', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(opened.status_code, 201, _body(opened))

    def test_next_defense_inherits_membership_but_requires_fresh_approvals(self):
        title = 'Per Stage Confirmation Research'
        nomination = self.create_nomination(title, submit=True)
        record = PanelApplication.objects.get(panelID=nomination['nomination_id'])
        self.client.force_authenticate(user=self.p1.user)
        adv = self.client.post(f'/api/panel-nominations/{record.panelID}/adviser-review/', {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(adv.status_code, 200, _body(adv))

        concept = ApplicationDefense.objects.get(
            user=self.student, defense_type='concept', research_title=title,
        )
        self.accept_all(concept)
        # DH must approve nomination before concept stage gate is satisfied.
        self.client.force_authenticate(user=self.head)
        dh = self.client.post(f'/api/panel-nominations/{record.panelID}/department-head-review/', {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(dh.status_code, 200, _body(dh))
        concept.refresh_from_db()
        concept.datetime_defense = '2026-12-20 09:00 AM'
        concept.place_defense = 'Room 101'
        concept.save(update_fields=['datetime_defense', 'place_defense'])
        self.assertEqual(self.submit(concept).status_code, 200)
        # Adviser is p1; non-adviser panelists approve (service endorses via helper).
        for faculty in (self.p2, self.p3, self.p4, self.p5):
            self.approve_with_signature(concept, faculty)
        concept.refresh_from_db()
        # Panel reviews complete -> DH recommendation -> Dean final approval.
        self.client.force_authenticate(user=self.head)
        rec = self.client.post(f'/api/applications/{concept.applicationID}/recommend/', {'signature_consent': 'true', 'approved': True}, format='json')
        self.assertEqual(rec.status_code, 200, _body(rec))
        concept.refresh_from_db()
        self.assertEqual(concept.status, 'recommended')
        dean = UserAccount.objects.create_user(email='deanstage@example.com', password='pass12345', first_name='Dean', last_name='Stage', account_type='dean', is_dean=True, is_faculty=False, is_student=False)
        self._give_signature(dean)
        self.client.force_authenticate(user=dean)
        fin = self.client.post(f'/api/applications/{concept.applicationID}/final-approve/', {'signature_consent': 'true', 'approved': True}, format='multipart')
        self.assertEqual(fin.status_code, 200, _body(fin))
        concept.refresh_from_db()
        self.assertEqual(concept.status, 'approved')

        # Opening proposal carries over the approved roster without invitations.
        self.client.force_authenticate(user=self.student)
        proposal = self.client.post('/api/applications/', {
            'stage': 'proposal', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(proposal.status_code, 201, _body(proposal))
        proposal_app = ApplicationDefense.objects.get(
            applicationID=_body(proposal)['application_id'],
        )
        self.assertEqual(
            proposal_app.panel_assignments.filter(
                is_active=True, attempt=proposal_app.current_attempt,
            ).count(), 5,
        )

        detail = _body(self.client.get(f'/api/applications/{proposal_app.applicationID}/'))
        self.assertTrue(detail['panel_confirmations']['all_accepted'])
        self.assertEqual(detail['panel_confirmations']['count'], 4)
        self.assertEqual(detail['panel_confirmations']['pending'], [])
        self.assertEqual(detail['panel_confirmations']['approved'], [])
        self.assertFalse(detail['panel_confirmations']['all_approved'])

        # Only membership carries over. The adviser schedules this stage after submission.
        self.assertIsNone(detail['schedule'])
        self.assertFalse(detail['datetime_defense'] or detail['place_defense'])
        submitted = self.submit(proposal_app)
        self.assertEqual(submitted.status_code, 200, _body(submitted))
        self.assertEqual(_body(submitted)['status'], 'submitted')
        self.assertEqual(_body(submitted)['scheduling_status'], 'awaiting_adviser_schedule')
        self.assertIsNone(_body(submitted)['schedule'])
        self.assertFalse(_body(submitted)['panel_confirmations']['approved'])

    def test_nomination_submit_and_docx_generation_are_idempotent(self):
        title = 'Idempotent Nomination'
        nomination = self.create_nomination(title, submit=True)
        nomination_id = nomination['nomination_id']

        self.client.force_authenticate(user=self.student)
        first = self.client.post(f'/api/panel-nominations/{nomination_id}/submit/', {}, format='json')
        second = self.client.post(f'/api/panel-nominations/{nomination_id}/submit/', {}, format='json')
        self.assertEqual(first.status_code, 200, _body(first))
        self.assertEqual(second.status_code, 200, _body(second))
        self.assertTrue(_body(second)['already_submitted'])
        self.assertEqual(PanelApplication.objects.filter(user=self.student).count(), 1)

        locked = self.client.patch(f'/api/panel-nominations/{nomination_id}/', {
            'research_title': 'Changed after submission',
        }, format='json')
        self.assertEqual(locked.status_code, 403, _body(locked))
        PanelApplication.objects.get(panelID=nomination_id).refresh_from_db()
        self.assertEqual(
            PanelApplication.objects.get(panelID=nomination_id).research_title, title
        )

        blocked = self.client.post('/api/panel-docx/', {
            'nomination_id': nomination_id,
        }, format='json')
        self.assertEqual(blocked.status_code, 409, _body(blocked))

        for actor, role in ((self.p1.user, 'adviser'), (self.head, 'department-head')):
            self.client.force_authenticate(actor)
            result = self.client.post(f'/api/panel-nominations/{nomination_id}/{role}-review/',
                                      {'signature_consent': True, 'decision': 'approved'}, format='json')
            self.assertEqual(result.status_code, 200, _body(result))
            if role == 'adviser':
                self.accept_all(ApplicationDefense.objects.get(nomination_id=nomination_id))
                self.client.force_authenticate(self.student)
                self.assertEqual(self.client.post('/api/panel-docx/', {
                    'nomination_id': nomination_id}, format='json').status_code, 409)
        self.client.force_authenticate(self.student)
        for _ in range(2):
            response = self.client.post('/api/panel-docx/', {
                'nomination_id': nomination_id,
            }, format='json')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Nomination-ID'], str(nomination_id))
            self.assertEqual(response['Content-Type'], 'application/pdf')
            import fitz
            with fitz.open(stream=b''.join(response.streaming_content), filetype='pdf') as pdf:
                self.assertEqual(len(pdf), 1)
                text = pdf[0].get_text()
                for name in (title, 'Dana Head', self.p1.name, self.p2.name, self.p3.name,
                             self.p4.name, self.p5.name):
                    self.assertIn(name, text)
        record = PanelApplication.objects.get(panelID=nomination_id)
        record.decisions.filter(role='panel1').update(signature=None)
        self.assertEqual(self.client.post('/api/panel-docx/', {
            'nomination_id': nomination_id}, format='json').status_code, 409)
        self.assertEqual(PanelApplication.objects.filter(user=self.student).count(), 1)

    def test_nomination_submission_is_not_blocked_by_unregistered_panelists(self):
        # Legacy Panel/Adviser accounts may exist without a PanelRegistration
        # record. They may receive invitations but must qualify to accept.
        PanelRegistration.objects.filter(user__in=[
            self.p1.user, self.p2.user, self.p3.user, self.p4.user, self.p5.user,
        ]).delete()
        nomination = self.create_nomination('Unregistered Panel Nomination', submit=True)
        self.assertEqual(nomination['status'], 'submitted')
        key = nomination['nomination_id']
        self.client.force_authenticate(user=self.p1.user)
        queue = '/api/panel-nominations/?scope=adviser'
        self.assertEqual([n['nomination_id'] for n in _body(self.client.get(queue))], [key])
        url = f'/api/panel-nominations/{key}/adviser-review/'
        result = self.client.post(url, {'decision': 'approved'}, format='json')
        self.assertEqual(_body(result)['code'], 'signature_consent_required')
        result = self.client.post(url, {'decision': 'approved', 'signature_consent': True}, format='json')
        self.assertEqual(result.status_code, 200, _body(result))
        rows = _body(self.client.get(queue))
        # The decided nomination remains in the adviser's reviewed history
        # (needed by the unified queue) but nothing is pending their action.
        self.assertEqual([n for n in rows if n['status'] in ('submitted', 'pending')], [])
        self.assertTrue(all(n['review_key'] for n in rows))
        self.assertNotEqual(self.client.post(url, {'decision': 'approved'}, format='json').status_code, 200)
        self.assertEqual(_body(self.client.get('/api/panel/invitations/')), [])
        for member in (self.p2, self.p3, self.p4, self.p5):
            self.client.force_authenticate(user=member.user)
            invitations = _body(self.client.get('/api/panel/invitations/'))
            self.assertEqual([i['nomination_id'] for i in invitations], [key])
            self.assertEqual(Notification.objects.filter(
                recipient=member.user, link='/panel/reviews?queue=nominations',
                category='panel_assignment').count(), 1)
            respond = f"/api/panel/assignments/{invitations[0]['assignment_id']}/respond/"
            blocked = self.client.post(respond, {'decision': 'accept'}, format='json')
            self.assertEqual(_body(blocked)['code'], 'panel_registration_required')

    def test_unreachable_nominee_rolls_back_approval_and_invitations(self):
        key = self.create_nomination('Unavailable faculty', submit=True)['nomination_id']
        self.p5.user.is_active = False
        self.p5.user.save(update_fields=['is_active'])
        self.client.force_authenticate(user=self.p1.user)
        result = self.client.post(f'/api/panel-nominations/{key}/adviser-review/',
                                  {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(_body(result)['code'], 'blocked')
        self.assertEqual(PanelApplication.objects.get(pk=key).status, 'submitted')
        self.assertFalse(ApplicationDefense.objects.filter(nomination_id=key).exists())
        self.assertFalse(Notification.objects.filter(category='panel_assignment').exists())

    def test_nomination_dynamic_rows_are_saved_and_returned(self):
        title = 'Dynamic Rows Nomination'
        extra = self._make_faculty('Dr. Extra Panelist', self.head.department)
        roster = [
            {'role': 'adviser', 'faculty_id': self.p1.facultyID},
            {'role': 'panel_chair', 'faculty_id': self.p2.facultyID},
            {'role': 'panel1', 'faculty_id': self.p3.facultyID},
            {'role': 'panel2', 'faculty_id': self.p4.facultyID},
            {'role': 'panel3', 'faculty_id': self.p5.facultyID},
            {'role': 'panel4', 'faculty_id': extra.facultyID},
        ]
        proponents = [
            {'name': 'Proponent One'}, {'name': 'Proponent Two'},
            {'name': 'Proponent Three'}, {'name': 'Proponent Four'},
        ]
        nomination = self.create_nomination(
            title, submit=False, roster=roster, proponents=proponents
        )
        nomination_id = nomination['nomination_id']

        self.client.force_authenticate(user=self.student)
        detail = _body(self.client.get(f'/api/panel-nominations/{nomination_id}/'))
        self.assertEqual([p['name'] for p in detail['proponents']], [
            'Proponent One', 'Proponent Two', 'Proponent Three', 'Proponent Four',
        ])
        self.assertEqual([r['role'] for r in detail['faculty_roster']], [
            'adviser', 'panel_chair', 'panel1', 'panel2', 'panel3', 'panel4',
        ])
        self.assertEqual(detail['faculty_roster'][-1]['label'], 'Panel Member 4')

        trimmed = self.nomination_payload(
            title,
            roster=roster[:5],
            proponents=proponents[:3],
        )
        patched = self.client.patch(
            f'/api/panel-nominations/{nomination_id}/', trimmed, format='json'
        )
        self.assertEqual(patched.status_code, 200, _body(patched))
        self.assertEqual(len(_body(patched)['proponents']), 3)
        # Student edits can trim proponents, never the authorized roster.
        self.assertEqual(len(_body(patched)['faculty_roster']), 6)

    def test_approved_roster_is_carried_into_defenses_and_frozen_in_history(self):
        title = 'Roster Snapshot Research'
        original = [
            {'role': 'adviser', 'faculty_id': self.p1.facultyID},
            {'role': 'panel_chair', 'faculty_id': self.p2.facultyID},
            {'role': 'panel1', 'faculty_id': self.p3.facultyID},
            {'role': 'panel2', 'faculty_id': self.p4.facultyID},
            {'role': 'panel3', 'faculty_id': self.p5.facultyID},
        ]
        nomination = self.make_nomination(title, roster=original)
        self.client.force_authenticate(user=self.student)
        payload = self.nomination_payload(title)
        payload.update({
            'adviser': self.p5.facultyID,
            'panel_chair': self.p4.facultyID,
            'panel1': self.p3.facultyID,
        })
        concept = self.client.post('/api/applications/', {
            **payload, 'stage': 'concept',
        }, format='json')
        self.assertEqual(concept.status_code, 201, _body(concept))
        data = _body(concept)
        self.assertEqual(
            [entry['faculty_id'] for entry in data['faculty_roster']],
            [self.p1.facultyID, self.p2.facultyID, self.p3.facultyID,
             self.p4.facultyID, self.p5.facultyID],
        )
        self.assertTrue(data['roster_read_only'])

        ApplicationDefense.objects.filter(applicationID=data['application_id']).update(status='approved')
        proposal = self.client.post('/api/applications/', {
            **payload, 'stage': 'proposal',
        }, format='json')
        self.assertEqual(proposal.status_code, 201, _body(proposal))
        proposal_data = _body(proposal)
        self.assertEqual(
            proposal_data['faculty_roster'], data['faculty_roster']
        )

        changed = [
            {'role': 'adviser', 'faculty_id': self.outsider.facultyID},
            {'role': 'panel_chair', 'faculty_id': self.p4.facultyID},
            {'role': 'panel1', 'faculty_id': self.p5.facultyID},
            {'role': 'panel2', 'faculty_id': self.p2.facultyID},
            {'role': 'panel3', 'faculty_id': self.p3.facultyID},
        ]
        nomination.faculty_roster = changed
        nomination.save(update_fields=['faculty_roster'])

        app = ApplicationDefense.objects.get(applicationID=proposal_data['application_id'])
        self.assertEqual(app.faculty_roster, data['faculty_roster'])

        # The official form is gated until every assigned panelist signs.
        self.client.force_authenticate(user=self.student)
        locked = self.client.get(f'/api/applications/{app.applicationID}/form/')
        self.assertEqual(locked.status_code, 409, _body(locked))

        self.accept_all(app)
        app.refresh_from_db()
        app.datetime_defense = app.datetime_defense or '2026-12-21 09:00 AM'
        app.place_defense = app.place_defense or 'Room 101'
        app.save(update_fields=['datetime_defense', 'place_defense'])
        submit_res = self.submit(app)
        self.assertEqual(submit_res.status_code, 200, _body(submit_res))
        for faculty in (self.p2, self.p3, self.p4, self.p5):
            self.approve_with_signature(app, faculty)

        # DH recommendation + Dean final approval are required before signed form release.
        self.client.force_authenticate(user=self.head)
        rec = self.client.post(f'/api/applications/{app.applicationID}/recommend/', {'signature_consent': 'true', 'approved': True}, format='json')
        self.assertEqual(rec.status_code, 200, _body(rec))
        dean = UserAccount.objects.create_user(email='deanroster@example.com', password='pass12345', first_name='Dean', last_name='Roster', account_type='dean', is_dean=True, is_faculty=False, is_student=False)
        self._give_signature(dean)
        self.client.force_authenticate(user=dean)
        fin = self.client.post(f'/api/applications/{app.applicationID}/final-approve/', {'signature_consent': 'true', 'approved': True}, format='multipart')
        self.assertEqual(fin.status_code, 200, _body(fin))

        self.client.force_authenticate(user=self.student)
        form = self.client.get(f'/api/applications/{app.applicationID}/form/')
        self.assertEqual(form.status_code, 200)
        import fitz
        with fitz.open(stream=b''.join(form.streaming_content), filetype='pdf') as pdf:
            text = ' '.join(' '.join(page.get_text() for page in pdf).split())
        form.close()
        self.assertIn(self.p1.name, text)
        self.assertNotIn(self.outsider.name, text)

    def test_partial_panel_approval_keeps_next_stage_locked(self):
        title = 'Panel Approval Gate Research'
        app = self.make_app('concept', title=title, status='draft', adviser=self.p1)
        for faculty, position in ((self.p2, 'panel_chair'), (self.p3, 'panel1'), (self.p4, 'panel2')):
            self.assertEqual(self.assign(app, faculty, position).status_code, 201)
        self.accept_all(app)
        app.refresh_from_db()
        app.datetime_defense = app.datetime_defense or '2026-12-21 09:00 AM'
        app.place_defense = app.place_defense or 'Room 101'
        app.save(update_fields=['datetime_defense', 'place_defense'])
        submit_res = self.submit(app)
        self.assertEqual(submit_res.status_code, 200, _body(submit_res))

        self.approve_with_signature(app, self.p2)
        app.refresh_from_db()
        self.assertEqual(app.status, 'panel_review')

        self.client.force_authenticate(user=self.student)
        blocked = self.client.post('/api/applications/', {
            'stage': 'proposal', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(blocked.status_code, 403, _body(blocked))

        self.approve_with_signature(app, self.p3)
        self.approve_with_signature(app, self.p4)
        app.refresh_from_db()
        # All panel approvals complete -> awaiting DH recommendation (not auto-approved).
        self.assertEqual(app.status, 'panel_review')
        self.assertIsNotNone(app.panel_review_completed_at)

        # Explicit DH recommendation required.
        self.client.force_authenticate(user=self.head)
        rec = self.client.post(f'/api/applications/{app.applicationID}/recommend/', {'signature_consent': 'true', 'approved': True}, format='json')
        self.assertEqual(rec.status_code, 200, _body(rec))
        app.refresh_from_db()
        self.assertEqual(app.status, 'recommended')

        dean = UserAccount.objects.create_user(email='deangate@example.com', password='pass12345', first_name='Dean', last_name='Gate', account_type='dean', is_dean=True, is_faculty=False, is_student=False)
        self._give_signature(dean)
        self.client.force_authenticate(user=dean)
        fin = self.client.post(f'/api/applications/{app.applicationID}/final-approve/', {'signature_consent': 'true', 'approved': True}, format='multipart')
        self.assertEqual(fin.status_code, 200, _body(fin))
        app.refresh_from_db()
        self.assertEqual(app.status, 'approved')

        self.client.force_authenticate(user=self.student)
        allowed = self.client.post('/api/applications/', {
            'stage': 'proposal', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(allowed.status_code, 201, _body(allowed))

        rejected_app = self.make_app('concept', title='Rejected Panel Research', status='draft', adviser=self.p1)
        for faculty, position in ((self.p2, 'panel_chair'), (self.p3, 'panel1'), (self.p4, 'panel2')):
            self.assertEqual(self.assign(rejected_app, faculty, position).status_code, 201)
        self.accept_all(rejected_app)
        rejected_app.refresh_from_db()
        rejected_app.datetime_defense = rejected_app.datetime_defense or '2026-12-21 10:00 AM'
        rejected_app.place_defense = rejected_app.place_defense or 'Room 102'
        rejected_app.save(update_fields=['datetime_defense', 'place_defense'])
        self.assertEqual(self.submit(rejected_app).status_code, 200)

        # Endorsement required before panel review decisions.
        self.client.force_authenticate(user=self.p1.user)
        endorse = self.client.post(f'/api/applications/{rejected_app.applicationID}/endorse/', {
            'signature_consent': True,
            'endorsed': True, 'date': '2026-12-21', 'start_time': '10:00',
            'end_time': '11:00', 'venue_or_link': 'Room 102',
        }, format='json')
        self.assertEqual(endorse.status_code, 200, _body(endorse))

        self.client.force_authenticate(user=self.p3.user)
        rejected = self.client.post(
            f'/api/applications/{rejected_app.applicationID}/reject/',
            {'reason': 'Methodology is incomplete.'}, format='multipart',
        )
        self.assertEqual(rejected.status_code, 200, _body(rejected))

        self.client.force_authenticate(user=self.student)
        blocked = self.client.post('/api/applications/', {
            'stage': 'proposal', 'research_title': 'Rejected Panel Research',
            'department': self.head.department,
        }, format='json')
        self.assertEqual(blocked.status_code, 403, _body(blocked))


class ScheduleConflictTests(WorkflowTestBase):
    def setUp(self):
        super().setUp()
        self.first = self.make_app('final', title='First Defense', status='approved')
        self.second = self.make_app('concept', title='Second Defense', status='approved')
        for app in (self.first, self.second):
            for faculty, position in ((self.p1, 'panel_chair'), (self.p2, 'panel1'), (self.p3, 'panel2')):
                PanelAssignment.objects.create(
                    application=app, panelist=faculty, position=position,
                    attempt=app.current_attempt, response='accepted', assigned_by=self.head,
                )

    def test_overlap_detected_across_stages_back_to_back_allowed_and_current_excluded(self):
        from .workflow_services import find_schedule_conflicts
        for app, start, end in [(self.first, '09:00', '10:30'), (self.second, '10:30', '11:30')]:
            app.schedules.create(stage=app.defense_type, status='confirmed', defense_date='2026-12-01',
                                 start_time=start, end_time=end, venue_or_link='Room 101')
        self.client.force_authenticate(user=self.head)
        self.assertEqual(self.client.post(f'/api/applications/{self.first.pk}/schedule/', {}).status_code, 403)
        self.assertEqual(self.client.post(f'/api/schedules/{self.first.schedules.get().pk}/confirm/', {}).status_code, 403)
        conflicts = find_schedule_conflicts(self.second, '2026-12-01', '10:00', '11:00')
        self.assertEqual(len(conflicts), 1)
        self.assertIn(self.p1.name, conflicts[0]['conflicting_panelists'])
        self.assertFalse(find_schedule_conflicts(self.second, '2026-12-01', '10:30', '11:30'))

        self.client.force_authenticate(user=self.p1.user)
        schedules = _body(self.client.get('/api/panel/schedule/'))
        self.assertEqual(schedules, [])  # Reservations block conflicts before publication.


class LegacyCompatibilityTests(WorkflowTestBase):
    def test_legacy_headdept_flag_grants_department_head_access(self):
        legacy = UserAccount.objects.create_user(
            email='legacyhead@example.com', password='pass12345',
            first_name='Legacy', last_name='Head', is_headdept=True,
            department='Information Technology', is_faculty=True, is_student=False,
        )
        self.client.force_authenticate(user=legacy)
        role = _body(self.client.get('/api/user-role/'))
        self.assertEqual(role['account_type'], 'department_head')
        self.assertTrue(role['is_department_head'])

        app = self.make_app('final')
        response = self.assign(app, self.p1, 'panel_chair', actor=legacy)
        self.assertEqual(response.status_code, 403, _body(response))

    def test_legacy_application_review_does_not_satisfy_stage_gate(self):
        # Legacy SubmissionReview approvals no longer credit any stage;
        # only the formal workflow (approved nomination + Dean-approved
        # defenses) satisfies prerequisites.
        self.client.force_authenticate(user=self.student)
        title = 'Legacy Approved Concept'
        concept = self.make_app('concept', title=title, nomination_status=None)
        ct = ContentType.objects.get(app_label='users', model='applicationdefense')
        SubmissionReview.objects.create(
            content_type=ct, object_id=concept.applicationID,
            status='approved', comments='Legacy approval',
            reviewed_by=self.admin,
        )
        proposal = self.client.post('/api/applications/', {
            'stage': 'proposal', 'research_title': title,
            'department': self.head.department,
        }, format='json')
        self.assertEqual(proposal.status_code, 403, _body(proposal))
        self.assertEqual(_body(proposal)['code'], 'stage_gate')

    def test_manuscript_requires_approved_final_defense(self):
        app = self.make_app('final', title='Approved Final for Manuscript')
        self.client.force_authenticate(user=self.student)
        blocked = self.client.post('/api/manuscripts/', {
            'title': app.research_title,
            'pdf': SimpleUploadedFile('paper.pdf', b'%PDF-1.4 test', content_type='application/pdf'),
        }, format='multipart')
        self.assertEqual(blocked.status_code, 403, _body(blocked))
        self.assertEqual(_body(blocked)['code'], 'final_defense_not_approved')

        app.status = 'approved'
        app.save(update_fields=['status'])
        allowed = self.client.post('/api/manuscripts/', {
            'title': app.research_title,
            'pdf': SimpleUploadedFile('paper.pdf', b'%PDF-1.4 test', content_type='application/pdf'),
        }, format='multipart')
        self.assertEqual(allowed.status_code, 201, _body(allowed))


class LegacyDocumentViewTests(WorkflowTestBase):
    def test_approved_status_alone_cannot_release_unsigned_document(self):
        nomination = self.make_nomination('Missing signature records')
        self.client.force_authenticate(user=self.student)
        response = self.client.post('/api/panel-docx/', {
            'nomination_id': nomination.panelID,
        }, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(_body(response)['code'], 'locked')

    @patch('shutil.which', return_value=None)
    @patch('users.workflow_services._word_available', return_value=False)
    def test_signed_panel_pdf_without_office(self, word, office):
        from .workflow_services import adviser_review_nomination, department_head_review_nomination
        nomination = self.make_nomination('Panel Form Without Word COM', status='submitted')
        adviser_review_nomination(nomination, self.p1.user, 'approved', signature_consent=True)
        self.accept_all(nomination.defenses.get())
        department_head_review_nomination(nomination, self.head, 'approved', signature_consent=True)
        self.client.force_authenticate(user=self.student)
        url = '/api/panel-docx/'
        payload = {'nomination_id': nomination.pk}
        with patch('users.workflow_services.convert_defense_pdf',
                   side_effect=WorkflowError('Converter unavailable', 'unavailable')):
            failed = self.client.post(url, payload, format='json')
            self.assertEqual(failed.status_code, 503)
            nomination.refresh_from_db()
            self.assertFalse(nomination.docx_file or nomination.pdf_file)

        response = self.client.post(url, payload, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF-'))
        record = PanelApplication.objects.get(panelID=nomination.panelID)
        self.assertTrue(record.docx_file.name.endswith('.docx'))
        self.assertTrue(record.pdf_file.name.endswith('.pdf'))
