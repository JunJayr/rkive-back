"""Approval-before-account-creation registration lifecycle tests.

Covers the public pre-account student/panel registration workflow:
submission creates a PendingRegistration (never a UserAccount), only the
assigned Adviser / the Department Head of the selected department may
approve, approval atomically creates a loginable account, and
rejection/revision + credential-gated resubmission never create accounts.
"""
import re
from django.core import mail
from django.core.cache import cache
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
        cache.clear()
        self.addCleanup(cache.clear)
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

    def applicant(self, email='newstudent@example.com', password=PASSWORD):
        client = APIClient()
        res = client.post('/api/jwt/create/', {'email': email, 'password': password}, format='json')
        self.assertEqual(res.status_code, 202, body(res))
        self.assertEqual(body(res), {'registration': True})
        self.assertTrue(res.cookies['rkive_application']['httponly'])
        self.assertTrue(res.cookies['rkive_application']['secure'])
        self.assertFalse(res.cookies['access'].value or res.cookies['refresh'].value)
        return client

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
        self.assertEqual(res.status_code, 202, body(res))
        data = body(res)
        self.assertEqual(data, {'received': True})
        pending = PendingRegistration.objects.get()
        self.assertEqual(pending.status, 'submitted')
        self.assertFalse(pending.edit_token_hash)
        self.assertNotIn('password', data)
        self.assertNotIn('password_hash', data)
        # No login account exists yet, and the applicant cannot log in.
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())
        self.assertNotEqual(self.login_status('newstudent@example.com'), 200)
        # Lead proponent (the applicant) auto-included, flagged lead.
        lead = [p for p in pending.proponents if p['is_lead']]
        self.assertEqual(len(lead), 1)
        self.assertEqual(lead[0]['name'], 'New Student')
        # Adviser notified; audit recorded without credentials.
        self.assertTrue(Notification.objects.filter(recipient=self.adviser_user).exists())
        self.assertTrue(AuditLog.objects.filter(action='pending_registration.submitted', target_id=str(pending.pk)).exists())
        self.assertNotIn(PASSWORD, str(pending.password_hash))
        self.assertTrue(pending.password_hash.startswith('pbkdf2_sha256$'))

    def test_student_submission_validation_and_duplicates(self):
        for malformed in ({'first_name': 123}, {'email': ['invalid']}, {'proponents': 123},
                          {'proponents': [{'student_number': '0' * 101}]}):
            self.assertEqual(self.submit_student(**malformed).status_code, 400)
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
        self.assertEqual(res.status_code, 202, body(res))
        duplicate = body(res)
        self.assertFalse(PendingRegistration.objects.exists())
        # Duplicate requests are indistinguishable without valid credentials.
        res = self.submit_student()
        self.assertEqual(res.status_code, 202, body(res))
        self.assertEqual(body(res), duplicate)
        res = self.submit_student()
        self.assertEqual(res.status_code, 202, body(res))
        self.assertEqual(body(res), duplicate)
        self.assertEqual(PendingRegistration.objects.count(), 1)
        self.assertEqual(UserAccount.objects.filter(email='newstudent@example.com').count(), 0)

    # -- student approval -----------------------------------------------------
    def test_only_assigned_adviser_can_approve_student(self):
        res = self.submit_student()
        pending_id = PendingRegistration.objects.get().pk
        client = self.applicant()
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
        self.assertFalse(student.registration_legacy_exempt)
        self.assertEqual(body(client.get('/api/registration/public/status/'))['status'], 'approved')
        self.assertEqual(client.get('/api/user-role/').status_code, 401)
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

    def test_department_monitor_tracks_one_registration_across_account_creation(self):
        self.submit_student()
        pending = PendingRegistration.objects.get()
        self.assertTrue(Notification.objects.filter(
            recipient=self.adviser_user, link='/panel/registrations',
        ).exists())
        monitor = '/api/registration/student/?scope=department'
        self.auth(self.other_dh)
        self.assertEqual(self.client.get(monitor).data, [])
        self.auth(self.dh)
        self.assertEqual([row['status'] for row in self.client.get(monitor).data], ['submitted'])
        pending_group, = self.client.get(monitor + '&include=groups').data
        self.assertEqual(pending_group['stage'], 'Registration')
        self.assertEqual(len(pending_group['members']), 2)
        self.assertEqual(pending_group['members'][1]['student_number'], '2024-001')
        self.auth(self.adviser_user)
        review = f'/api/registration/public/student/{pending.pk}/review/'
        self.assertEqual(self.client.post(review, {'decision': 'approved'}, format='json').status_code, 200)
        self.auth(self.dh)
        self.assertEqual([row['status'] for row in self.client.get(monitor).data], ['approved'])
        approved_group, = self.client.get(monitor + '&include=groups').data
        self.assertEqual(approved_group['members'], pending_group['members'])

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
        pending_id = PendingRegistration.objects.get().pk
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

        client = self.applicant()
        res = client.get('/api/registration/public/status/?edit=1')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'revision_required')
        self.assertNotIn('password_hash', body(res))
        self.assertEqual(body(res)['reason'], 'Fix proponent email.')
        self.assertEqual(len(body(res)['form']['proponents']), 2)

        # Resubmit corrected application with a new password.
        resubmit_url = '/api/registration/public/resubmit/'
        new_password = 'Fr3sh!Passw0rd'
        denied = client.post(resubmit_url, {
            'password': new_password, 're_password': new_password,
        }, format='json', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(denied.status_code, 400)
        res = client.post(resubmit_url, {
            'first_name': 'New', 'last_name': 'Student',
            'email': 'newstudent@example.com', 'department': DEPT,
            'password': new_password, 're_password': new_password, 'current_password': PASSWORD,
            'proponents': [
                {'name': 'New Student', 'email': 'newstudent@example.com', 'student_number': '2024-777', 'is_lead': True},
                {'name': 'Peer One', 'email': 'peer-fixed@example.com', 'student_number': '2024-001'},
            ],
        }, format='json', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res.status_code, 200, body(res))
        pending = PendingRegistration.objects.get()
        self.assertEqual(pending.status, 'submitted')
        self.assertEqual(pending.attempts, 2)
        self.assertEqual(client.get('/api/registration/public/status/').status_code, 403)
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
        pending_id = PendingRegistration.objects.get().pk
        self.auth(self.adviser_user)
        res = self.client.post(
            f'/api/registration/public/student/{pending_id}/review/',
            {'decision': 'rejected', 'reason': 'Incomplete documents.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['status'], 'rejected')
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())
        self.auth(None)
        replacement = 'Fr3sh!Passw0rd'
        duplicate = self.submit_student(password=replacement, re_password=replacement,
                                        adviser_id=self.other_adviser.pk)
        self.assertEqual(body(duplicate), {'received': True})
        self.assertEqual(PendingRegistration.objects.count(), 1)
        self.assertEqual(self.login_status('newstudent@example.com', replacement), 401)
        client = self.applicant()
        res = client.post('/api/registration/public/resubmit/', {'first_name': 'Corrected'},
                          format='json', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res.status_code, 200, body(res))
        row = PendingRegistration.objects.get(pk=pending_id)
        self.assertEqual(row.adviser_id, self.adviser.pk)
        self.assertEqual(row.status, 'submitted')

    # -- panel lifecycle --------------------------------------------------------
    def test_panel_submission_and_department_head_approval(self):
        res = self.submit_panel()
        self.assertEqual(res.status_code, 202, body(res))
        self.assertEqual(body(res), {'received': True})
        pending = PendingRegistration.objects.get()
        self.assertEqual(pending.status, 'submitted')
        self.assertTrue(pending.signature)
        client = self.applicant('newpanel@example.com')
        self.assertEqual(body(client.get('/api/registration/public/status/'))['authority'], 'Dept Head')
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())
        self.assertNotEqual(self.login_status('newpanel@example.com'), 200)
        # Department Head of the selected department notified.
        self.assertTrue(Notification.objects.filter(recipient=self.dh, link='/faculty/pending-panel-registrations').exists())

        pending_id = pending.pk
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
        self.assertEqual(res.status_code, 202, body(res))
        res = self.submit_panel()
        self.assertEqual(res.status_code, 202, body(res))
        self.assertEqual(PendingRegistration.objects.count(), 1)
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())

    def test_panel_revision_and_resubmission(self):
        res = self.submit_panel()
        pending_id = PendingRegistration.objects.get().pk
        review_url = f'/api/registration/public/panel/{pending_id}/review/'

        self.auth(self.dh)
        res = self.client.post(
            review_url, {'decision': 'revision_required', 'reason': 'Use your full legal name.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())
        self.assertNotEqual(self.login_status('newpanel@example.com'), 200)

        # Applicant retrieves and resubmits (existing signature preserved).
        client = self.applicant('newpanel@example.com')
        res = client.post(
            '/api/registration/public/resubmit/',
            {
                'first_name': 'New', 'last_name': 'Panel',
                'full_name': 'New Full Panel', 'email': 'newpanel@example.com',
                'department': DEPT,
            }, format='multipart', HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200, body(res))
        pending = PendingRegistration.objects.get()
        self.assertEqual(pending.status, 'submitted')
        self.assertEqual(pending.attempts, 2)
        self.assertTrue(pending.signature)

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
        pending_id = PendingRegistration.objects.get().pk
        self.auth(self.dh)
        res = self.client.post(
            f'/api/registration/public/panel/{pending_id}/review/',
            {'decision': 'rejected', 'reason': 'Not eligible.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newpanel@example.com').exists())
        self.assertNotEqual(self.login_status('newpanel@example.com'), 200)
        self.assertFalse(PanelRegistration.objects.filter(email='newpanel@example.com').exists())
        data = body(self.applicant('newpanel@example.com').get('/api/registration/public/status/'))
        self.assertEqual(data['status'], 'rejected')
        self.assertEqual(data['reason'], 'Not eligible.')

    def test_old_registration_uses_password_only_and_has_no_workspace_access(self):
        self.submit_student(adviser_id=self.other_adviser.pk)
        PendingRegistration.objects.update(edit_token_hash='a' * 64)
        status = '/api/registration/public/status/'
        self.assertEqual(self.client.get(status).status_code, 403)
        self.assertEqual(self.client.post('/api/registration/public/lookup/').status_code, 404)
        client = self.applicant('NewStudent@Example.com')
        data = body(client.get(status + '?edit=1'))
        self.assertEqual(set(data), {'kind', 'status', 'full_name', 'email', 'department',
                                     'authority', 'reason', 'submitted_at'})
        self.assertEqual(data['authority'], self.other_adviser.name)
        for path in ('user-role', 'applications', 'panel-nominations', 'profile', 'users/me',
                     'workflow/status', 'list-files', 'repository/manuscripts', 'registration/public/student/queue'):
            self.assertIn(client.get(f'/api/{path}/').status_code, (401, 403), path)
        url = '/api/registration/public/resubmit/'
        self.assertEqual(client.post(url, {}).status_code, 403)
        self.assertEqual(client.post(url, {}, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code, 400)
        cookie = client.cookies['rkive_application'].value
        self.assertEqual(client.post('/api/logout/').status_code, 204)
        client.cookies['rkive_application'] = cookie
        self.assertEqual(client.get(status).status_code, 403)

    def test_invalid_credentials_and_inactive_account(self):
        self.submit_student()
        self.legacy_student.is_active = False
        self.legacy_student.save()
        for email in ('missing@example.com', 'newstudent@example.com', self.admin.email, self.legacy_student.email):
            res = self.client.post('/api/jwt/create/', {'email': email, 'password': 'wrong'}, format='json')
            self.assertEqual(res.status_code, 401)
            self.assertEqual(body(res), {'detail': 'Incorrect email address or password.'})
        self.assertEqual(self.login_status(self.legacy_student.email, 'pass12345'), 403)

    def test_admin_provisioning_cannot_override_pending(self):
        self.submit_student()
        self.auth(self.admin)
        for url in ('/api/list-users/', '/api/users/'):
            res = self.client.post(url, self.student_payload(), format='json')
            self.assertEqual(res.status_code, 400, body(res))
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())

    def test_password_reset_before_and_after_approval(self):
        self.submit_student()
        client = self.applicant()
        for email in ('newstudent@example.com', self.legacy_student.email):
            res = self.client.post('/api/users/reset_password/', {'email': email}, format='json')
            self.assertEqual(res.status_code, 204, body(res))
            uid, token = re.search(r'password-reset/([\w-]+)/([\w-]+)', mail.outbox[-1].body).groups()
            payload = {'uid': uid, 'token': token, 'new_password': 'Fr3sh!Passw0rd',
                       're_new_password': 'Fr3sh!Passw0rd'}
            url = '/api/users/reset_password_confirm/'
            res = self.client.post(url, payload, format='json')
            self.assertEqual(res.status_code, 204, body(res))
            self.assertEqual(self.client.post(url, payload, format='json').status_code, 400)
        self.assertEqual(client.get('/api/registration/public/status/').status_code, 403)
        self.assertEqual(self.login_status('newstudent@example.com'), 401)
        self.assertEqual(self.login_status('newstudent@example.com', 'Fr3sh!Passw0rd'), 202)
        self.assertEqual(self.login_status(self.legacy_student.email, 'Fr3sh!Passw0rd'), 200)
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())

    def test_auth_and_status_rate_limits(self):
        for _ in range(8):
            self.client.post('/api/jwt/create/', {'email': 'me@example.com'}, format='json')
        self.assertEqual(self.login_status('me@example.com'), 429)
        for _ in range(60):
            self.client.get('/api/registration/public/status/')
        self.assertEqual(self.client.get('/api/registration/public/status/').status_code, 429)
        self.assertEqual(self.client.delete('/api/registration/public/status/').status_code, 204)

    def test_tab_and_device_logins_are_independent(self):
        a, b, c = [f'/api/tabs/{letter * 32}/' for letter in 'abc']
        device = APIClient()

        def login(client, path, user):
            res = client.post(path + 'jwt/create/', {
                'email': user.email, 'password': 'pass12345',
            }, format='json', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertEqual(body(res), {'authenticated': True})
            for cookie in res.cookies.values():
                self.assertEqual(cookie['path'], path)
                self.assertTrue(cookie['httponly'])

        login(self.client, a, self.admin)
        login(self.client, b, self.adviser_user)
        login(device, a, self.admin)
        self.client.cookies['access'] = self.client.cookies['access_' + 'a' * 32].value
        self.assertEqual(self.client.get(c + 'user-role/').status_code, 401)
        self.assertEqual(body(self.client.get(a + 'user-role/'))['role'], 'admin')
        self.assertEqual(body(self.client.get(b + 'user-role/'))['role'], 'panel')
        self.assertEqual(self.client.post(a + 'logout/').status_code, 204)
        self.assertEqual(self.client.get(a + 'user-role/').status_code, 401)
        self.assertNotEqual(self.client.post(a + 'jwt/refresh/', {}, format='json').status_code, 200)
        refreshed = self.client.post(b + 'jwt/refresh/', {}, format='json')
        self.assertEqual(body(refreshed), {'authenticated': True})
        self.assertEqual(refreshed.cookies['access_' + 'b' * 32]['path'], b)
        self.assertEqual(body(self.client.get(b + 'user-role/'))['role'], 'panel')
        self.assertEqual(body(device.get(a + 'user-role/'))['role'], 'admin')

    def test_switching_sessions_clears_cookies_and_revokes_status(self):
        self.submit_student()
        client = self.applicant()
        old_session = client.cookies['rkive_application'].value
        login = client.post('/api/jwt/create/', {
            'email': self.admin.email, 'password': 'pass12345',
        }, format='json', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(body(login), {'authenticated': True})
        self.assertTrue(client.cookies['access']['httponly'])
        self.assertEqual(body(client.get('/api/user-role/'))['role'], 'admin')
        replay = APIClient()
        replay.cookies['rkive_application'] = old_session
        self.assertEqual(replay.get('/api/registration/public/status/').status_code, 403)
        res = client.post('/api/jwt/create/', {
            'email': 'newstudent@example.com', 'password': PASSWORD,
        }, format='json')
        self.assertEqual(res.status_code, 202)
        self.assertEqual(client.get('/api/user-role/').status_code, 401)
        self.assertNotEqual(client.post('/api/jwt/refresh/', {}, format='json').status_code, 200)

    def test_expired_and_untrusted_application_sessions(self):
        from django.contrib.sessions.models import Session
        from django.utils import timezone
        self.submit_student()
        client = self.applicant()
        url = '/api/registration/public/status/'
        self.assertEqual(client.get(url, HTTP_ORIGIN='https://other.example.com').status_code, 403)
        Session.objects.filter(session_key=client.cookies['rkive_application'].value).update(expire_date=timezone.now())
        self.assertEqual(client.get(url).status_code, 403)

    def test_unapproved_application_cannot_be_reviewed_by_superuser(self):
        self.submit_student()
        self.adviser_user.is_superuser = True
        self.adviser_user.save()
        self.auth(self.adviser_user)
        pk = PendingRegistration.objects.get().pk
        res = self.client.post(f'/api/registration/public/student/{pk}/review/',
                               {'decision': 'approved'}, format='json')
        self.assertEqual(res.status_code, 403)
        self.assertFalse(UserAccount.objects.filter(email='newstudent@example.com').exists())

    # -- regression: legacy accounts unchanged -----------------------------------
    def test_legacy_exempt_student_gate_unchanged(self):
        approved, _message = student_registration_gate(self.legacy_student)
        self.assertTrue(approved)
        self.assertTrue(self.legacy_student.registration_legacy_exempt)
        self.assertEqual(self.login_status('legacy@example.com', 'pass12345'), 200)
