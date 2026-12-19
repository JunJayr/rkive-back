"""Phase 6 integration tests.

The main workflow test drives the exact HTTP endpoints and payload shapes
the rkive_front client sends (registration, nomination review endpoints,
panel respond, application submit/endorse/approve/recommend/final-approve,
signed-form and signature downloads), for every role transition. Additional
tests cover Dean account provisioning via account administration, signature
endpoint authorization, panel-change invalidation, and schedule conflicts.
"""
import json
import shutil
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from .models import (
    ApplicationDefense, DefenseApprovalRecord, Faculty, PanelApproval,
    UserAccount,
)
from .services import ensure_faculty_profile
from .workflow_services import (
    adviser_endorse_application, adviser_review_nomination,
    dean_final_approve_application, department_head_recommend_application,
    department_head_review_nomination, record_panel_decision,
    respond_to_assignment, review_panel_registration,
    review_student_registration, save_nomination, seed_assignments_from_roster,
    submit_panel_registration, submit_student_registration,
)

import base64

# Valid 1x1 transparent PNG (must be parseable by python-docx when the
# signed form embeds panelist signatures).
PNG_BYTES = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII='
)


def sig(name='sig.png'):
    return SimpleUploadedFile(name, PNG_BYTES, content_type='image/png')


def body(response):
    return response.data if hasattr(response, 'data') else json.loads(response.content)


class MediaIsolatedTestCase:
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


