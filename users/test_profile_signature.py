"""Centralized profile signature lifecycle tests (Phases 2-3)."""
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from .models import (
    ApplicationDefense, AuditLog, DefenseApprovalRecord, Department, PanelApproval,
    PendingRegistration, UserAccount,
)
from .test_workflow import WorkflowTestBase, _body, _signature_bytes
from .workflow_services import (
    WorkflowError, adviser_endorse_application, record_panel_decision,
    respond_to_assignment, seed_assignments_from_roster, submit_panel_registration,
)


class ProfileSignatureTests(WorkflowTestBase):
    def test_signature_requires_readable_ink(self):
        from .workflow_services import validate_signature_image
        for data in (_signature_bytes((255, 255, 255)), b'\x89PNG\r\n\x1a\nbroken'):
            with self.assertRaises(WorkflowError) as error:
                validate_signature_image(SimpleUploadedFile('signature.png', data))
            self.assertEqual(error.exception.code, 'invalid')

    def _png_file(self, name='signature.png'):
        return SimpleUploadedFile(name, _signature_bytes((255, 0, 0)), content_type='image/png')

    def test_profile_get_and_patch_own_information(self):
        self.client.force_authenticate(user=self.student)
        res = self.client.get('/api/profile/')
        self.assertEqual(res.status_code, 200, _body(res))
        body = _body(res)
        self.assertEqual(body['account_type'], 'student')
        self.assertFalse(body['has_signature'])
        res = self.client.patch('/api/profile/', {
            'first_name': 'Updated',
        }, format='json')
        self.assertEqual(res.status_code, 200, _body(res))
        self.assertEqual(_body(res)['first_name'], 'Updated')
        self.assertEqual(_body(res)['department'], 'Information Technology')
        self.student.refresh_from_db()
        self.assertEqual(self.student.first_name, 'Updated')
        self.assertTrue(AuditLog.objects.filter(action='user.profile_updated').exists())

    def test_profile_department_is_locked(self):
        self.client.force_authenticate(user=self.student)
        res = self.client.patch('/api/profile/', {'department': 'Computer Science'}, format='json')
        self.assertEqual(res.status_code, 403)
        self.student.refresh_from_db()
        self.assertEqual(self.student.department, 'Information Technology')

    def test_admin_and_dean_can_change_profile_department(self):
        Department.objects.get_or_create(name='Computer Science')
        dean = UserAccount.objects.create_user(
            email='profile-dean@example.com', password='pass12345', account_type='dean',
            first_name='Dean', last_name='Test', is_dean=True, is_student=False,
        )
        for user in (self.admin, dean):
            self.client.force_authenticate(user=user)
            res = self.client.patch('/api/profile/', {'department': 'Computer Science'}, format='json')
            self.assertEqual(res.status_code, 200, _body(res))
            user.refresh_from_db()
            self.assertEqual(user.department, 'Computer Science')
            res = self.client.patch('/api/profile/', {'department': 'Unknown department'}, format='json')
            self.assertEqual(res.status_code, 400)

    def test_profile_email_update(self):
        PendingRegistration.objects.create(kind='student', full_name='Pending Applicant',
                                           email='pending@example.com', department='IT')
        self.client.force_authenticate(user=self.student)
        for email in ('bad-email', '', self.member.email.upper(), 'PENDING@example.com'):
            res = self.client.patch('/api/profile/', {'email': email, 'first_name': 'Changed'}, format='json')
            self.assertEqual(res.status_code, 400, _body(res))
        self.student.refresh_from_db()
        self.assertEqual(self.student.first_name, 'Juan')
        res = self.client.patch('/api/profile/', {
            'email': 'Updated@example.com', 'first_name': 'Updated',
        }, format='json')
        self.assertEqual(res.status_code, 200, _body(res))
        self.student.refresh_from_db()
        self.assertEqual(self.student.email, 'updated@example.com')
        self.assertEqual(self.student.first_name, 'Updated')

    def test_djoser_change_email_requires_password_and_available_address(self):
        self.client.force_authenticate(user=self.student)
        def change(email, password):
            return self.client.post('/api/users/set_email/', {
                'new_email': email, 'current_password': password,
            }, format='json')

        self.assertEqual(change('updated@example.com', 'incorrect').status_code, 400)
        self.assertEqual(change(self.member.email.upper(), 'pass12345').status_code, 400)
        self.student.refresh_from_db()
        self.assertEqual(self.student.email, 'student@example.com')
        self.assertEqual(change('updated@example.com', 'pass12345').status_code, 204)
        self.student.refresh_from_db()
        self.assertEqual(self.student.email, 'updated@example.com')
        self.assertTrue(self.student.is_active)

    def test_signature_upload_preview_and_remove(self):
        self.client.force_authenticate(user=self.student)
        res = self.client.post(
            '/api/profile/signature/', {'signature': self._png_file()},
            format='multipart',
        )
        self.assertEqual(res.status_code, 200, _body(res))
        self.assertTrue(_body(res)['has_signature'])
        self.assertTrue(AuditLog.objects.filter(action='user.signature_updated').exists())

        res = self.client.get('/api/profile/signature/image/')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.get('Content-Type', '').startswith('image/'))
        self.assertGreater(len(b''.join(res.streaming_content)), 0)

        res = self.client.delete('/api/profile/signature/')
        self.assertEqual(res.status_code, 200, _body(res))
        self.assertFalse(_body(res)['has_signature'])
        res = self.client.get('/api/profile/signature/image/')
        self.assertEqual(res.status_code, 404)

    def test_signature_is_isolated_per_user_and_validated(self):
        self.client.force_authenticate(user=self.student)
        res = self.client.post(
            '/api/profile/signature/', {'signature': self._png_file()},
            format='multipart',
        )
        self.assertEqual(res.status_code, 200, _body(res))
        # Another account sees only its own (empty) signature slot.
        self.client.force_authenticate(user=self.member)
        res = self.client.get('/api/profile/')
        self.assertFalse(_body(res)['has_signature'])
        res = self.client.get('/api/profile/signature/image/')
        self.assertEqual(res.status_code, 404)
        # Non-image uploads are rejected by content validation.
        bad = SimpleUploadedFile('notes.txt', b'not an image', content_type='text/plain')
        res = self.client.post('/api/profile/signature/', {'signature': bad}, format='multipart')
        self.assertEqual(res.status_code, 400, _body(res))
        self.assertFalse(_body(self.client.get('/api/profile/'))['has_signature'])

    def _read_file_field(self, field):
        field.open('rb')
        try:
            return field.read()
        finally:
            field.close()

    def test_approval_snapshots_survive_profile_signature_update(self):
        marker_a = _signature_bytes((255, 0, 0))
        marker_b = _signature_bytes((0, 0, 255))
        self.p1.user.signature.save('markera.png', ContentFile(marker_a), save=True)
        self.p3.user.signature.save('markera.png', ContentFile(marker_a), save=True)

        nom = self.make_nomination('Snapshot Lifecycle Research', status='approved')
        app = ApplicationDefense.objects.create(
            user=self.student, nomination=nom, defense_type='concept',
            status='submitted', submitted_at=timezone.now(),
            department=self.head.department,
            research_title='Snapshot Lifecycle Research',
            lead_researcher='Juan Dela Cruz',
            adviser=self.p1, panel_chair=self.p2, panel1=self.p3,
            panel2=self.p4, panel3=self.p5,
            proponents=[{'name': 'Juan Dela Cruz'}, {'name': 'Maria Santos'}, {'name': 'Ana Reyes'}],
        )
        seed_assignments_from_roster(app, nom.faculty_roster, self.head)
        for assignment in app.panel_assignments.filter(is_active=True, response='pending'):
            respond_to_assignment(assignment, assignment.panelist.user, True, signature_consent=True)

        adviser_endorse_application(app, self.p1.user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        endorsement_record = DefenseApprovalRecord.objects.get(
            application=app, action='adviser_endorsed',
        )
        self.assertEqual(self._read_file_field(endorsement_record.signature), marker_a)

        approval, app = record_panel_decision(app, self.p3.user, 'approved', signature_consent=True)
        self.assertEqual(self._read_file_field(approval.signature), marker_a)

        # Updating the profile signatures afterwards must not alter the
        # snapshots already recorded for these approvals.
        self.p1.user.signature.save('markerb.png', ContentFile(marker_b), save=True)
        self.p3.user.signature.save('markerb.png', ContentFile(marker_b), save=True)
        endorsement_record.refresh_from_db()
        approval.refresh_from_db()
        self.assertEqual(self._read_file_field(endorsement_record.signature), marker_a)
        self.assertEqual(self._read_file_field(approval.signature), marker_a)
        stored = PanelApproval.objects.get(pk=approval.pk)
        self.assertEqual(self._read_file_field(stored.signature), marker_a)

    def test_panel_registration_reuses_profile_signature_without_upload(self):
        # p1 fixture user has a profile signature (ensured in base setUp).
        # An approved registration is final, so reopen it for revision before
        # exercising submission without an uploaded file: the profile
        # signature must be copied onto the registration record.
        from .models import PanelRegistration
        PanelRegistration.objects.filter(user=self.p1.user).update(
            status='revision_required', signature=None,
        )
        reg = submit_panel_registration(self.p1.user, {
            'full_name': 'Dr Alice Reyes', 'email': self.p1.user.email,
            'department': self.p1.user.department,
        })
        self.assertEqual(reg.status, 'submitted')
        self.assertTrue(reg.signature)
        self.assertTrue(AuditLog.objects.filter(action='panel_registration.submitted').exists())

    def test_panel_registration_without_any_signature_directs_to_profile(self):
        from .models import UserAccount as _UA
        user = _UA.objects.create_user(
            email='no-sig-panel@example.com', password='pass12345',
            first_name='No', last_name='Sig', account_type='panel',
            is_faculty=True, is_student=False, department=self.head.department,
        )
        with self.assertRaises(WorkflowError) as ctx:
            submit_panel_registration(user, {
                'full_name': 'No Sig', 'email': user.email,
                'department': self.head.department,
            })
        self.assertEqual(ctx.exception.code, 'signature_required')
        self.assertIn('Profile', str(ctx.exception))
