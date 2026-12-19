import shutil
import tempfile

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .models import (
    ApplicationDefense, DefenseApprovalRecord, DefenseEndorsement, DefenseSchedule,
    Faculty, PanelApplication, PanelApproval, PanelAssignment, PanelRegistration,
    StudentProponent, UserAccount,
)
from .services import ensure_faculty_profile
from .workflow_services import (
    WorkflowError, adviser_endorse_application, adviser_review_nomination,
    assign_panelist, dean_final_approve_application, department_head_recommend_application,
    department_head_review_nomination, is_endorsed_for_attempt, record_panel_decision,
    respond_to_assignment, review_panel_registration, review_student_registration,
    save_nomination, submit_panel_registration, submit_student_registration,
)


PNG = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x04\x00\x00\x00\xb5\x1c\x0c\x02\x00\x00\x00\x0bIDATx\xdac\xd8\x0f\x00\x01\x01\x01\x00\x1b\x1d\xc3?\x00\x00\x00\x00IEND\xaeB`\x82'


def sig(name='sig.png'):
    from django.core.files.uploadedfile import SimpleUploadedFile
    return SimpleUploadedFile(name, PNG, content_type='image/png')


class MediaIsolatedTestCase:
    """Run file-saving tests against a temporary MEDIA_ROOT so signature
    uploads never land in (or linger in) the real working-tree media/."""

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


class Phase3WorkflowServiceTests(MediaIsolatedTestCase, TestCase):
    def setUp(self):
        self.dept = 'Information Technology'
        self.student = UserAccount.objects.create_user(email='s@example.com', password='pass12345', first_name='Stu', last_name='Dent', department=self.dept, is_active=True)
        # 2 more proponents
        self.student2 = UserAccount.objects.create_user(email='s2@example.com', password='pass12345', first_name='Stu2', last_name='Dent', department=self.dept, is_active=True)
        self.student3 = UserAccount.objects.create_user(email='s3@example.com', password='pass12345', first_name='Stu3', last_name='Dent', department=self.dept, is_active=True)
        self.adviser_user = UserAccount.objects.create_user(email='adv@example.com', password='pass12345', first_name='Ad', last_name='Viser', account_type='panel', is_faculty=True, department=self.dept, is_active=True)
        self.chair_user = UserAccount.objects.create_user(email='chair@example.com', password='pass12345', first_name='Ch', last_name='Air', account_type='panel', is_faculty=True, department=self.dept, is_active=True)
        self.p1_user = UserAccount.objects.create_user(email='p1@example.com', password='pass12345', first_name='P1', last_name='One', account_type='panel', is_faculty=True, department=self.dept, is_active=True)
        self.p2_user = UserAccount.objects.create_user(email='p2@example.com', password='pass12345', first_name='P2', last_name='Two', account_type='panel', is_faculty=True, department=self.dept, is_active=True)
        self.p3_user = UserAccount.objects.create_user(email='p3@example.com', password='pass12345', first_name='P3', last_name='Three', account_type='panel', is_faculty=True, department=self.dept, is_active=True)
        self.dh = UserAccount.objects.create_user(email='dh@example.com', password='pass12345', first_name='Dept', last_name='Head', account_type='department_head', is_department_head=True, is_headdept=True, department=self.dept, is_active=True)
        self.dean = UserAccount.objects.create_user(email='dean@example.com', password='pass12345', first_name='Dean', last_name='User', account_type='dean', is_dean=True, department=self.dept, is_active=True)
        self.other_dept_dh = UserAccount.objects.create_user(email='dh2@example.com', password='pass12345', first_name='Other', last_name='Head', account_type='department_head', is_department_head=True, department='Other Dept', is_active=True)

        self.adviser = ensure_faculty_profile(self.adviser_user)
        self.chair = ensure_faculty_profile(self.chair_user)
        self.p1 = ensure_faculty_profile(self.p1_user)
        self.p2 = ensure_faculty_profile(self.p2_user)
        self.p3 = ensure_faculty_profile(self.p3_user)
        # approve panel registrations for panel participants
        for u in [self.adviser_user, self.chair_user, self.p1_user, self.p2_user, self.p3_user]:
            reg = submit_panel_registration(u, {'full_name': f'{u.first_name} {u.last_name}', 'email': u.email, 'department': self.dept}, sig(f'{u.userID}.png'))
            review_panel_registration(reg, self.dh, 'approved')
        # Approvers snapshot their centralized profile signature.
        from django.core.files.base import ContentFile as _ContentFile
        for u in [self.adviser_user, self.chair_user, self.p1_user, self.p2_user, self.p3_user, self.dh, self.dean]:
            u.signature.save(f'user_{u.userID}_fixture.png', _ContentFile(PNG), save=True)

    def nomination_payload(self):
        return {
            'department': self.dept,
            'research_title': 'My Study',
            'proponents': [
                {'name': 'Stu Dent', 'email': 's@example.com'},
                {'name': 'Stu2 Dent', 'email': 's2@example.com'},
                {'name': 'Stu3 Dent', 'email': 's3@example.com'},
            ],
            'faculty_roster': [
                {'role': 'adviser', 'faculty_id': self.adviser.facultyID},
                {'role': 'panel_chair', 'faculty_id': self.chair.facultyID},
                {'role': 'panel1', 'faculty_id': self.p1.facultyID},
                {'role': 'panel2', 'faculty_id': self.p2.facultyID},
                {'role': 'panel3', 'faculty_id': self.p3.facultyID},
            ],
        }

    def make_submitted_nomination(self):
        submit_student_registration(self.student, {
            'department': self.dept,
            'adviser_id': self.adviser.facultyID,
            'proponents': [
                {'name': 'Stu Dent', 'email': 's@example.com'},
                {'name': 'Stu2 Dent', 'email': 's2@example.com'},
                {'name': 'Stu3 Dent', 'email': 's3@example.com'},
            ],
        })
        review_student_registration(self.student, self.adviser_user, 'approved')
        from .panel_rosters import update_roster
        update_roster(self.adviser_user, {'student_id': self.student.pk,
                                         'faculty_roster': self.nomination_payload()['faculty_roster']})
        nom, _ = save_nomination(self.student, self.nomination_payload(), submit=True)
        return nom

    def make_app(self, nomination):
        app = ApplicationDefense.objects.create(
            user=self.student, nomination=nomination, defense_type='concept', status='submitted',
            submitted_at=timezone.now(), department=self.dept, research_title=nomination.research_title,
            adviser=self.adviser, panel_chair=self.chair, panel1=self.p1, panel2=self.p2, panel3=self.p3,
            proponents=nomination.proponents,
        )
        # seed assignments for app
        for pos, fac in [('adviser', self.adviser), ('panel_chair', self.chair), ('panel1', self.p1), ('panel2', self.p2), ('panel3', self.p3)]:
            PanelAssignment.objects.create(application=app, panelist=fac, position=pos, attempt=1, assigned_by=self.dh, response='accepted', responded_at=timezone.now())
        app.panel_locked = True
        app.save(update_fields=['panel_locked'])
        return app

    def test_student_registration_requires_adviser_approval(self):
        submit_student_registration(self.student, {'department': self.dept, 'adviser_id': self.adviser.facultyID, 'proponents': [{'name':'Stu Dent'},{'name':'A'},{'name':'B'}]})
        self.student.refresh_from_db()
        self.assertEqual(self.student.registration_status, 'submitted')
        # cannot submit nomination before approval
        with self.assertRaises(WorkflowError):
            save_nomination(self.student, self.nomination_payload(), submit=True)
        review_student_registration(self.student, self.adviser_user, 'approved')
        self.student.refresh_from_db()
        self.assertEqual(self.student.registration_status, 'approved')
        self.assertTrue(StudentProponent.objects.filter(student=self.student).exists())

    def test_panel_registration_must_be_dh_approved_before_participation(self):
        u = UserAccount.objects.create_user(email='newp@example.com', password='pass12345', first_name='New', last_name='Panel', account_type='panel', is_faculty=True, department=self.dept, is_active=True)
        reg = submit_panel_registration(u, {'full_name': 'New Panel', 'email': u.email, 'department': self.dept}, sig('n.png'))
        self.assertEqual(reg.status, 'submitted')
        # DH other dept cannot approve
        with self.assertRaises(WorkflowError):
            review_panel_registration(reg, self.other_dept_dh, 'approved')
        review_panel_registration(reg, self.dh, 'approved')
        reg.refresh_from_db()
        self.assertEqual(reg.status, 'approved')

    def test_nomination_requires_adviser_then_dh_and_no_auto_approve(self):
        nom = self.make_submitted_nomination()
        self.assertEqual(nom.status, 'submitted')
        # DH cannot approve before adviser
        with self.assertRaises(WorkflowError):
            department_head_review_nomination(nom, self.dh, 'approved', signature_consent=True)
        nom = adviser_review_nomination(nom, self.adviser_user, 'approved', signature_consent=True)
        self.assertEqual(nom.status, 'panel_invited')
        # invitations seeded
        app = ApplicationDefense.objects.get(nomination=nom)
        self.assertTrue(app.panel_assignments.filter(is_active=True).exists())
        # panel accepts but nomination still not auto-approved
        for a in app.panel_assignments.filter(is_active=True, source='nomination'):
            respond_to_assignment(a, a.panelist.user, True, signature_consent=True)
        nom.refresh_from_db()
        self.assertEqual(nom.status, 'panel_invited')
        nom = department_head_review_nomination(nom, self.dh, 'approved', signature_consent=True)
        self.assertEqual(nom.status, 'approved')
        self.assertIsNotNone(nom.department_head_approved_at)

    def test_defense_chain_and_invalidations(self):
        nom = self.make_submitted_nomination()
        adviser_review_nomination(nom, self.adviser_user, 'approved', signature_consent=True)
        app = ApplicationDefense.objects.get(nomination=nom)
        # accept all invitations
        for a in app.panel_assignments.filter(is_active=True, source='nomination'):
            respond_to_assignment(a, a.panelist.user, True, signature_consent=True)
        department_head_review_nomination(nom, self.dh, 'approved', signature_consent=True)

        # move app to submitted-like state for endorsement
        app.status = 'submitted'
        app.submitted_at = timezone.now()
        app.save(update_fields=['status','submitted_at'])

        # panel cannot decide before endorsement
        with self.assertRaises(WorkflowError):
            record_panel_decision(app, self.chair_user, 'approved', file_obj=sig('c.png'), signature_consent=True)

        app = adviser_endorse_application(app, self.adviser_user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        self.assertEqual(app.status, 'panel_review')
        self.assertTrue(is_endorsed_for_attempt(app))

        # panel approvals with signatures
        for u in [self.chair_user, self.p1_user, self.p2_user]:
            record_panel_decision(app, u, 'approved', file_obj=sig(f'{u.userID}.png'), signature_consent=True)
        app.refresh_from_db()
        self.assertEqual(app.status, 'panel_review') # waiting last? p3 remaining
        record_panel_decision(app, self.p3_user, 'approved', file_obj=sig('p3.png'), signature_consent=True)
        app.refresh_from_db()
        self.assertEqual(app.status, 'panel_review')
        self.assertIsNotNone(app.panel_review_completed_at)

        # dean cannot approve before DH recommendation
        with self.assertRaises(WorkflowError):
            dean_final_approve_application(app, self.dean, approved=True, signature_consent=True)
        app = department_head_recommend_application(app, self.dh, approved=True, signature_consent=True)
        self.assertEqual(app.status, 'recommended')
        app = dean_final_approve_application(app, self.dean, approved=True, comments='ok', signature_consent=True)
        self.assertEqual(app.status, 'approved')
        self.assertIsNotNone(app.dean_approved_at)
        self.assertTrue(DefenseApprovalRecord.objects.filter(application=app, action='dean_approved').exists())


    def test_unassigned_adviser_cannot_approve_registration(self):
        submit_student_registration(self.student, {'department': self.dept, 'adviser_id': self.adviser.facultyID, 'proponents': [{'name':'Stu Dent'},{'name':'A'},{'name':'B'}]})
        self.student.refresh_from_db()
        self.assertEqual(self.student.registration_status, 'submitted')
        # other faculty in same dept is not the assigned adviser
        with self.assertRaises(WorkflowError):
            review_student_registration(self.student, self.chair_user, 'approved')
        # assigned adviser can approve
        review_student_registration(self.student, self.adviser_user, 'approved')
        self.student.refresh_from_db()
        self.assertEqual(self.student.registration_status, 'approved')

    def test_legacy_panel_review_endpoint_cannot_bypass_nomination_workflow(self):
        nom = self.make_submitted_nomination()
        # legacy endpoint should NOT directly approve nomination bypassing adviser/DH flow
        client = APIClient()
        client.force_authenticate(user=self.adviser_user)
        res = client.post('/api/panel/review/', {
            'type': 'panel_nomination',
            'id': nom.panelID,
            'status': 'approved',
            'comments': 'legacy bypass attempt',
            'committee_decision': True,
        }, format='json')
        # either forbidden/conflict/invalid, but must not result in final approved nomination
        nom.refresh_from_db()
        self.assertNotEqual(nom.status, 'approved')
        self.assertIn(res.status_code, (400, 403, 409))

    def test_old_panel_approvals_do_not_satisfy_new_attempt(self):
        nom = self.make_submitted_nomination()
        adviser_review_nomination(nom, self.adviser_user, 'approved', signature_consent=True)
        app = ApplicationDefense.objects.get(nomination=nom)
        for a in app.panel_assignments.filter(is_active=True, source='nomination'):
            respond_to_assignment(a, a.panelist.user, True, signature_consent=True)
        department_head_review_nomination(nom, self.dh, 'approved', signature_consent=True)
        app.status='submitted'; app.submitted_at=timezone.now(); app.save(update_fields=['status','submitted_at'])
        adviser_endorse_application(app, self.adviser_user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        for u in [self.chair_user, self.p1_user, self.p2_user, self.p3_user]:
            record_panel_decision(app, u, 'approved', file_obj=sig(f'old-{u.userID}.png'), signature_consent=True)
        app.refresh_from_db()
        self.assertIsNotNone(app.panel_review_completed_at)

        # simulate post-endorsement change moving to a new attempt (history preserved)
        old_attempt = app.current_attempt
        p2_assignment = PanelAssignment.objects.get(application=app, panelist=self.p2, is_active=True, attempt=old_attempt)
        # force decline path by resetting to pending
        p2_assignment.response = 'pending'; p2_assignment.responded_at=None; p2_assignment.save(update_fields=['response','responded_at'])
        # call decline through service (will invalidate and bump attempt)
        from .workflow_services import respond_to_assignment as _resp
        _resp(p2_assignment, self.p2_user, False, 'conflict')
        app.refresh_from_db()
        self.assertGreater(app.current_attempt, old_attempt)
        # old approvals remain but must not mark new attempt complete
        self.assertTrue(PanelApproval.objects.filter(application=app, attempt=old_attempt).exists())
        self.assertIsNone(app.panel_review_completed_at)
        with self.assertRaises(WorkflowError):
            department_head_recommend_application(app, self.dh, approved=True, signature_consent=True)
    def test_decline_after_endorsement_invalidates_and_requires_reendorsement(self):
        nom = self.make_submitted_nomination()
        adviser_review_nomination(nom, self.adviser_user, 'approved', signature_consent=True)
        app = ApplicationDefense.objects.get(nomination=nom)
        for a in app.panel_assignments.filter(is_active=True, source='nomination'):
            respond_to_assignment(a, a.panelist.user, True, signature_consent=True)
        department_head_review_nomination(nom, self.dh, 'approved', signature_consent=True)
        app.status = 'submitted'; app.submitted_at = timezone.now(); app.save(update_fields=['status','submitted_at'])
        adviser_endorse_application(app, self.adviser_user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        app.refresh_from_db()
        old_attempt = app.current_attempt
        # create a replacement scenario: mark p2 assignment pending to simulate decline action, then decline
        p2_assignment = app.panel_assignments.get(panelist=self.p2, is_active=True)
        p2_assignment.response = 'pending'
        p2_assignment.responded_at = None
        p2_assignment.save(update_fields=['response','responded_at'])
        respond_to_assignment(p2_assignment, self.p2_user, False, 'Schedule conflict')
        app.refresh_from_db()
        self.assertEqual(app.current_attempt, old_attempt + 1)
        self.assertEqual(app.status, 'submitted')
        self.assertIsNone(app.adviser_endorsed_at)
        self.assertFalse(is_endorsed_for_attempt(app))
        # history preserved
        self.assertTrue(DefenseEndorsement.objects.filter(application=app).exists())
        self.assertTrue(DefenseApprovalRecord.objects.filter(application=app, action='adviser_returned').exists())
        # old assignment history row exists (inactive)
        self.assertTrue(PanelAssignment.objects.filter(application=app, panelist=self.p2, attempt=old_attempt).exists())
        # cannot proceed to panel review without new endorsement
        with self.assertRaises(WorkflowError):
            record_panel_decision(app, self.chair_user, 'approved', file_obj=sig('c2.png'), signature_consent=True)