class Phase6IntegrationTests(MediaIsolatedTestCase, APITestCase):
    def setUp(self):
        self.dept = 'Information Technology'
        self.client = APIClient()
        self.root = UserAccount.objects.create_superuser(
            email='root@example.com', password='pass12345',
            first_name='Root', last_name='Admin',
        )
        self.admin = UserAccount.objects.create_user(
            email='admin@example.com', password='pass12345',
            first_name='Ann', last_name='Admin', account_type='admin',
            is_staff=True, is_student=False, department=self.dept, is_active=True,
        )
        self.dh = UserAccount.objects.create_user(
            email='dh@example.com', password='pass12345',
            first_name='Dept', last_name='Head', account_type='department_head',
            is_department_head=True, is_headdept=True,
            department=self.dept, is_active=True,
        )
        self.dean = UserAccount.objects.create_user(
            email='dean@example.com', password='pass12345',
            first_name='Dean', last_name='User', account_type='dean',
            is_dean=True, department=self.dept, is_active=True,
        )

        def panel_user(email, first, last):
            user = UserAccount.objects.create_user(
                email=email, password='pass12345', first_name=first,
                last_name=last, account_type='panel', is_faculty=True,
                is_student=False, department=self.dept, is_active=True,
            )
            faculty = ensure_faculty_profile(user)
            # Department-Head-approved panel registration (approved participation).
            reg = submit_panel_registration(
                user,
                {'full_name': f'{first} {last}', 'email': email, 'department': self.dept},
                sig(f'{email}.png'),
            )
            review_panel_registration(reg, self.dh, 'approved')
            return user, faculty

        self.adviser_user, self.adviser = panel_user('adv@example.com', 'Ad', 'Viser')
        self.chair_user, self.chair = panel_user('chair@example.com', 'Ch', 'Air')
        self.p1_user, self.p1 = panel_user('p1@example.com', 'P1', 'One')
        self.p2_user, self.p2 = panel_user('p2@example.com', 'P2', 'Two')
        self.p3_user, self.p3 = panel_user('p3@example.com', 'P3', 'Three')
        # Approvals snapshot the signer's profile signature.
        from django.core.files.base import ContentFile as _ContentFile
        for approver in (self.dh, self.dean, self.adviser_user, self.chair_user, self.p1_user, self.p2_user, self.p3_user):
            approver.signature.save(
                f'user_{approver.userID}_fixture.png', _ContentFile(PNG_BYTES), save=True,
            )
        self.other_adviser_user, self.other_adviser = panel_user('other-adv@example.com', 'Other', 'Adviser')
        self.outsider = UserAccount.objects.create_user(
            email='outsider@example.com', password='pass12345',
            first_name='Out', last_name='Sider', department=self.dept, is_active=True,
        )

    # -- helpers ------------------------------------------------------------
    def auth(self, user):
        self.client.force_authenticate(user=user)

    def make_student(self, email='student@example.com'):
        return UserAccount.objects.create_user(
            email=email, password='pass12345', first_name='Stu', last_name='Dent',
            department=self.dept, is_active=True,
        )

    def approve_student_registration_service(self, student):
        submit_student_registration(student, {
            'department': self.dept, 'adviser_id': self.adviser.facultyID,
            'proponents': [{'name': 'Stu Dent'}, {'name': 'A'}, {'name': 'B'}],
        })
        review_student_registration(student, self.adviser_user, 'approved')
        student.refresh_from_db()

    def nomination_roster(self):
        return [
            {'role': 'adviser', 'faculty_id': self.adviser.facultyID},
            {'role': 'panel_chair', 'faculty_id': self.chair.facultyID},
            {'role': 'panel1', 'faculty_id': self.p1.facultyID},
            {'role': 'panel2', 'faculty_id': self.p2.facultyID},
            {'role': 'panel3', 'faculty_id': self.p3.facultyID},
        ]

    def make_approved_application_service(self, student, title, stage='concept'):
        """Drive one application to Dean approval through the services."""
        from .panel_rosters import update_roster
        draft, _ = save_nomination(student, {'research_title': title})
        update_roster(self.adviser_user, {'student_id': student.pk, 'nomination_id': draft.pk,
                                          'faculty_roster': self.nomination_roster()})
        nom, _ = save_nomination(student, {
            'department': self.dept, 'research_title': title,
            'lead_researcher': 'Stu Dent', 'lead_contactno': '0917',
            'proponents': [{'name': 'Stu Dent'}, {'name': 'A'}, {'name': 'B'}],
            'faculty_roster': self.nomination_roster(),
        }, submit=True)
        adviser_review_nomination(nom, self.adviser_user, 'approved', signature_consent=True)
        app = ApplicationDefense.objects.get(nomination=nom)
        for assignment in app.panel_assignments.filter(is_active=True, source='nomination'):
            respond_to_assignment(assignment, assignment.panelist.user, True, signature_consent=True)
        department_head_review_nomination(nom, self.dh, 'approved', signature_consent=True)
        if stage != 'concept':
            app = ApplicationDefense.objects.create(
                user=student, nomination=nom, defense_type=stage, status='draft',
                department=self.dept, research_title=title,
                lead_researcher='Stu Dent', lead_contactno='0917',
                datetime_defense='2026-12-20T09:00', place_defense='Room 101',
                documenter='Doc', proponents=nom.proponents,
                adviser=self.adviser,
                faculty_roster=nom.faculty_roster,
            )
            seed_assignments_from_roster(app, nom.faculty_roster, self.dh)
            self.assertFalse(app.panel_assignments.filter(response='pending').exists())
        app.status = 'submitted'
        app.submitted_at = timezone.now()
        app.save(update_fields=['status', 'submitted_at'])
        adviser_endorse_application(app, self.adviser_user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        for user in (self.chair_user, self.p1_user, self.p2_user, self.p3_user):
            record_panel_decision(app, user, 'approved', file_obj=sig(f'{user.email}.png'), signature_consent=True)
        department_head_recommend_application(app, self.dh, approved=True, signature_consent=True)
        dean_final_approve_application(
            app, self.dean, approved=True, comments='Approved.',
            signature_file=sig('dean.png'),
            signature_consent=True,
        )
        app.refresh_from_db()
        return app

    # -- main E2E ------------------------------------------------------------
    def test_full_workflow_via_api(self):
        c = self.client
        # 1. Student account exists (created directly: open Djoser
        # self-registration is closed; new applicants use the pending
        # registration workflow covered by test_pending_registration).
        student = UserAccount.objects.create_user(
            email='student@example.com', password='pass12345',
            first_name='Stu', last_name='Dent', account_type='student',
            is_student=True, department=self.dept,
        )

        # 2. Academic registration submitted by the student.
        self.auth(student)
        res = c.post('/api/registration/student/', {
            'department': self.dept, 'adviser_id': self.adviser.facultyID,
            'proponents': [
                {'name': 'Stu Dent', 'email': 'student@example.com', 'student_number': '2024-001'},
                {'name': 'A One', 'email': 'a@example.com'},
                {'name': 'B Two', 'email': 'b@example.com'},
            ],
        }, format='json')
        self.assertEqual(res.status_code, 201, body(res))
        self.assertEqual(body(res)['status'], 'submitted')
        self.assertEqual(body(res)['adviser_name'], self.adviser.name)

        # 3. Unassigned adviser cannot approve; assigned adviser can.
        self.auth(self.other_adviser_user)
        res = c.post(f'/api/registration/student/{student.userID}/review/',
                     {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        self.auth(self.adviser_user)
        res = c.post(f'/api/registration/student/{student.userID}/review/',
                     {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'approved')

        # 4. Adviser assigns faculty, then the student submits the nomination.
        res = c.put('/api/panel/rosters/', {'student_id': student.pk,
                    'faculty_roster': self.nomination_roster()}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        student.refresh_from_db()  # force_authenticate uses this instance
        self.auth(student)
        res = c.post('/api/panel-nominations/', {
            'department': self.dept, 'research_title': 'E2E Study',
            'lead_researcher': 'Stu Dent', 'lead_contactno': '0917',
            'proponents': [{'name': 'Stu Dent'}, {'name': 'A'}, {'name': 'B'}],
            'faculty_roster': self.nomination_roster(), 'submit': True,
        }, format='json')
        self.assertEqual(res.status_code, 201, body(res))
        nomination = body(res)
        self.assertEqual(nomination['status'], 'submitted')

        # Department Head cannot act before the Adviser (premature DH approval).
        self.auth(self.dh)
        res = c.post(f"/api/panel-nominations/{nomination['nomination_id']}/department-head-review/",
                     {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 400, body(res))

        # 5./6. Adviser approves -> invitations sent.
        self.auth(self.adviser_user)
        res = c.post(f"/api/panel-nominations/{nomination['nomination_id']}/adviser-review/",
                     {'signature_consent': 'true', 'decision': 'approved', 'comments': 'Pleased to recommend.'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'panel_invited')
        invitations = body(res)['panel_invitations']
        self.assertEqual(len(invitations), 4)
        self.assertNotIn(self.adviser.pk, [entry['faculty_id'] for entry in invitations])
        self.assertEqual(body(c.get('/api/panel/invitations/?include_history=1')), [])

        # DH final approval while invitations are still pending must fail.
        # (Backend raises WorkflowError code 'blocked' -> HTTP 400.)
        self.auth(self.dh)
        res = c.post(f"/api/panel-nominations/{nomination['nomination_id']}/department-head-review/",
                     {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 400, body(res))
        self.assertIn('Pending responses', body(res)['error'])

        # Declining without a reason must fail.
        chair_assignment = next(i for i in invitations if i['faculty_id'] == self.chair.facultyID)
        self.auth(self.chair_user)
        res = c.post(f"/api/panel/assignments/{chair_assignment['assignment_id']}/respond/",
                     {'decision': 'decline'}, format='json')
        self.assertEqual(res.status_code, 400, body(res))
        res = c.post(f"/api/panel/assignments/{chair_assignment['assignment_id']}/respond/",
                     {'decision': 'accept', 'signature_consent': False}, format='json')
        self.assertEqual(body(res)['code'], 'signature_consent_required')

        # 7. Every panelist accepts (frontend payload shape).
        for inv in invitations:
            user = Faculty.objects.get(facultyID=inv['faculty_id']).user
            self.auth(user)
            res = c.post(f"/api/panel/assignments/{inv['assignment_id']}/respond/",
                         {'signature_consent': 'true', 'decision': 'accept'}, format='json')
            self.assertEqual(res.status_code, 200, body(res))

        # 8. Department Head final nomination approval.
        self.auth(self.dh)
        res = c.post(f"/api/panel-nominations/{nomination['nomination_id']}/department-head-review/",
                     {'decision': 'approved'}, format='json')
        self.assertEqual(body(res)['code'], 'signature_consent_required')
        res = c.post(f"/api/panel-nominations/{nomination['nomination_id']}/department-head-review/",
                     {'signature_consent': 'true', 'decision': 'approved', 'comments': 'Panel confirmed.'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'approved')
        self.assertIsNotNone(body(res)['department_head_approved_at'])

        # 9. Student submits the concept defense application.
        self.auth(student)
        res = c.post('/api/applications/', {
            'stage': 'concept', 'department': self.dept,
            'research_title': 'E2E Study', 'lead_researcher': 'Stu Dent',
            'lead_contactno': '0917', 'datetime_defense': '2026-12-20T09:00',
            'place_defense': 'Room 101', 'documenter': 'Doc Umenter',
            'proponents': [{'name': 'Stu Dent'}, {'name': 'A'}, {'name': 'B'}],
        }, format='json')
        self.assertIn(res.status_code, (200, 201), body(res))
        app_data = body(res)
        app_id = app_data['application_id']
        res = c.post(f'/api/applications/{app_id}/submit/', {}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'submitted')

        # Panel decision before endorsement must fail.
        self.auth(self.chair_user)
        res = c.post(f'/api/applications/{app_id}/approve/',
                     {'signature_consent': 'true', 'signature': sig('early.png')}, format='multipart')
        self.assertEqual(res.status_code, 409, body(res))

        # 10. Adviser endorses.
        self.auth(self.adviser_user)
        res = c.post(f'/api/applications/{app_id}/endorse/',
                     {'signature_consent': 'true', 'endorsed': True, 'comments': 'Endorsed.',
                      'date': '2026-12-20', 'start_time': '09:00', 'end_time': '10:00',
                      'venue_or_link': 'Room 101'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'panel_review')
        self.assertIsNotNone(body(res)['adviser_endorsed_at'])

        # Dean premature final approval must fail; DH premature recommendation too.
        self.auth(self.dean)
        res = c.post(f'/api/applications/{app_id}/final-approve/',
                     {'signature_consent': 'true', 'approved': 'true'}, format='multipart')
        self.assertEqual(res.status_code, 400, body(res))
        self.auth(self.dh)
        res = c.post(f'/api/applications/{app_id}/recommend/',
                     {'signature_consent': 'true', 'approved': True}, format='json')
        self.assertEqual(res.status_code, 400, body(res))

        # 11. Each non-adviser panelist approves with signature (multipart).
        for user in (self.chair_user, self.p1_user, self.p2_user, self.p3_user):
            self.auth(user)
            res = c.post(f'/api/applications/{app_id}/approve/', {
            'signature_consent': 'true',
                'signature': sig(f'{user.email}.png'), 'comments': 'Approved.',
            }, format='multipart')
            self.assertEqual(res.status_code, 200, body(res))

        c.force_authenticate(user=None)
        app = ApplicationDefense.objects.get(applicationID=app_id)
        self.assertIsNotNone(app.panel_review_completed_at)

        # Ordinary Admin cannot give Dean final approval.
        self.auth(self.admin)
        res = c.post(f'/api/applications/{app_id}/final-approve/',
                     {'signature_consent': 'true', 'approved': 'true'}, format='multipart')
        self.assertEqual(res.status_code, 403, body(res))

        # 12. Department Head recommends.
        self.auth(self.dh)
        self.assertTrue(body(c.get(f'/api/applications/{app_id}/'))['permissions']['can_recommend'])
        res = c.post(f'/api/applications/{app_id}/recommend/', {'approved': True}, format='json')
        self.assertEqual(body(res)['code'], 'signature_consent_required')
        res = c.post(f'/api/applications/{app_id}/recommend/',
                     {'signature_consent': 'true', 'approved': True, 'comments': 'Recommended.'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'recommended')

        # 13. Dean final approval with signature.
        self.auth(self.dean)
        self.assertTrue(body(c.get(f'/api/applications/{app_id}/'))['permissions']['can_final_approve'])
        res = c.post(f'/api/applications/{app_id}/final-approve/', {'approved': 'true'}, format='multipart')
        self.assertEqual(body(res)['code'], 'signature_consent_required')
        res = c.post(f'/api/applications/{app_id}/final-approve/', {
            'signature_consent': 'true',
            'approved': 'true', 'comments': 'Finally approved.',
        }, format='multipart')
        self.assertEqual(res.status_code, 200, body(res))
        data = body(res)
        self.assertEqual(data['status'], 'approved')
        self.assertIsNotNone(data['dean_approved_at'])
        self.assertTrue(data['has_final_signature'])
        dean_record = next(r for r in data['approval_records'] if r['action'] == 'dean_approved')
        self.assertTrue(dean_record['has_signature'])

        # 14. Signed form + signature downloads for authorized users only.
        self.auth(student)
        res = c.get(f'/api/applications/{app_id}/form/')
        self.assertEqual(res.status_code, 200)
        form_bytes = b''.join(res.streaming_content) if hasattr(res, 'streaming_content') else res.content
        self.assertEqual(form_bytes[:5], b'%PDF-')
        self.assertEqual(c.get(f'/api/applications/{app_id}/final-signature/').status_code, 200)
        res = c.get(f"/api/applications/{app_id}/approval-records/{dean_record['record_id']}/signature/")
        self.assertEqual(res.status_code, 200)
        self.auth(self.dh)
        self.assertEqual(c.get(f'/api/applications/{app_id}/final-signature/').status_code, 200)
        self.auth(self.outsider)
        self.assertEqual(c.get(f'/api/applications/{app_id}/final-signature/').status_code, 403)
        self.assertEqual(c.get(f'/api/applications/{app_id}/form/').status_code, 403)

        # Student was notified of the Dean decision.
        self.auth(student)
        titles = [n['title'] for n in body(c.get('/api/notifications/'))]
        self.assertIn('Dean final decision', titles)

    # -- Dean provisioning ----------------------------------------------------
    def test_admin_can_create_and_update_dean_dh_cannot(self):
        c = APIClient()
        payload = {
            'first_name': 'New', 'last_name': 'Dean',
            'email': 'new-dean@example.com', 'password': 'pass12345',
            'repassword': 'pass12345', 'account_type': 'dean',
            'department': self.dept, 'is_active': True,
        }
        # Department Head cannot create Dean accounts.
        c.force_authenticate(user=self.dh)
        res = c.post('/api/list-users/', payload, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        self.assertFalse(UserAccount.objects.filter(email='new-dean@example.com').exists())

        # Consolidated Admin manages accounts, including Dean provisioning
        # (system administration only; no academic approval authority).
        c.force_authenticate(user=self.admin)
        res = c.post('/api/list-users/', payload, format='json')
        self.assertEqual(res.status_code, 201, body(res))
        dean_data = body(res)
        self.assertEqual(dean_data['account_type'], 'dean')
        self.assertTrue(dean_data['is_dean'])
        dean = UserAccount.objects.get(email='new-dean@example.com')
        self.assertEqual(dean.account_type, 'dean')
        self.assertTrue(dean.is_dean)
        self.assertFalse(dean.is_staff)

        # Admin can update the Dean (name + keep canonical type).
        res = c.put(f'/api/list-users/{dean.userID}/', {
            'first_name': 'Renamed', 'account_type': 'dean',
        }, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        dean.refresh_from_db()
        self.assertEqual(dean.first_name, 'Renamed')
        self.assertEqual(dean.account_type, 'dean')
        self.assertTrue(dean.is_dean)

        # Department Head still cannot edit a Dean account or grant Dean role.
        c.force_authenticate(user=self.dh)
        res = c.put(f'/api/list-users/{dean.userID}/', {'first_name': 'Hacked'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        res = c.put(f'/api/list-users/{self.outsider.userID}/', {'account_type': 'dean'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))

        # Newly created Dean can really log in (JWT) and is routed as Dean.
        portal = APIClient()
        res = portal.post('/api/jwt/create/', {
            'email': 'new-dean@example.com', 'password': 'pass12345',
        }, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        res = portal.get('/api/user-role/')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['account_type'], 'dean')
        self.assertTrue(body(res)['is_dean'])
        # Dean can list applications for final approval (scope=all).
        res = portal.get('/api/applications/?scope=all')
        self.assertEqual(res.status_code, 200, body(res))

    def test_user_role_payloads_per_role(self):
        """Frontend login routing consumes these exact fields per role."""
        expectations = {
            self.make_student('role-student@example.com'): ('student', False),
            self.adviser_user: ('panel', False),
            self.dh: ('department_head', False),
            self.dean: ('dean', True),
            self.admin: ('admin', False),
            # Legacy superuser accounts were consolidated into Admin:
            # account_type resolves to 'admin' (is_dean flag remains set by
            # create_superuser but canonical role wins for routing).
            self.root: ('admin', True),
        }
        for user, (account_type, is_dean) in expectations.items():
            self.auth(user)
            res = self.client.get('/api/user-role/')
            self.assertEqual(res.status_code, 200, body(res))
            self.assertEqual(body(res)['account_type'], account_type, user.email)
            self.assertEqual(body(res)['role'], account_type, user.email)
            self.assertEqual(body(res)['is_dean'], is_dean, user.email)

    # -- failure scenarios ------------------------------------------------------
    def test_unregistered_panelist_cannot_be_assigned(self):
        c = self.client
        unreg = UserAccount.objects.create_user(
            email='unreg@example.com', password='pass12345',
            first_name='Un', last_name='Registered', account_type='panel',
            is_faculty=True, is_student=False, department=self.dept, is_active=True,
        )
        unreg_faculty = ensure_faculty_profile(unreg)
        app = ApplicationDefense.objects.create(
            user=self.make_student('assign-student@example.com'),
            defense_type='concept', status='draft', department=self.dept,
            research_title='Assign Test', lead_researcher='Stu Dent',
        )
        self.auth(self.dh)
        res = c.post(f'/api/applications/{app.applicationID}/panel/', {
            'faculty_id': unreg_faculty.facultyID, 'position': 'panel1',
        }, format='json')
        self.assertEqual(res.status_code, 400, body(res))
        self.assertIn('panel_registration_required', body(res).get('code', '') + body(res).get('error', ''))

    def test_panel_change_after_endorsement_invalidates_and_old_approvals_not_reused(self):
        student = self.make_student('change-student@example.com')
        self.approve_student_registration_service(student)
        app = self.make_approved_application_service(student, 'Change Study')
        # NOTE: make_approved_application_service ends at Dean approval; rebuild
        # an endorsed (not yet finally approved) attempt on a fresh application
        # to exercise the post-endorsement change path.
        student2 = self.make_student('change2@example.com')
        self.approve_student_registration_service(student2)
        from .panel_rosters import update_roster
        update_roster(self.adviser_user, {'student_id': student2.pk, 'faculty_roster': self.nomination_roster()})
        nom, _ = save_nomination(student2, {
            'department': self.dept, 'research_title': 'Change Study 2',
            'lead_researcher': 'Stu Dent',
            'proponents': [{'name': 'Stu Dent'}, {'name': 'A'}, {'name': 'B'}],
            'faculty_roster': self.nomination_roster(),
        }, submit=True)
        adviser_review_nomination(nom, self.adviser_user, 'approved', signature_consent=True)
        app2 = ApplicationDefense.objects.get(nomination=nom)
        for assignment in app2.panel_assignments.filter(is_active=True, source='nomination'):
            respond_to_assignment(assignment, assignment.panelist.user, True, signature_consent=True)
        department_head_review_nomination(nom, self.dh, 'approved', signature_consent=True)
        app2.status = 'submitted'
        app2.submitted_at = timezone.now()
        app2.save(update_fields=['status', 'submitted_at'])
        adviser_endorse_application(app2, self.adviser_user, endorsed=True, schedule={
            'date': f'2030-04-{app2.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        record_panel_decision(app2, self.chair_user, 'approved', file_obj=sig('chair.png'), signature_consent=True)
        old_attempt = app2.current_attempt
        self.assertTrue(PanelApproval.objects.filter(
            application=app2, attempt=old_attempt, status='approved').exists())

        # The panel is locked for direct DH assignment after endorsement.
        self.auth(self.dh)
        res = self.client.post(f'/api/applications/{app2.applicationID}/panel/', {
            'faculty_id': self.p1.facultyID, 'position': 'panel1',
        }, format='json')
        self.assertEqual(res.status_code, 403, body(res))

        # A panelist decline (after resetting to pending, as the invitation is
        # already accepted) invalidates endorsement and starts a new attempt.
        assignment = app2.panel_assignments.get(panelist=self.p2, is_active=True)
        assignment.response = 'pending'
        assignment.responded_at = None
        assignment.save(update_fields=['response', 'responded_at'])
        respond_to_assignment(assignment, self.p2_user, False, 'Schedule conflict')

        app2.refresh_from_db()
        self.assertEqual(app2.current_attempt, old_attempt + 1)
        self.assertIsNone(app2.adviser_endorsed_at)
        self.assertIsNone(app2.panel_review_completed_at)
        # Old approvals remain as history but must not satisfy the new attempt.
        self.assertTrue(PanelApproval.objects.filter(
            application=app2, attempt=old_attempt, status='approved').exists())
        self.assertFalse(PanelApproval.objects.filter(
            application=app2, attempt=app2.current_attempt, status='approved').exists())
        # DH recommendation is blocked on the new attempt.
        self.auth(self.dh)
        res = self.client.post(f'/api/applications/{app2.applicationID}/recommend/',
                               {'signature_consent': 'true', 'approved': True}, format='json')
        self.assertEqual(res.status_code, 400, body(res))

    def test_signature_endpoints_require_authorization(self):
        student = self.make_student('sig-student@example.com')
        self.approve_student_registration_service(student)
        app = self.make_approved_application_service(student, 'Signature Study')
        record = DefenseApprovalRecord.objects.get(application=app, action='dean_approved')
        self.assertTrue(record.signature)

        anon = APIClient()
        self.assertEqual(anon.get(f'/api/applications/{app.applicationID}/final-signature/').status_code, 401)
        self.assertEqual(anon.get(
            f'/api/applications/{app.applicationID}/approval-records/{record.recordID}/signature/').status_code, 401)

        for user in (student, self.dh, self.dean, self.p1_user):
            self.auth(user)
            self.assertEqual(
                self.client.get(f'/api/applications/{app.applicationID}/final-signature/').status_code,
                200, user.email)
            self.assertEqual(
                self.client.get(
                    f'/api/applications/{app.applicationID}/approval-records/{record.recordID}/signature/').status_code,
                200, user.email)

        self.auth(self.outsider)
        self.assertEqual(self.client.get(f'/api/applications/{app.applicationID}/final-signature/').status_code, 403)
        self.assertEqual(self.client.get(
            f'/api/applications/{app.applicationID}/approval-records/{record.recordID}/signature/').status_code, 403)
        # A record id from another application must not resolve here.
        self.auth(self.dean)
        res = self.client.get(f'/api/applications/{app.applicationID}/approval-records/999999/signature/')
        self.assertEqual(res.status_code, 404)

    def test_schedule_conflict_blocked_and_adjacent_allowed_via_api(self):
        student = self.make_student('sched-student@example.com')
        self.approve_student_registration_service(student)
        first = self.make_approved_application_service(student, 'Schedule Study One', stage='concept')
        second = self.make_approved_application_service(student, 'Schedule Study Two', stage='proposal')

        def move(app, start, end):
            self.auth(self.adviser_user)
            return self.client.post(f'/api/applications/{app.pk}/schedule/reschedule/', {
                'date': '2026-12-22', 'start_time': start, 'end_time': end,
                'venue_or_link': 'Room 202', 'reason': 'Changed availability',
                'schedule_id': app.schedules.get(is_active=True).pk, 'attempt': app.current_attempt,
            }, format='json')

        self.assertEqual(move(first, '09:00', '10:00').status_code, 200)
        overlapping = move(second, '09:30', '10:30')
        self.assertEqual(overlapping.status_code, 409, body(overlapping))
        self.assertTrue(body(overlapping)['conflicts'])
        adjacent = move(second, '10:00', '11:00')
        self.assertEqual(adjacent.status_code, 200, body(adjacent))
        self.assertEqual(body(adjacent)['conflicts'], [])
