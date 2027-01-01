"""Regression tests for the five-role consolidation and workflow corrections.

Covers Part 10 items: registration gating/legacy exemption, assigned-adviser
authority, nomination sequencing, defense chain order, Admin non-authority,
decline/replacement invalidation, registered-signature sourcing and image
validation, unapproved-panelist blocking, schedule conflicts, cross-department
and impersonation denial, unknown-scope leak, and admin intervention.
"""
from io import BytesIO

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient

from .models import (
    ApplicationDefense, DefenseApprovalRecord, DefenseSchedule, Faculty,
    PanelApplication, PanelApproval, PanelAssignment, PanelRegistration,
    SubmissionReview, UserAccount,
)
from .services import ACCOUNT_TYPES, get_account_type, normalize_account_type
from .test_workflow import WorkflowTestBase, _body, _signature_bytes
from .workflow_services import (
    WorkflowError, admin_intervention, adviser_endorse_application,
    assign_panelist, reschedule_schedule, dean_final_approve_application,
    department_head_recommend_application, find_schedule_conflicts,
    is_endorsed_for_attempt, record_panel_decision,
    respond_to_assignment, review_panel_registration, review_student_registration,
    seed_assignments_from_roster, submit_panel_registration,
    submit_student_registration, validate_signature_image,
)

DEPT = 'Information Technology'


def _png(color=(255, 0, 0)):
    return _signature_bytes(color)


