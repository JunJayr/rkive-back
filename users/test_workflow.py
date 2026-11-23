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
from rest_framework.test import APITestCase

from .models import (
    ApplicationDefense, DefenseSchedule, Faculty, Notification, PanelApplication,
    PanelApproval, PanelAssignment, SubmissionReview, UserAccount,
)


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


class WorkflowTestBase(APITestCase):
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
        return Faculty.objects.create(name=name, department=department, user=account)

    def setUp(self):
        self._media_root = tempfile.mkdtemp()
        self._media_override = override_settings(MEDIA_ROOT=self._media_root)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)
        self.addCleanup(shutil.rmtree, self._media_root, True)

    def make_app(self, stage='concept', title=None, status='draft', department=None, **extra):
        title = title or f'Research {stage} {ApplicationDefense.objects.count() + 1}'
        department = department or self.head.department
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
            status=status,
        )
        defaults.update(extra)
        return ApplicationDefense.objects.create(**defaults)

    def assign(self, app, faculty, position='extra', actor=None):
        self.client.force_authenticate(user=actor or self.head)
        return self.client.post(
            f'/api/applications/{app.applicationID}/panel/',
            {'faculty_id': faculty.facultyID, 'position': position},
            format='json',
        )

    def respond(self, assignment, accept=True, reason=''):
        self.client.force_authenticate(user=assignment.panelist.user)
        return self.client.post(
            f'/api/panel/assignments/{assignment.assignmentID}/respond/',
            {'decision': 'accept' if accept else 'decline', 'reason': reason},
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
        self.assertTrue(data['can_assign_panels'])
        self.assertFalse(data['can_manage_settings'])

        self.client.force_authenticate(user=self.admin)
        data = _body(self.client.get('/api/user-role/'))
        self.assertEqual(data['account_type'], 'admin')
        self.assertFalse(data['can_create_accounts'])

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

    def test_admin_cannot_create_but_can_make_basic_edits(self):
        self.client.force_authenticate(user=self.admin)
        created = self.client.post('/api/list-users/', {
            'email': 'adminmade@example.com', 'password': 'pass12345',
            'repassword': 'pass12345', 'account_type': 'student',
        }, format='json')
        self.assertEqual(created.status_code, 403)

        target = UserAccount.objects.create_user(
            email='editable@example.com', password='pass12345', first_name='Old',
        )
        patched = self.client.put(
            f'/api/list-users/{target.userID}/', {'first_name': 'Updated'}, format='json'
        )
        self.assertEqual(patched.status_code, 200, _body(patched))
        target.refresh_from_db()
        self.assertEqual(target.first_name, 'Updated')

        blocked = self.client.put(
            f'/api/list-users/{target.userID}/', {'account_type': 'admin'}, format='json'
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
        for account_type in ('admin', 'department_head', 'superadmin'):
            response = self.client.post('/api/list-users/', {
                'email': f'new-{account_type}@example.com', 'password': 'pass12345',
                'repassword': 'pass12345', 'account_type': account_type,
                'department': 'Information Technology',
            }, format='json')
            self.assertEqual(response.status_code, 201, _body(response))
            self.assertEqual(_body(response)['account_type'], account_type)


class StageAndPanelWorkflowTests(WorkflowTestBase):
    def test_stage_gate_blocks_proposal_and_final_until_prior_stage_approved(self):
        self.client.force_authenticate(user=self.student)
        title = 'Sequential Defense Research'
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
        app = self.make_app('final', status='draft')
        self.client.force_authenticate(user=self.student)
        detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertEqual(detail['panel'], [])
        self.assertTrue(any('At least three distinct panelists' in reason for reason in detail['submit_blockers']))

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
        self.assertTrue(any('Pending acceptance' in reason for reason in detail['submit_blockers']))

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
        app = self.make_app('final')
        for faculty, position in ((self.p1, 'panel_chair'), (self.p2, 'panel1'), (self.p3, 'panel2')):
            self.assertEqual(self.assign(app, faculty, position).status_code, 201)

        declined_assignment = app.panel_assignments.filter(panelist=self.p2).first()
        response = self.respond(declined_assignment, accept=False, reason='Schedule conflict')
        self.assertEqual(response.status_code, 200, _body(response))

        self.client.force_authenticate(user=self.student)
        detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertTrue(any('Declined' in reason for reason in detail['submit_blockers']))

        self.client.force_authenticate(user=self.head)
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

    def test_panel_lock_requires_explicit_department_head_correction(self):
        app = self.make_app('final')
        for faculty, position in ((self.p1, 'panel_chair'), (self.p2, 'panel1'), (self.p3, 'panel2')):
            self.assertEqual(self.assign(app, faculty, position).status_code, 201)
        self.accept_all(app)

        app.refresh_from_db()
        self.assertTrue(app.panel_locked)
        assignment = app.panel_assignments.filter(panelist=self.p3).first()

        self.client.force_authenticate(user=self.head)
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
        self.app = self.make_app('final')
        for faculty, position in ((self.p1, 'panel_chair'), (self.p2, 'panel1'), (self.p3, 'panel2')):
            self.assertEqual(self.assign(self.app, faculty, position).status_code, 201)
        self.accept_all(self.app)
        self.assertEqual(self.submit(self.app).status_code, 200)

    def test_approval_requires_own_accepted_assignment_and_signature(self):
        approval = self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {}, format='multipart'
        )
        self.assertEqual(approval.status_code, 403, _body(approval))

        self.client.force_authenticate(user=self.p1.user)
        no_signature = self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {}, format='multipart'
        )
        self.assertEqual(no_signature.status_code, 400, _body(no_signature))
        self.assertEqual(_body(no_signature)['code'], 'signature_required')

        attached = self.client.post(
            f'/api/applications/{self.app.applicationID}/signature/',
            {'signature': self.signature((0, 0, 255), 'alice.png')}, format='multipart',
        )
        self.assertEqual(attached.status_code, 201, _body(attached))
        approved = self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {}, format='multipart'
        )
        self.assertEqual(approved.status_code, 200, _body(approved))
        record = PanelApproval.objects.get(
            application=self.app, panelist=self.p1, attempt=self.app.current_attempt,
        )
        self.assertEqual(record.status, 'approved')
        self.assertTrue(record.signature)
        self.assertEqual(record.attempt, self.app.current_attempt)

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
        self.assertEqual(self.app.status, 'rejected')
        self.assertIn('Methodology needs clarification.', self.app.decision_reason)
        detail = _body(self.client.get(f'/api/applications/{self.app.applicationID}/'))
        self.assertTrue(any(
            a['reason'] == 'Methodology needs clarification.' for a in detail['approvals']
        ))

    def test_revision_preserves_prior_decisions_and_signatures(self):
        self.client.force_authenticate(user=self.p1.user)
        self.client.post(
            f'/api/applications/{self.app.applicationID}/signature/',
            {'signature': self.signature((0, 0, 255), 'alice.png')}, format='multipart',
        )
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {}, format='multipart'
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
        blue = self.signature((0, 0, 255), 'alice.png').read()
        self.client.force_authenticate(user=self.p1.user)
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/signature/',
            {'signature': self.signature((0, 0, 255), 'alice.png')}, format='multipart',
        ).status_code, 201)
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/', {}, format='multipart'
        ).status_code, 200)

        self.client.force_authenticate(user=self.p2.user)
        self.assertEqual(self.client.post(
            f'/api/applications/{self.app.applicationID}/approve/',
            {'signature': self.signature((255, 0, 0), 'ben.png')}, format='multipart',
        ).status_code, 200)

        self.client.force_authenticate(user=self.student)
        response = self.client.get(f'/api/applications/{self.app.applicationID}/form/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['X-Signature-Count'], '2')
        media = self.docx_media(b''.join(response.streaming_content))
        self.assertIn(blue, media)
        self.assertIn(_signature_bytes((255, 0, 0)), media)

        approval = PanelApproval.objects.get(application=self.app, panelist=self.p1, attempt=1)
        self.assertTrue(approval.signature.name.startswith(f'signatures/{self.app.applicationID}_{self.p1.facultyID}_'))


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

    def propose(self, app, start, end, schedule_id=None):
        self.client.force_authenticate(user=self.head)
        payload = {
            'date': '2026-12-01', 'start_time': start, 'end_time': end,
            'venue_or_link': 'Room 101',
        }
        if schedule_id:
            payload['schedule_id'] = schedule_id
        return self.client.post(
            f'/api/applications/{app.applicationID}/schedule/', payload, format='json'
        )

    def confirm(self, schedule_id):
        self.client.force_authenticate(user=self.head)
        return self.client.post(f'/api/schedules/{schedule_id}/confirm/', {}, format='json')

    def test_overlap_detected_across_stages_back_to_back_allowed_and_current_excluded(self):
        first = self.propose(self.first, '09:00', '10:30')
        self.assertEqual(first.status_code, 201, _body(first))
        first_id = _body(first)['schedule_id']
        self.assertEqual(self.confirm(first_id).status_code, 200)

        overlapping = self.propose(self.second, '10:00', '11:00')
        self.assertEqual(overlapping.status_code, 201, _body(overlapping))
        conflicts = _body(overlapping)['conflicts']
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]['stage'], 'final')
        self.assertIn(self.p1.name, conflicts[0]['conflicting_panelists'])
        self.assertTrue(Notification.objects.filter(
            category='schedule_conflict', recipient=self.p1.user
        ).exists())
        self.assertTrue(Notification.objects.filter(
            category='schedule_conflict', recipient=self.head
        ).exists())

        blocked = self.confirm(_body(overlapping)['schedule_id'])
        self.assertEqual(blocked.status_code, 409, _body(blocked))
        self.assertEqual(_body(blocked)['code'], 'conflict')

        back_to_back = self.propose(
            self.second, '10:30', '11:30', schedule_id=_body(overlapping)['schedule_id']
        )
        self.assertEqual(back_to_back.status_code, 201, _body(back_to_back))
        self.assertEqual(_body(back_to_back)['conflicts'], [])
        self.assertEqual(self.confirm(_body(back_to_back)['schedule_id']).status_code, 200)

        edited = self.propose(self.first, '09:00', '10:30', schedule_id=first_id)
        self.assertEqual(edited.status_code, 201, _body(edited))
        self.assertEqual(_body(edited)['conflicts'], [])
        self.assertEqual(self.confirm(first_id).status_code, 200)

        self.client.force_authenticate(user=self.p1.user)
        schedules = _body(self.client.get('/api/panel/schedule/'))
        confirmed = [s for s in schedules if s['status'] == 'confirmed']
        self.assertEqual({s['stage'] for s in confirmed}, {'concept', 'final'})
        self.assertEqual(len(confirmed), 2)
        self.assertTrue(all(s['venue_or_link'] == 'Room 101' for s in confirmed))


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
        self.assertEqual(response.status_code, 201, _body(response))

    def test_legacy_application_review_still_satisfies_stage_gate(self):
        self.client.force_authenticate(user=self.student)
        title = 'Legacy Approved Concept'
        concept = self.make_app('concept', title=title)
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
        self.assertEqual(proposal.status_code, 201, _body(proposal))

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
    @patch('users.views.pythoncom', None)
    @patch('users.views.Dispatch', None)
    def test_panel_docx_serves_docx_when_word_automation_is_unavailable(self):
        self.client.force_authenticate(user=self.student)
        response = self.client.post('/api/panel-docx/', {
            'research_title': 'Panel Form Without Word COM',
            'lead_researcher': 'Juan Dela Cruz',
            'adviser': self.p1.facultyID,
            'panel_chair': self.p2.facultyID,
            'panel1': self.p3.facultyID,
            'panel2': self.p4.facultyID,
            'panel3': self.p5.facultyID,
        }, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response['Content-Type'].startswith(
                'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
            )
        )
        record = PanelApplication.objects.filter(user=self.student).latest('created_at')
        self.assertTrue(record.docx_file.name.endswith('.docx'))
        self.assertEqual(record.pdf_file.name, '')
