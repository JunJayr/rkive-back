"""Approval-before-account-creation registration lifecycle tests.

Covers the public pre-account student/panel registration workflow:
submission creates a PendingRegistration (never a UserAccount), only the
assigned Adviser / the Department Head of the selected department may
approve, approval atomically creates a loginable account, and
rejection/revision + token-gated resubmission never create accounts.
"""
from django.test import TestCase
from rest_framework.test import APIClient

from .models import (
    AuditLog, Department, Faculty, Notification, PanelRegistration,
    PendingRegistration, StudentProponent, UserAccount,
)
from .test_phase3_workflows import MediaIsolatedTestCase, sig
from .workflow_services import student_registration_gate

PASSWORD = 'Str0ng!Pass99'
DEPT = 'Information Technology'
DEPT2 = 'Computer Science'


def body(res):
    try:
        return res.json()
    except Exception:
        return getattr(res, 'content', b'').decode('utf-8', 'replace')


class PendingRegistrationTests(MediaIsolatedTestCase, TestCase):
    def setUp(self):
        self.client = APIClient()
        Department.objects.create(name=DEPT, code='BSIT')
        Department.objects.create(name=DEPT2, code='BSCS')

        self.adviser_user = UserAccount.objects.create_user(
            email='adv@example.com', password='pass12345', first_name='Ad',
            last_name='Viser', account_type='panel', is_faculty=True,
            department=DEPT, is_active=True,
        )
        self.other_adviser_user = UserAccount.objects.create_user(
            email='adv2@example.com', password='pass12345', first_name='Other',
            last_name='Adviser', account_type='panel', is_faculty=True,
            department=DEPT2, is_active=True,
        )
        # Signal/ensure creates the linked Faculty profile for panel users.
        from .services import ensure_faculty_profile
        self.adviser = ensure_faculty_profile(self.adviser_user)
        self.other_adviser = ensure_faculty_profile(self.other_adviser_user)
        self.unlinked_faculty = Faculty.objects.create(
            name='Unlinked Professor', department=DEPT,
        )

        self.dh = UserAccount.objects.create_user(
            email='dh@example.com', password='pass12345', first_name='Dept',
            last_name='Head', account_type='department_head',
            is_department_head=True, is_headdept=True, department=DEPT,
            is_active=True,
        )
        self.other_dh = UserAccount.objects.create_user(
            email='dh2@example.com', password='pass12345', first_name='Other',
            last_name='Head', account_type='department_head',
            is_department_head=True, is_headdept=True, department=DEPT2,
            is_active=True,
        )
        self.admin = UserAccount.objects.create_user(
            email='admin@example.com', password='pass12345', first_name='Ad',
            last_name='Min', account_type='admin', is_staff=True, is_active=True,
        )
        self.legacy_student = UserAccount.objects.create_user(
            email='legacy@example.com', password='pass12345', first_name='Leg',
            last_name='Acy', account_type='student', is_student=True,
            department=DEPT, registration_legacy_exempt=True, is_active=True,
        )

    # -- helpers ------------------------------------------------------------
    def auth(self, user):
        self.client.force_authenticate(user=user)

    def student_payload(self, email='newstudent@example.com', **overrides):
        payload = {
            'first_name': 'New', 'last_name': 'Student', 'email': email,
            'password': PASSWORD, 're_password': PASSWORD,
            'department': DEPT, 'adviser_id': self.adviser.facultyID,
            'proponents': [
                {'name': 'Peer One', 'email': 'peer@example.com', 'student_number': '2024-001'},
            ],
        }
        payload.update(overrides)
        return payload

    def submit_student(self, **overrides):
        return self.client.post(
            '/api/registration/public/student/', self.student_payload(**overrides), format='json',
        )

    def panel_payload(self, email='newpanel@example.com', **overrides):
        payload = {
            'first_name': 'New', 'last_name': 'Panel', 'full_name': 'New Panel',
            'email': email, 'password': PASSWORD, 're_password': PASSWORD,
            'department': DEPT,
        }
        payload.update(overrides)
        return payload

    def submit_panel(self, signature_file=None, **overrides):
        payload = self.panel_payload(**overrides)
        if signature_file is None:
            signature_file = sig('panel-sig.png')
        payload['signature'] = signature_file
        return self.client.post('/api/registration/public/panel/', payload, format='multipart')

    def login_status(self, email, password=PASSWORD):
        client = APIClient()
        res = client.post('/api/jwt/create/', {'email': email, 'password': password}, format='json')
        return res.status_code

    # -- public option endpoints ---------------------------------------------
    def test_public_option_endpoints_are_anonymous_and_eligible_only(self):
        res = self.client.get('/api/registration/public/departments/')
        self.assertEqual(res.status_code, 200, body(res))
        names = [d['name'] for d in body(res)]
        self.assertIn(DEPT, names)

        res = self.client.get('/api/registration/public/advisers/')
        self.assertEqual(res.status_code, 200, body(res))
        ids = [a['faculty_id'] for a in body(res)]
        self.assertIn(self.adviser.facultyID, ids)
        self.assertNotIn(self.unlinked_faculty.facultyID, ids)

    def test_djoser_open_self_registration_is_closed(self):
        res = self.client.post('/api/users/', {
            'email': 'bypass@example.com', 'password': PASSWORD,
            're_password': PASSWORD, 'first_name': 'By', 'last_name': 'Pass',
        }, format='json')
        self.assertIn(res.status_code, (401, 403), body(res))
        self.assertFalse(UserAccount.objects.filter(email='bypass@example.com').exists())

    # -- student submission ---------------------------------------------------
    def test_student_submission_creates_pending_not_account(self):
        res = self.submit_student()
        self.assertEqual(res.status_code, 201, body(res))
        data = body(res)
        self.assertEqual(data['status'], 'submitted')
        self.assertTrue(data['edit_token'])
        self.assertNotIn('password', data)
        self.assertNotIn('password_hash', data)
        # No login account exists yet, and the applicant cannot log in.
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())
        self.assertNotEqual(self.login_status('newstudent@example.com'), 200)
        # Lead proponent (the applicant) auto-included, flagged lead.
        lead = [p for p in data['proponents'] if p['is_lead']]
        self.assertEqual(len(lead), 1)
        self.assertEqual(lead[0]['name'], 'New Student')
        # Adviser notified; audit recorded without credentials.
        self.assertTrue(Notification.objects.filter(recipient=self.adviser_user).exists())
        pending = PendingRegistration.objects.get(pk=data['pending_id'])
        self.assertTrue(AuditLog.objects.filter(action='pending_registration.submitted', target_id=str(pending.pk)).exists())
        self.assertNotIn(PASSWORD, str(pending.password_hash))
        self.assertTrue(pending.password_hash.startswith('pbkdf2_sha256$'))

    def test_student_submission_validation_and_duplicates(self):
        # Password mismatch
        res = self.submit_student(re_password='Different!Pass99')
        self.assertEqual(res.status_code, 400, body(res))
        # Weak/common password
        res = self.submit_student(password='password', re_password='password')
        self.assertEqual(res.status_code, 400, body(res))
        # Unknown department
        res = self.submit_student(department='No Such Department')
        self.assertEqual(res.status_code, 400, body(res))
        # Adviser without a linked panel account is ineligible
        res = self.submit_student(adviser_id=self.unlinked_faculty.facultyID)
        self.assertEqual(res.status_code, 400, body(res))
        # Email of an existing account
        res = self.submit_student(email='legacy@example.com')
        self.assertEqual(res.status_code, 409, body(res))
        # Happy path, then duplicate pending email conflicts
        res = self.submit_student()
        self.assertEqual(res.status_code, 201, body(res))
        res = self.submit_student()
        self.assertEqual(res.status_code, 409, body(res))
        self.assertEqual(UserAccount.objects.filter(email='newstudent@example.com').count(), 0)

    # -- student approval -----------------------------------------------------
    def test_only_assigned_adviser_can_approve_student(self):
        res = self.submit_student()
        pending_id = body(res)['pending_id']
        review_url = f'/api/registration/public/student/{pending_id}/review/'

        # Another adviser cannot approve.
        self.auth(self.other_adviser_user)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        # Department Head cannot approve student registrations.
        self.auth(self.dh)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        # Admin cannot approve academic registrations.
        self.auth(self.admin)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())

        # Assigned adviser approves -> account created, can log in.
        self.auth(self.adviser_user)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'approved')

        student = UserAccount.objects.get(email='newstudent@example.com')
        self.assertEqual(student.account_type, 'student')
        self.assertTrue(student.is_student)
        self.assertEqual(student.registration_status, 'approved')
        self.assertEqual(student.registration_adviser_id, self.adviser.facultyID)
        self.assertEqual(student.registration_reviewed_by_id, self.adviser_user.userID)
        self.assertEqual(student.department, DEPT)
        approved, _msg = student_registration_gate(student)
        self.assertTrue(approved)
        self.assertTrue(student.check_password(PASSWORD))
        self.assertEqual(self.login_status('newstudent@example.com'), 200)
        # Proponents persisted, student_number kept, lead flagged.
        props = list(StudentProponent.objects.filter(student=student).order_by('order'))
        self.assertEqual(len(props), 2)
        self.assertTrue(props[0].is_lead)
        self.assertEqual(props[1].student_number, '2024-001')
        # Applicant notified of approval.
        self.assertTrue(Notification.objects.filter(recipient=student, title__icontains='approved').exists())

        # Double approval is rejected; no duplicate account.
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 400, body(res))
        self.assertEqual(UserAccount.objects.filter(email='newstudent@example.com').count(), 1)

    def test_student_queue_scoped_to_assigned_adviser(self):
        self.submit_student()
        self.auth(self.other_adviser_user)
        res = self.client.get('/api/registration/public/student/queue/')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res), [])
        self.auth(self.adviser_user)
        res = self.client.get('/api/registration/public/student/queue/')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(len(body(res)), 1)
        self.assertEqual(body(res)[0]['proponent_count'], 2)

    def test_student_rejection_and_revision_resubmission(self):
        res = self.submit_student()
        data = body(res)
        pending_id, token = data['pending_id'], data['edit_token']
        review_url = f'/api/registration/public/student/{pending_id}/review/'

        # Reason required for revision.
        self.auth(self.adviser_user)
        res = self.client.post(review_url, {'decision': 'revision_required'}, format='json')
        self.assertEqual(res.status_code, 400, body(res))

        res = self.client.post(
            review_url, {'decision': 'revision_required', 'reason': 'Fix proponent email.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())
        self.assertNotEqual(self.login_status('newstudent@example.com'), 200)

        # Lookup requires the correct token; no credentials exposed.
        self.client.force_authenticate(user=None)
        res = self.client.post('/api/registration/public/lookup/', {
            'email': 'newstudent@example.com', 'edit_token': 'wrong-token',
        }, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        res = self.client.post('/api/registration/public/lookup/', {
            'email': 'newstudent@example.com', 'edit_token': token,
        }, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'revision_required')
        self.assertNotIn('password_hash', body(res))

        # Resubmit corrected application with a new password.
        resubmit_url = f'/api/registration/public/student/{pending_id}/resubmit/'
        new_password = 'Fr3sh!Passw0rd'
        res = self.client.post(resubmit_url, {
            'edit_token': token, 'first_name': 'New', 'last_name': 'Student',
            'email': 'newstudent@example.com', 'department': DEPT,
            'password': new_password, 're_password': new_password,
            'proponents': [
                {'name': 'New Student', 'email': 'newstudent@example.com', 'student_number': '2024-777', 'is_lead': True},
                {'name': 'Peer One', 'email': 'peer-fixed@example.com', 'student_number': '2024-001'},
            ],
        }, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'submitted')
        self.assertEqual(body(res)['attempts'], 2)
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())

        # Adviser approves the resubmission; new password works, old does not.
        self.auth(self.adviser_user)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(self.login_status('newstudent@example.com', new_password), 200)
        self.assertNotEqual(self.login_status('newstudent@example.com', PASSWORD), 200)
        student = UserAccount.objects.get(email='newstudent@example.com')
        props = list(StudentProponent.objects.filter(student=student).order_by('order'))
        self.assertEqual(props[0].student_number, '2024-777')

    def test_student_rejection_creates_no_account(self):
        res = self.submit_student()
        pending_id = body(res)['pending_id']
        self.auth(self.adviser_user)
        res = self.client.post(
            f'/api/registration/public/student/{pending_id}/review/',
            {'decision': 'rejected', 'reason': 'Incomplete documents.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'rejected')
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())
        self.assertNotEqual(self.login_status('newstudent@example.com'), 200)

    # -- panel lifecycle --------------------------------------------------------
    def test_panel_submission_and_department_head_approval(self):
        res = self.submit_panel()
        self.assertEqual(res.status_code, 201, body(res))
        data = body(res)
        self.assertEqual(data['status'], 'submitted')
        self.assertTrue(data['edit_token'])
        self.assertTrue(data['has_signature'])
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())
        self.assertNotEqual(self.login_status('newpanel@example.com'), 200)
        # Department Head of the selected department notified.
        self.assertTrue(Notification.objects.filter(recipient=self.dh).exists())

        pending_id = data['pending_id']
        review_url = f'/api/registration/public/panel/{pending_id}/review/'

        # Signature viewable by the DH (and admin), not by the other DH.
        self.auth(self.other_dh)
        res = self.client.get(f'/api/registration/public/panel/{pending_id}/signature/')
        self.assertEqual(res.status_code, 403, body(res))
        self.auth(self.dh)
        res = self.client.get(f'/api/registration/public/panel/{pending_id}/signature/')
        self.assertEqual(res.status_code, 200, body(res))

        # Wrong-department DH and Admin cannot approve.
        self.auth(self.other_dh)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        self.auth(self.admin)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())

        # Correct DH approves -> panel account + registration + faculty + signature.
        self.auth(self.dh)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'approved')
        self.assertEqual(body(res)['created_user_id'] is not None, True)

        panel_user = UserAccount.objects.get(email='newpanel@example.com')
        self.assertEqual(panel_user.account_type, 'panel')
        self.assertTrue(panel_user.is_faculty)
        self.assertFalse(panel_user.is_student)
        self.assertEqual(panel_user.department, DEPT)
        self.assertTrue(panel_user.check_password(PASSWORD))
        self.assertEqual(self.login_status('newpanel@example.com'), 200)

        reg = PanelRegistration.objects.get(user=panel_user)
        self.assertEqual(reg.status, 'approved')
        self.assertTrue(reg.signature)
        self.assertEqual(reg.reviewed_by_id, self.dh.userID)
        self.assertIsNotNone(reg.reviewed_at)
        faculty = Faculty.objects.filter(user=panel_user).first()
        self.assertIsNotNone(faculty)
        self.assertEqual(reg.faculty_id, faculty.facultyID)
        self.assertTrue(panel_user.signature)

        # Double approval rejected, single account remains.
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 400, body(res))
        self.assertEqual(UserAccount.objects.filter(email='newpanel@example.com').count(), 1)

    def test_panel_queue_scoped_to_department_head(self):
        self.submit_panel()
        self.auth(self.other_dh)
        res = self.client.get('/api/registration/public/panel/queue/')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res), [])
        self.auth(self.dh)
        res = self.client.get('/api/registration/public/panel/queue/')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(len(body(res)), 1)
        # Advisers (non-DH) cannot use the DH queue.
        self.auth(self.adviser_user)
        res = self.client.get('/api/registration/public/panel/queue/')
        self.assertEqual(res.status_code, 403, body(res))

    def test_panel_validation_duplicates_and_missing_signature(self):
        # Missing signature file (multipart without signature field).
        payload = self.panel_payload()
        res = self.client.post('/api/registration/public/panel/', payload, format='multipart')
        self.assertEqual(res.status_code, 400, body(res))
        # Non-image signature rejected by content validation.
        from django.core.files.uploadedfile import SimpleUploadedFile
        res = self.submit_panel(signature_file=SimpleUploadedFile('x.png', b'not an image', content_type='image/png'))
        self.assertEqual(res.status_code, 400, body(res))
        # Unknown department
        res = self.submit_panel(department='Nowhere Dept')
        self.assertEqual(res.status_code, 400, body(res))
        # Duplicate active email
        res = self.submit_panel()
        self.assertEqual(res.status_code, 201, body(res))
        res = self.submit_panel()
        self.assertEqual(res.status_code, 409, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())

    def test_panel_revision_and_resubmission(self):
        res = self.submit_panel()
        data = body(res)
        pending_id, token = data['pending_id'], data['edit_token']
        review_url = f'/api/registration/public/panel/{pending_id}/review/'

        self.auth(self.dh)
        res = self.client.post(
            review_url, {'decision': 'revision_required', 'reason': 'Use your full legal name.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())
        self.assertNotEqual(self.login_status('newpanel@example.com'), 200)

        # Applicant retrieves and resubmits (existing signature preserved).
        self.client.force_authenticate(user=None)
        res = self.client.post(
            f'/api/registration/public/panel/{pending_id}/resubmit/',
            {
                'edit_token': token, 'first_name': 'New', 'last_name': 'Panel',
                'full_name': 'New Full Panel', 'email': 'newpanel@example.com',
                'department': DEPT,
            }, format='multipart',
        )
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'submitted')
        self.assertEqual(body(res)['attempts'], 2)
        self.assertTrue(body(res)['has_signature'])

        self.auth(self.other_dh)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 403, body(res))
        self.auth(self.dh)
        res = self.client.post(review_url, {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 200, body(res))
        panel_user = UserAccount.objects.get(email='newpanel@example.com')
        reg = PanelRegistration.objects.get(user=panel_user)
        self.assertEqual(reg.full_name, 'New Full Panel')
        self.assertEqual(self.login_status('newpanel@example.com'), 200)

    def test_panel_rejection_creates_no_account(self):
        res = self.submit_panel()
        pending_id = body(res)['pending_id']
        self.auth(self.dh)
        res = self.client.post(
            f'/api/registration/public/panel/{pending_id}/review/',
            {'decision': 'rejected', 'reason': 'Not eligible.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())
        self.assertNotEqual(self.login_status('newpanel@example.com'), 200)
        self.assertFalse(PanelRegistration.objects.filter(email='newpanel@example.com').exists())

    # -- regression: legacy accounts unchanged -----------------------------------
    def test_legacy_exempt_student_gate_unchanged(self):
        approved, _message = student_registration_gate(self.legacy_student)
        self.assertTrue(approved)
        self.assertTrue(self.legacy_student.registration_legacy_exempt)
        self.assertEqual(self.login_status('legacy@example.com', 'pass12345'), 200)