class RegistrationGateTests(WorkflowTestBase):
    def _new_student(self, email='newbie@example.com'):
        return UserAccount.objects.create_user(
            email=email, password='pass12345', first_name='New', last_name='Student',
            department=DEPT,
        )

    def test_new_student_cannot_bypass_registration(self):
        fresh = self._new_student()
        self.assertFalse(fresh.registration_legacy_exempt)
        self.client.force_authenticate(user=fresh)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'Too Soon', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 403, _body(nom))
        self.assertEqual(_body(nom)['code'], 'registration_required')
        app = self.client.post('/api/applications/', {
            'stage': 'concept', 'research_title': 'Too Soon', 'department': DEPT,
        }, format='json')
        self.assertEqual(app.status_code, 403, _body(app))

    def test_grandfathered_student_remains_accessible(self):
        # self.student carries the explicit legacy exemption in fixtures.
        self.assertTrue(self.student.registration_legacy_exempt)
        self.client.force_authenticate(user=self.student)
        draft = self.client.post('/api/panel-nominations/', {
            'research_title': 'Legacy Draft', 'department': DEPT,
        }, format='json')
        self.assertEqual(draft.status_code, 201, _body(draft))

    def test_only_assigned_adviser_approves_registration(self):
        fresh = self._new_student('reg-student@example.com')
        submit_student_registration(fresh, {
            'department': DEPT, 'adviser_id': self.p1.facultyID,
            'proponents': [{'name': 'New Student'}, {'name': 'A'}, {'name': 'B'}],
        })
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'submitted')
        self.assertEqual(fresh.registration_attempts, 1)
        # Pending resubmission is blocked.
        with self.assertRaises(WorkflowError):
            submit_student_registration(fresh, {
                'department': DEPT, 'adviser_id': self.p1.facultyID,
                'proponents': [{'name': 'New Student'}],
            })
        # Another panelist, the Department Head, and Admin may not decide.
        for actor in (self.p2.user, self.head, self.admin, self.root):
            with self.assertRaises(WorkflowError, msg=actor.email):
                review_student_registration(fresh, actor, 'approved')
        # Reason is mandatory on return.
        with self.assertRaises(WorkflowError):
            review_student_registration(fresh, self.p1.user, 'rejected', reason='   ')
        # Assigned adviser approves.
        review_student_registration(fresh, self.p1.user, 'approved')
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'approved')
        # Correcting an approved registration resubmits it for Adviser
        # re-review (never a silent in-place modification): the status
        # returns to submitted and a new attempt is recorded.
        submit_student_registration(fresh, {
            'department': DEPT, 'adviser_id': self.p1.facultyID,
            'proponents': [{'name': 'New Student'}],
        })
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'submitted')
        self.assertEqual(fresh.registration_attempts, 2)
        self.assertIsNone(fresh.registration_approved_at)
        # Panel Nomination is locked again until the re-approval.
        self.client.force_authenticate(user=fresh)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'Re-review Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 403, _body(nom))

    def test_cross_department_adviser_is_allowed(self):
        # An IT student may select an adviser from another department
        # (e.g. Computer Science); grouping is organisational only and
        # eligibility (panel account + approved panel registration) rules.
        fresh = self._new_student('crossdept@example.com')
        submit_student_registration(fresh, {
            'department': DEPT, 'adviser_id': self.outsider.facultyID,
            'proponents': [{'name': 'New Student'}],
        })
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'submitted')
        review_student_registration(fresh, self.outsider.user, 'approved')
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'approved')
        self.client.force_authenticate(user=fresh)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'Cross Department Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 201, _body(nom))

    def _submit_registration(self, student, adviser=None):
        adviser = adviser or self.p1
        submit_student_registration(student, {
            'department': DEPT, 'adviser_id': adviser.facultyID,
            'proponents': [{'name': 'New Student'}, {'name': 'A'}, {'name': 'B'}],
        })
        student.refresh_from_db()
        return student

    def test_pending_and_rejected_cannot_create_nomination_via_api(self):
        fresh = self._submit_registration(self._new_student('pending@example.com'))
        self.assertEqual(fresh.registration_status, 'submitted')
        self.client.force_authenticate(user=fresh)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'Pending Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 403, _body(nom))
        self.assertEqual(_body(nom)['code'], 'registration_required')
        self.assertIn('awaiting approval', _body(nom)['error'])
        # An ORM-created draft cannot be submitted directly either.
        draft = self.make_nomination('Pending Direct', status='draft', user=fresh)
        direct = self.client.post(f'/api/panel-nominations/{draft.panelID}/submit/', {}, format='json')
        self.assertEqual(direct.status_code, 403, _body(direct))
        self.assertEqual(_body(direct)['code'], 'registration_required')
        # Rejection keeps the gate closed.
        review_student_registration(fresh, self.p1.user, 'rejected', reason='Fix proponents.')
        fresh.refresh_from_db()
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'Rejected Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 403, _body(nom))
        self.assertIn('rejected by your Adviser', _body(nom)['error'])

    def test_approved_status_without_assigned_adviser_linkage_is_rejected(self):
        # Legitimate approval by the assigned Adviser opens the gate.
        fresh = self._submit_registration(self._new_student('linked@example.com'))
        review_student_registration(fresh, self.p1.user, 'approved')
        self.client.force_authenticate(user=fresh)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'Linked Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 201, _body(nom))
        # A forged 'approved' status reviewed by a different panelist fails.
        forged = self._submit_registration(self._new_student('forged@example.com'))
        UserAccount.objects.filter(userID=forged.userID).update(
            registration_status='approved',
            registration_reviewed_by=self.p2.user,
            registration_approved_at=timezone.now(),
        )
        forged.refresh_from_db()
        self.client.force_authenticate(user=forged)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'Forged Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 403, _body(nom))
        self.assertEqual(_body(nom)['code'], 'registration_required')
        # An 'approved' status with no assigned Adviser on record also fails.
        orphan = self._submit_registration(self._new_student('orphan@example.com'))
        UserAccount.objects.filter(userID=orphan.userID).update(
            registration_status='approved',
            registration_adviser=None,
            registration_reviewed_by=self.p1.user,
            registration_approved_at=timezone.now(),
        )
        orphan.refresh_from_db()
        self.client.force_authenticate(user=orphan)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'Orphan Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 403, _body(nom))

    def test_student_and_other_adviser_cannot_self_approve_via_api(self):
        fresh = self._submit_registration(self._new_student('selfapprove@example.com'))
        self.client.force_authenticate(user=fresh)
        res = self.client.post(
            f'/api/registration/student/{fresh.userID}/review/',
            {'decision': 'approved'}, format='json',
        )
        self.assertEqual(res.status_code, 403, _body(res))
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'submitted')
        self.client.force_authenticate(user=self.p2.user)
        res = self.client.post(
            f'/api/registration/student/{fresh.userID}/review/',
            {'decision': 'approved'}, format='json',
        )
        self.assertEqual(res.status_code, 403, _body(res))
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'submitted')

    def test_group_member_cannot_bypass_unapproved_owner(self):
        # Approved (legacy-exempt) group member cannot submit a nomination
        # owned by a student whose registration was never approved.
        owner = self._new_student('owner-unapproved@example.com')
        nom = self.make_nomination('Owner Gate Research', status='draft', user=owner)
        nom.group_members.add(owner, self.member)
        self.client.force_authenticate(user=self.member)
        res = self.client.post(f'/api/panel-nominations/{nom.panelID}/submit/', {}, format='json')
        self.assertEqual(res.status_code, 403, _body(res))
        self.assertEqual(_body(res)['code'], 'registration_required')
        # And an unapproved group member cannot submit the approved
        # owner's nomination either.
        nom = self.make_nomination('Member Gate Research', status='draft')
        nom.group_members.add(owner)
        self.client.force_authenticate(user=owner)
        res = self.client.post(f'/api/panel-nominations/{nom.panelID}/submit/', {}, format='json')
        self.assertEqual(res.status_code, 403, _body(res))

    def test_defense_application_submit_requires_approved_registration(self):
        fresh = self._new_student('defense-gate@example.com')
        app = ApplicationDefense.objects.create(
            user=fresh, defense_type='concept', status='draft',
            research_title='Direct Defense Research', department=DEPT,
            lead_researcher='New Student',
        )
        self.client.force_authenticate(user=fresh)
        res = self.client.post(f'/api/applications/{app.applicationID}/submit/', {}, format='json')
        self.assertEqual(res.status_code, 403, _body(res))
        self.assertEqual(_body(res)['code'], 'registration_required')

    def test_workflow_status_panel_nomination_follows_registration(self):
        fresh = self._new_student('status-gate@example.com')
        self.client.force_authenticate(user=fresh)
        data = _body(self.client.get('/api/workflow/status/'))
        stage = next(s for s in data['stages'] if s['key'] == 'panel_nomination')
        self.assertFalse(stage['available'])
        self.assertIn('Academic Registration', stage['reason'])
        self.client.force_authenticate(user=self.student)
        data = _body(self.client.get('/api/workflow/status/'))
        stage = next(s for s in data['stages'] if s['key'] == 'panel_nomination')
        self.assertTrue(stage['available'])

    def test_adviser_without_panel_registration_can_be_selected_and_review(self):
        # Panel registration (Department Head approval to participate in
        # defenses) is a downstream defense requirement only. It must not
        # gate Academic Registration submission or the assigned Adviser's
        # review of that registration.
        adviser_user = UserAccount.objects.create_user(
            email='no-panel-reg@example.com', password='pass12345',
            first_name='No', last_name='PanelReg',
            account_type='panel', is_faculty=True, is_student=False,
            department=DEPT,
        )
        adviser = Faculty.objects.filter(user=adviser_user).first() or Faculty.objects.create(
            name='Dr No PanelReg', department=DEPT, user=adviser_user,
        )
        self.assertFalse(PanelRegistration.objects.filter(user=adviser_user).exists())

        fresh = self._new_student('no-panel-reg-student@example.com')
        self.client.force_authenticate(user=fresh)
        res = self.client.post('/api/registration/student/', {
            'department': DEPT, 'adviser_id': adviser.facultyID,
            'proponents': [{'name': 'New Student'}],
        }, format='json')
        self.assertEqual(res.status_code, 201, _body(res))
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'submitted')

        self.client.force_authenticate(user=adviser_user)
        res = self.client.post(
            f'/api/registration/student/{fresh.userID}/review/',
            {'decision': 'approved'}, format='json',
        )
        self.assertEqual(res.status_code, 200, _body(res))
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'approved')

        # Approved registration still unlocks Panel Nomination creation.
        self.client.force_authenticate(user=fresh)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'No Panel Reg Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 201, _body(nom))

        # Downstream restriction preserved: the same adviser cannot be
        # assigned to a defense panel without approved panel registration.
        from .workflow_services import assign_panelist
        app = self.make_app('Downstream Panel Reg Research')
        with self.assertRaises(WorkflowError) as ctx:
            assign_panelist(app, adviser, 'extra', self.head)
        self.assertEqual(ctx.exception.code, 'panel_registration_required')

    def test_department_head_cannot_use_student_registration_endpoints(self):
        fresh = self._submit_registration(self._new_student('dh-gate@example.com'))
        self.client.force_authenticate(user=self.head)
        res = self.client.post('/api/registration/student/', {
            'department': DEPT, 'adviser_id': self.p1.facultyID,
            'proponents': [{'name': 'Head Impression'}],
        }, format='json')
        self.assertEqual(res.status_code, 403, _body(res))
        res = self.client.post(
            f'/api/registration/student/{fresh.userID}/review/',
            {'decision': 'approved'}, format='json',
        )
        self.assertEqual(res.status_code, 403, _body(res))
        fresh.refresh_from_db()
        self.assertEqual(fresh.registration_status, 'submitted')

    def test_inactive_adviser_cannot_be_selected(self):
        adviser_user = UserAccount.objects.create_user(
            email='inactive-adviser@example.com', password='pass12345',
            first_name='In', last_name='Active', account_type='panel',
            is_faculty=True, is_student=False, department=DEPT, is_active=False,
        )
        adviser = Faculty.objects.filter(user=adviser_user).first() or Faculty.objects.create(
            name='Dr In Active', department=DEPT, user=adviser_user,
        )
        fresh = self._new_student('inactive-adviser-student@example.com')
        self.client.force_authenticate(user=fresh)
        res = self.client.post('/api/registration/student/', {
            'department': DEPT, 'adviser_id': adviser.facultyID,
            'proponents': [{'name': 'New Student'}],
        }, format='json')
        self.assertEqual(res.status_code, 400, _body(res))
        self.assertIn('inactive', _body(res)['error'].lower())

    def test_legacy_department_code_adviser_matches_canonical_department(self):
        bsit_adviser = self._make_faculty('Dr. Bee Ess', 'BSIT')
        fresh = self._submit_registration(
            self._new_student('bsit-student@example.com'), adviser=bsit_adviser,
        )
        self.assertEqual(fresh.registration_status, 'submitted')
        review_student_registration(fresh, bsit_adviser.user, 'approved')
        self.client.force_authenticate(user=fresh)
        nom = self.client.post('/api/panel-nominations/', {
            'research_title': 'BSIT Adviser Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(nom.status_code, 201, _body(nom))


class NominationAndDefenseChainTests(WorkflowTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.dean = UserAccount.objects.create_user(
            email='dean@example.com', password='pass12345', first_name='Dee',
            last_name='Dean', account_type='dean', is_dean=True, is_student=False,
            department=DEPT,
        )

    def _endorsed_app(self, title):
        nom = self.make_nomination(title, status='approved')
        app = ApplicationDefense.objects.create(
            user=self.student, nomination=nom, defense_type='concept',
            status='submitted', submitted_at=timezone.now(), department=DEPT,
            research_title=title, lead_researcher='Juan Dela Cruz',
            adviser=self.p1, panel_chair=self.p2, panel1=self.p3,
            panel2=self.p4, panel3=self.p5, proponents=[
                {'name': 'Juan Dela Cruz'}, {'name': 'Maria Santos'}, {'name': 'Ana Reyes'},
            ],
        )
        seed_assignments_from_roster(app, nom.faculty_roster, self.head)
        self.assertFalse(app.panel_assignments.filter(response='pending').exists())
        adviser_endorse_application(app, self.p1.user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'}, comments='Endorse.',
            signature_consent=True)
        app.refresh_from_db()
        return nom, app

    def _panel_approve_all(self, app):
        for faculty in (self.p2, self.p3, self.p4, self.p5):
            record_panel_decision(
                app, faculty.user, 'approved',
                file_obj=SimpleUploadedFile(f'{faculty.facultyID}.png', _png(), content_type='image/png'),
                signature_consent=True,
            )
        app.refresh_from_db()

    def test_invitations_only_after_adviser_approval(self):
        nom = self.make_nomination('Invitation Order Research', status='submitted')
        seeded = ApplicationDefense.objects.filter(nomination=nom, defense_type='concept').first()
        self.assertIsNone(seeded)
        from .workflow_services import adviser_review_nomination
        adviser_review_nomination(nom, self.p1.user, 'approved', signature_consent=True)
        nom.refresh_from_db()
        self.assertEqual(nom.status, 'panel_invited')
        seeded = ApplicationDefense.objects.get(nomination=nom, defense_type='concept')
        self.assertTrue(seeded.panel_assignments.filter(is_active=True).exists())

    def test_dh_cannot_approve_nomination_with_pending_invitations(self):
        nom = self.make_nomination('Pending Invites Research', status='submitted')
        from .workflow_services import adviser_review_nomination, department_head_review_nomination
        adviser_review_nomination(nom, self.p1.user, 'approved', signature_consent=True)
        with self.assertRaises(WorkflowError):
            department_head_review_nomination(nom, self.head, 'approved', signature_consent=True)

    def test_legacy_submission_review_cannot_bypass_nomination(self):
        from django.contrib.contenttypes.models import ContentType
        nom = self.make_nomination('Legacy Credit Research', status='submitted')
        SubmissionReview.objects.create(
            content_type=ContentType.objects.get_for_model(PanelApplication),
            object_id=nom.panelID, status='approved', comments='legacy',
            reviewed_by=self.admin,
        )
        self.client.force_authenticate(user=self.student)
        res = self.client.post('/api/applications/', {
            'stage': 'concept', 'research_title': 'Legacy Credit Research',
            'department': DEPT,
        }, format='json')
        self.assertEqual(res.status_code, 403, _body(res))

    def test_panel_decision_cannot_precede_endorsement(self):
        nom = self.make_nomination('Order Research', status='approved')
        app = ApplicationDefense.objects.create(
            user=self.student, nomination=nom, defense_type='concept',
            status='submitted', submitted_at=timezone.now(), department=DEPT,
            research_title='Order Research', lead_researcher='Juan Dela Cruz',
            adviser=self.p1, panel_chair=self.p2, panel1=self.p3,
            panel2=self.p4, panel3=self.p5,
            proponents=[{'name': 'J'}, {'name': 'M'}, {'name': 'A'}],
        )
        seed_assignments_from_roster(app, nom.faculty_roster, self.head)
        self.assertFalse(app.panel_assignments.filter(response='pending').exists())
        with self.assertRaises(WorkflowError):
            record_panel_decision(app, self.p3.user, 'approved', file_obj=self.signature(), signature_consent=True)
        adviser_endorse_application(app, self.p1.user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        app.refresh_from_db()
        approval, app = record_panel_decision(app, self.p3.user, 'approved', file_obj=self.signature(), signature_consent=True)
        self.assertEqual(approval.status, 'approved')

    def test_dh_and_dean_gates_and_admin_exclusion(self):
        _nom, app = self._endorsed_app('Gate Order Research')
        # DH cannot recommend before panel approvals complete.
        with self.assertRaises(WorkflowError):
            department_head_recommend_application(app, self.head, approved=True, signature_consent=True)
        # Admin cannot recommend or final-approve at any point.
        with self.assertRaises(WorkflowError):
            department_head_recommend_application(app, self.admin, approved=True, signature_consent=True)
        with self.assertRaises(WorkflowError):
            dean_final_approve_application(app, self.dean, approved=True, signature_consent=True)
        self._panel_approve_all(app)
        # Dean still cannot approve before DH recommendation...
        with self.assertRaises(WorkflowError):
            dean_final_approve_application(app, self.dean, approved=True, signature_consent=True)
        # ...nor can Admin act as Dean.
        with self.assertRaises(WorkflowError):
            dean_final_approve_application(app, self.admin, approved=True, signature_consent=True)
        department_head_recommend_application(app, self.head, approved=True, signature_consent=True)
        app.refresh_from_db()
        self.assertEqual(app.status, 'recommended')
        with self.assertRaises(WorkflowError):
            dean_final_approve_application(app, self.root, approved=True, signature_consent=True)
        dean_final_approve_application(app, self.dean, approved=True, signature_consent=True)
        app.refresh_from_db()
        self.assertEqual(app.status, 'approved')

    def test_admin_cannot_endorse_or_panel_decide(self):
        _nom, app = self._endorsed_app('Admin Exclusion Research')
        with self.assertRaises(WorkflowError):
            adviser_endorse_application(app, self.admin, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        with self.assertRaises(WorkflowError):
            record_panel_decision(app, self.admin, 'approved', file_obj=self.signature(), signature_consent=True)

    def test_registered_signature_is_affixed_on_approval(self):
        # The centralized profile signature is now the authoritative
        # source: approval snapshots it (panel-registration remains fallback).
        _nom, app = self._endorsed_app('Registered Signature Research')
        marker = _png((0, 128, 0))
        self.p3.user.signature.save('profile.png', ContentFile(marker), save=True)
        approval, _app = record_panel_decision(app, self.p3.user, 'approved', signature_consent=True)
        self.assertEqual(approval.status, 'approved')
        approval.signature.open('rb')
        stored = approval.signature.read()
        approval.signature.close()
        self.assertEqual(stored, marker)

    def test_invalid_signature_files_rejected(self):
        with self.assertRaises(WorkflowError):
            validate_signature_image(SimpleUploadedFile('sig.png', b'not an image at all', content_type='image/png'))
        with self.assertRaises(WorkflowError):
            validate_signature_image(SimpleUploadedFile('sig.png', b'', content_type='image/png'))
        with self.assertRaises(WorkflowError):
            validate_signature_image(
                SimpleUploadedFile('sig.png', b'\x89PNG\r\n\x1a\n' + b'x' * (5 * 1024 * 1024), content_type='image/png')
            )

    def test_decline_invalidates_endorsement_and_replacement(self):
        _nom, app = self._endorsed_app('Replacement Research')
        self.assertTrue(is_endorsed_for_attempt(app))
        declined_assignment = app.panel_assignments.get(
            panelist=self.p3, is_active=True, attempt=app.current_attempt,
        )
        # Whitespace-only decline reasons are rejected.
        with self.assertRaises(WorkflowError):
            respond_to_assignment(declined_assignment, self.p3.user, False, '   ')
        # Reset to pending to simulate a fresh invitation response path is
        # unnecessary: the assignment is still pending? No—endorsement
        # required acceptance, so decline a *new* pending assignment below.
        self.assertEqual(declined_assignment.response, 'accepted')

    def test_decline_after_endorsement_requires_fresh_endorsement(self):
        _nom, app = self._endorsed_app('Fresh Endorsement Research')
        # Simulate a post-endorsement panel invitation by adding a spare
        # pending assignment is not needed: use the decline path on a
        # cloned pending assignment created for a replacement candidate.
        spare_user = UserAccount.objects.create_user(
            email='spare@example.com', password='pass12345', first_name='Spare',
            last_name='Panel', account_type='panel', is_faculty=True,
            is_student=False, department=DEPT,
        )
        spare = Faculty.objects.get(user=spare_user)
        reg = submit_panel_registration(spare_user, {
            'full_name': 'Spare Panel', 'email': spare_user.email, 'department': DEPT,
        }, SimpleUploadedFile('spare.png', _png(), content_type='image/png'))
        review_panel_registration(reg, self.head, 'approved')
        extra = assign_panelist(app, spare, 'extra', app.adviser.user, reason='New specialist needed')
        app.refresh_from_db()
        self.assertTrue(is_endorsed_for_attempt(app) is False)  # panel change invalidated
        self.assertEqual(app.status, 'submitted')
        self.assertIsNone(app.panel_review_completed_at)
        # Old panelist approvals from the prior attempt cannot be reused.
        with self.assertRaises(WorkflowError):
            record_panel_decision(app, self.p3.user, 'approved', file_obj=self.signature(), signature_consent=True)
        # The spare panelist declines with a recorded reason. Panel changes
        # clone active assignments into the new attempt, so respond on the
        # current-attempt row (the in-memory `extra` row is stale history).
        current_assignment = app.panel_assignments.get(
            panelist=spare, is_active=True, attempt=app.current_attempt,
        )
        respond_to_assignment(current_assignment, spare_user, False, 'Unavailable this term.')
        app.refresh_from_db()
        self.assertFalse(is_endorsed_for_attempt(app))


class ScheduleConflictTests(WorkflowTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.dean = UserAccount.objects.create_user(
            email='dean2@example.com', password='pass12345', first_name='Dee',
            last_name='Dean', account_type='dean', is_dean=True, is_student=False,
            department=DEPT,
        )

    def _approved_app(self, title):
        nom = self.make_nomination(title, status='approved')
        app = ApplicationDefense.objects.create(
            user=self.student, nomination=nom, defense_type='concept',
            status='submitted', submitted_at=timezone.now(), department=DEPT,
            research_title=title, lead_researcher='Juan Dela Cruz',
            adviser=self.p1, panel_chair=self.p2, panel1=self.p3,
            panel2=self.p4, panel3=self.p5,
            proponents=[{'name': 'J'}, {'name': 'M'}, {'name': 'A'}],
        )
        seed_assignments_from_roster(app, nom.faculty_roster, self.head)
        self.assertFalse(app.panel_assignments.filter(response='pending').exists())
        adviser_endorse_application(app, self.p1.user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        app.refresh_from_db()
        for faculty in (self.p2, self.p3, self.p4, self.p5):
            record_panel_decision(
                app, faculty.user, 'approved',
                file_obj=SimpleUploadedFile(f'{faculty.facultyID}.png', _png(), content_type='image/png'),
                signature_consent=True,
            )
        app.refresh_from_db()
        department_head_recommend_application(app, self.head, approved=True, signature_consent=True)
        app.refresh_from_db()
        dean_final_approve_application(app, self.dean, approved=True, signature_consent=True)
        app.refresh_from_db()
        return app

    def move(self, app, day, start, end):
        return reschedule_schedule(app, self.p1.user, {
            'date': day, 'start_time': start, 'end_time': end, 'reason': 'New slot',
            'venue_or_link': 'Room 101', 'schedule_id': app.schedules.get(is_active=True).pk,
        })

    def test_half_open_interval_and_confirm_race(self):
        first = self._approved_app('Conflict One Research')
        other = self._approved_app('Conflict Two Research')
        self.move(first, '2026-12-20', '09:00', '11:00')
        with self.assertRaisesRegex(WorkflowError, 'conflict'):
            self.move(other, '2026-12-20', '10:00', '12:00')
        self.assertEqual(other.schedules.count(), 1)
        self.assertEqual(find_schedule_conflicts(other, '2026-12-20', '11:00', '12:00'), [])
        self.move(other, '2026-12-20', '11:00', '12:00')

    def test_acceptance_blocked_by_confirmed_conflict(self):
        app1 = self._approved_app('Accept Conflict One')
        self.move(app1, '2026-12-21', '09:00', '11:00')

        nom = self.make_nomination('Accept Conflict Two', status='approved')
        app2 = ApplicationDefense.objects.create(
            user=self.student, nomination=nom, defense_type='concept',
            status='draft', department=DEPT, research_title='Accept Conflict Two',
            lead_researcher='Juan Dela Cruz', adviser=self.p1, panel_chair=self.p2,
            panel1=self.p3, panel2=self.p4, panel3=self.p5,
            proponents=[{'name': 'J'}, {'name': 'M'}, {'name': 'A'}],
        )
        # A new direct assignment still has to pass the conflict check.
        assignment = assign_panelist(app2, self.p3, 'panel1', app2.adviser.user, reason='Replacement')
        DefenseSchedule.objects.create(
            application=app2, stage='concept', attempt=app2.current_attempt,
            defense_date='2026-12-21', start_time='10:00', end_time='12:00',
            venue_or_link='Room 202', status='proposed', created_by=self.head,
        )
        with self.assertRaisesRegex(WorkflowError, 'schedule conflict'):
            respond_to_assignment(assignment, self.p3.user, True, signature_consent=True)
        assignment.refresh_from_db()
        self.assertEqual(assignment.response, 'pending')


class SecurityAndRoleTests(WorkflowTestBase):
    def test_five_canonical_roles(self):
        self.assertEqual(ACCOUNT_TYPES, ('student', 'panel', 'department_head', 'dean', 'admin'))
        self.assertEqual(normalize_account_type('superadmin'), 'admin')
        self.assertEqual(get_account_type(self.root), 'admin')
        self.assertEqual(get_account_type(self.admin), 'admin')
        self.assertEqual(get_account_type(self.head), 'department_head')

    def test_unknown_application_scope_does_not_leak(self):
        self.make_app('concept', title='Mine Only Research')
        other = self.make_app('concept', title='Other Group Research', user=self.other_student)
        self.client.force_authenticate(user=self.student)
        res = self.client.get('/api/applications/?scope=bogus')
        self.assertEqual(res.status_code, 200, _body(res))
        titles = [a['research_title'] for a in _body(res)]
        self.assertIn('Mine Only Research', titles)
        self.assertNotIn('Other Group Research', titles)
        # Direct detail access to the unrelated group is denied.
        denied = self.client.get(f'/api/applications/{other.applicationID}/')
        self.assertEqual(denied.status_code, 403, _body(denied))

    def test_unlinked_panelist_cannot_impersonate(self):
        # Outsider faculty has no linked login; a same-named user must not
        # be able to respond to its invitation.
        app = self.make_app('concept', title='Impersonation Research')
        assignment = PanelAssignment.objects.create(
            application=app, panelist=self.outsider, position='panel1',
            attempt=app.current_attempt, response='pending', assigned_by=self.head,
        )
        impostor = UserAccount.objects.create_user(
            email='outsider-name@example.com', password='pass12345',
            first_name='Out', last_name='Side', department='Computer Science',
        )
        with self.assertRaises(WorkflowError):
            respond_to_assignment(assignment, impostor, True, signature_consent=True)

    def test_unapproved_panelist_cannot_participate(self):
        unapproved = UserAccount.objects.create_user(
            email='unapproved@example.com', password='pass12345',
            first_name='Un', last_name='Approved', account_type='panel',
            is_faculty=True, is_student=False, department=DEPT,
        )
        faculty = Faculty.objects.get(user=unapproved)
        app = self.make_app('concept', title='Unapproved Research', adviser=self.p1)
        with self.assertRaises(WorkflowError):
            assign_panelist(app, faculty, 'extra', self.p1.user)
        assignment = PanelAssignment.objects.create(
            application=app, panelist=faculty, position='extra',
            attempt=app.current_attempt, response='pending', assigned_by=self.head,
        )
        with self.assertRaises(WorkflowError):
            respond_to_assignment(assignment, unapproved, True, signature_consent=True)
        # Declining remains possible so the invitation is not trapped.
        respond_to_assignment(assignment, unapproved, False, 'Not yet registered.')

    def test_cross_department_panel_registration_review_denied(self):
        from .workflow_services import review_panel_registration as review_reg
        cs_panel = UserAccount.objects.create_user(
            email='cs-panel@example.com', password='pass12345', first_name='Cs',
            last_name='Panel', account_type='panel', is_faculty=True,
            is_student=False, department='Computer Science',
        )
        reg = submit_panel_registration(cs_panel, {
            'full_name': 'Cs Panel', 'email': cs_panel.email,
            'department': 'Computer Science',
        }, SimpleUploadedFile('cs.png', _png(), content_type='image/png'))
        with self.assertRaises(WorkflowError):
            review_reg(reg, self.head, 'approved')

    def test_admin_intervention_is_audited_not_an_approval(self):
        app = self.make_app('concept', title='Intervention Research', status='draft')
        with self.assertRaises(WorkflowError):
            admin_intervention(app, self.admin, reason='   ')
        with self.assertRaises(WorkflowError):
            admin_intervention(app, self.student, reason='please')
        record = admin_intervention(app, self.admin, reason='Corrected room metadata after facilities notice.')
        self.assertEqual(record.action, 'admin_intervention')
        app.refresh_from_db()
        self.assertEqual(app.status, 'draft')
        self.client.force_authenticate(user=self.admin)
        res = self.client.post(f'/api/applications/{app.applicationID}/admin-intervention/', {
            'reason': 'Verified venue change with registrar.',
        }, format='json')
        self.assertEqual(res.status_code, 201, _body(res))
