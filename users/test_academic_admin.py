"""Focused tests for the five-role account model and academic administration."""
from types import SimpleNamespace

from django.core import mail
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from .models import (
    ApplicationDefense, Department, DepartmentalClearance, Faculty, GradingRubric,
    Manuscript, MentorshipRequest, PanelAssignment, PanelScore, RevisionItem,
    UserAccount,
)
from .services import get_account_type, normalize_account_type
from .test_workflow import WorkflowTestBase, _body
from .tests import RepositoryTestsBase, _make_pdf


class RoleNormalizationTests(SimpleTestCase):
    def test_legacy_aliases_map_to_canonical_five_roles(self):
        expected = {
            'student': 'student',
            'user': 'student',
            'panel': 'panel',
            'faculty': 'panel',
            'panelist': 'panel',
            'adviser': 'panel',
            'department_head': 'department_head',
            'headdept': 'department_head',
            'admin': 'admin',
            # Former Superadmin role consolidated into Admin.
            'superadmin': 'admin',
        }
        for value, role in expected.items():
            with self.subTest(value=value):
                self.assertEqual(normalize_account_type(value), role)
        self.assertEqual(normalize_account_type('unknown'), '')

    def test_explicit_role_wins_over_stale_legacy_flags(self):
        user = SimpleNamespace(
            is_authenticated=True, account_type='student', is_superuser=False,
            is_staff=False, is_department_head=False, is_headdept=False,
            is_faculty=True,
        )
        self.assertEqual(get_account_type(user), 'panel')

        user.is_faculty = False
        self.assertEqual(get_account_type(user), 'student')

        user.account_type = 'panel'
        user.is_staff = True
        self.assertEqual(get_account_type(user), 'panel')


class AccountAdministrationTests(WorkflowTestBase):
    def _create_account(self, actor, payload):
        self.client.force_authenticate(user=actor)
        return self.client.post('/api/list-users/', payload, format='json')

    @staticmethod
    def _password_payload(email, account_type='student', department='Information Technology'):
        return {
            'first_name': 'New', 'last_name': 'Account', 'email': email,
            'password': 'pass12345', 'repassword': 'pass12345',
            'account_type': account_type, 'department': department,
            'activation_required': False,
        }

    def test_admin_can_create_accounts_student_cannot(self):
        # Consolidated Admin manages accounts (system administration only;
        # this grants no academic approval authority).
        response = self._create_account(
            self.admin, self._password_payload('admin-created@example.com')
        )
        self.assertEqual(response.status_code, 201, _body(response))

        response = self._create_account(
            self.student, self._password_payload('student-created@example.com')
        )
        self.assertEqual(response.status_code, 403, _body(response))

    def test_superadmin_creates_assignable_roles(self):
        for index, role in enumerate(
            ('student', 'panel', 'department_head', 'admin')
        ):
            response = self._create_account(
                self.root,
                self._password_payload(f'role-{index}@example.com', role),
            )
            self.assertEqual(response.status_code, 201, _body(response))
            body = _body(response)
            self.assertEqual(body['account_type'], role)
            self.assertEqual(body['role'], role)

        blocked = self._create_account(
            self.root,
            self._password_payload('role-superadmin@example.com', 'superadmin'),
        )
        self.assertEqual(blocked.status_code, 403, _body(blocked))

    def test_department_head_creation_is_scoped_to_student_and_panel(self):
        scoped = self._create_account(
            self.head, self._password_payload('head-student@example.com', 'student')
        )
        self.assertEqual(scoped.status_code, 201, _body(scoped))
        self.assertEqual(_body(scoped)['department'], self.head.department)

        panel = self._create_account(
            self.head, self._password_payload('head-panel@example.com', 'panel')
        )
        self.assertEqual(panel.status_code, 201, _body(panel))

        elevated = self._create_account(
            self.head, self._password_payload('head-admin@example.com', 'admin')
        )
        self.assertEqual(elevated.status_code, 403, _body(elevated))

        outside = self._create_account(
            self.head,
            self._password_payload('outside@example.com', 'student', 'Computer Science'),
        )
        self.assertEqual(outside.status_code, 403, _body(outside))

    def test_panel_account_is_added_to_nomination_roster(self):
        response = self._create_account(
            self.root,
            self._password_payload('panel-roster@example.com', 'panel', 'BSIT'),
        )
        self.assertEqual(response.status_code, 201, _body(response))

        faculty = Faculty.objects.get(user__email='panel-roster@example.com')
        self.assertEqual(faculty.name, 'New Account')
        self.assertEqual(faculty.department, 'BSIT')

        self.client.force_authenticate(user=self.root)
        roster = _body(self.client.get('/api/faculty/'))
        self.assertIn('New Account', [entry['name'] for entry in roster])

    def test_role_change_to_panel_adds_roster_record(self):
        created = self._create_account(
            self.root,
            self._password_payload('promote-panel@example.com', 'student'),
        )
        self.assertEqual(created.status_code, 201, _body(created))
        userID = _body(created)['userID']
        self.assertFalse(Faculty.objects.filter(user__email='promote-panel@example.com').exists())

        updated = self.client.put(
            f'/api/list-users/{userID}/', {'account_type': 'panel'}, format='json'
        )
        self.assertEqual(updated.status_code, 200, _body(updated))
        self.assertTrue(Faculty.objects.filter(user__email='promote-panel@example.com').exists())

    def test_superadmin_can_delete_accounts_but_not_itself(self):
        created = self._create_account(
            self.root,
            self._password_payload('delete-me@example.com', 'student'),
        )
        self.assertEqual(created.status_code, 201, _body(created))
        userID = _body(created)['userID']

        self.client.force_authenticate(user=self.root)
        deleted = self.client.delete(f'/api/list-users/{userID}/')
        self.assertEqual(deleted.status_code, 200, _body(deleted))
        self.assertFalse(UserAccount.objects.filter(userID=userID).exists())

        self_delete = self.client.delete(f'/api/list-users/{self.root.userID}/')
        self.assertEqual(self_delete.status_code, 400, _body(self_delete))

    def test_bulk_delete_removes_many_accounts_in_one_request(self):
        user_ids = []
        for index in range(3):
            created = self._create_account(
                self.root,
                self._password_payload(f'bulk-{index}@example.com', 'student'),
            )
            self.assertEqual(created.status_code, 201, _body(created))
            user_ids.append(_body(created)['userID'])

        response = self.client.post('/api/accounts/bulk-delete/', {
            'userIDs': user_ids + [self.root.userID, 'not-an-id'],
        }, format='json')
        self.assertEqual(response.status_code, 200, _body(response))
        payload = _body(response)
        self.assertEqual(payload['counts']['deleted'], 3)
        self.assertEqual(payload['counts']['skipped'], 2)
        self.assertFalse(UserAccount.objects.filter(userID__in=user_ids).exists())
        self.assertTrue(UserAccount.objects.filter(userID=self.root.userID).exists())

    def test_superadmin_role_cannot_be_granted_through_update(self):
        created = self._create_account(
            self.root,
            self._password_payload('promote-owner@example.com', 'student'),
        )
        self.assertEqual(created.status_code, 201, _body(created))
        userID = _body(created)['userID']

        elevated = self.client.put(
            f'/api/list-users/{userID}/', {'account_type': 'superadmin'}, format='json'
        )
        self.assertEqual(elevated.status_code, 403, _body(elevated))
        self.assertFalse(UserAccount.objects.get(userID=userID).is_superuser)

        flag_elevated = self.client.put(
            f'/api/list-users/{userID}/', {'is_superuser': True}, format='json'
        )
        self.assertEqual(flag_elevated.status_code, 403, _body(flag_elevated))

    def test_role_and_department_filters_use_canonical_values(self):
        legacy_panel = UserAccount.objects.create_user(
            email='legacy-panel@example.com', password='pass12345',
            first_name='Legacy', last_name='Panel',
            account_type='student', is_faculty=True, is_student=False,
            department='BSIT',
        )
        # Canonical resolution: default-student stored type + faculty flag.
        self.assertEqual(get_account_type(legacy_panel), 'panel')
        self.client.force_authenticate(user=self.root)

        def emails(url):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, _body(response))
            return [entry['email'] for entry in _body(response)]

        self.assertIn('legacy-panel@example.com', emails('/api/list-users/?role=panel'))
        self.assertNotIn('legacy-panel@example.com', emails('/api/list-users/?role=student'))
        # Department filter matches canonical names and legacy codes alike.
        self.assertIn(
            'legacy-panel@example.com',
            emails('/api/list-users/?department=Information%20Technology'),
        )
        self.assertIn('legacy-panel@example.com', emails('/api/list-users/?department=BSIT'))
        self.assertNotIn(
            'legacy-panel@example.com',
            emails('/api/list-users/?department=Computer%20Science'),
        )
        # Case-insensitive partial search by email and by name.
        self.assertIn('legacy-panel@example.com', emails('/api/list-users/?search=LEGACY-PANEL'))
        self.assertIn('legacy-panel@example.com', emails('/api/list-users/?search=legacy'))
        # Status filter uses activation state.
        self.assertIn('legacy-panel@example.com', emails('/api/list-users/?status=active'))
        self.assertNotIn('legacy-panel@example.com', emails('/api/list-users/?status=inactive'))
        # Registration state is exposed separately from activation status.
        entry = next(
            item for item in _body(self.client.get('/api/list-users/?search=legacy-panel'))
            if item['email'] == 'legacy-panel@example.com'
        )
        self.assertTrue(entry['is_active'])
        self.assertEqual(entry['registration_status'], 'draft')
        self.assertFalse(entry['registration_legacy_exempt'])

    def test_admin_cannot_change_own_role_or_deactivate_self(self):
        self.client.force_authenticate(user=self.root)
        demote = self.client.put(
            f'/api/list-users/{self.root.userID}/',
            {'account_type': 'student'}, format='json',
        )
        self.assertEqual(demote.status_code, 403, _body(demote))
        deactivate = self.client.put(
            f'/api/list-users/{self.root.userID}/',
            {'is_active': False}, format='json',
        )
        self.assertEqual(deactivate.status_code, 403, _body(deactivate))
        # Basic profile edits to oneself remain allowed.
        rename = self.client.put(
            f'/api/list-users/{self.root.userID}/',
            {'first_name': 'Rooty'}, format='json',
        )
        self.assertEqual(rename.status_code, 200, _body(rename))
        self.root.refresh_from_db()
        self.assertEqual(self.root.first_name, 'Rooty')
        self.assertTrue(self.root.is_active)
        self.assertEqual(get_account_type(self.root), 'admin')

    def test_admin_can_deactivate_and_reactivate_other_account(self):
        created = self._create_account(
            self.root,
            self._password_payload('toggle-active@example.com', 'student'),
        )
        self.assertEqual(created.status_code, 201, _body(created))
        userID = _body(created)['userID']
        self.client.force_authenticate(user=self.root)
        off = self.client.put(
            f'/api/list-users/{userID}/', {'is_active': False}, format='json',
        )
        self.assertEqual(off.status_code, 200, _body(off))
        self.assertFalse(_body(off)['is_active'])
        on = self.client.put(
            f'/api/list-users/{userID}/', {'is_active': True}, format='json',
        )
        self.assertEqual(on.status_code, 200, _body(on))
        self.assertTrue(_body(on)['is_active'])

    def test_department_assignment_validated_against_records_when_present(self):
        Department.objects.create(name='Information Technology', code='')
        # Legacy code BSIT canonical-matches the existing record.
        created = self._create_account(
            self.root,
            self._password_payload('dept-valid@example.com', 'student', 'BSIT'),
        )
        self.assertEqual(created.status_code, 201, _body(created))
        userID = _body(created)['userID']
        bad_create = self._create_account(
            self.root,
            self._password_payload('dept-invalid@example.com', 'student', 'No Such Department'),
        )
        self.assertEqual(bad_create.status_code, 400, _body(bad_create))
        self.client.force_authenticate(user=self.root)
        bad_update = self.client.put(
            f'/api/list-users/{userID}/',
            {'department': 'No Such Department'}, format='json',
        )
        self.assertEqual(bad_update.status_code, 400, _body(bad_update))
        good_update = self.client.put(
            f'/api/list-users/{userID}/',
            {'department': 'Information Technology'}, format='json',
        )
        self.assertEqual(good_update.status_code, 200, _body(good_update))

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_password_and_activation_email_can_be_used_together(self):
        payload = self._password_payload('password-and-activation@example.com')
        payload['activation_required'] = True
        mail.outbox = []

        response = self._create_account(self.root, payload)
        self.assertEqual(response.status_code, 201, _body(response))

        user = UserAccount.objects.get(email='password-and-activation@example.com')
        self.assertTrue(user.check_password('pass12345'))
        self.assertFalse(user.is_active)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_resend_activation_is_superadmin_only_and_audited(self):
        inactive = UserAccount.objects.create_user(
            email='awaiting@example.com', password='pass12345',
            first_name='Awaiting', last_name='User', is_active=False,
            account_type='student',
        )

        self.client.force_authenticate(user=self.student)
        denied = self.client.post(f'/api/list-users/{inactive.userID}/send-activation/', {}, format='json')
        self.assertEqual(denied.status_code, 403, _body(denied))

        mail.outbox = []
        self.client.force_authenticate(user=self.root)
        allowed = self.client.post(f'/api/list-users/{inactive.userID}/send-activation/', {}, format='json')
        self.assertEqual(allowed.status_code, 200, _body(allowed))
        self.assertEqual(len(mail.outbox), 1)

        logs = _body(self.client.get(f'/api/audit-logs/?target_id={inactive.userID}'))
        self.assertTrue(any(log['action'] == 'user.activation_resent' for log in logs))

    def test_template_and_import_preview_commit_and_retry(self):
        self.client.force_authenticate(user=self.student)
        denied = self.client.get('/api/account-template/')
        self.assertEqual(denied.status_code, 403)

        self.client.force_authenticate(user=self.root)
        template = self.client.get('/api/account-template/')
        self.assertEqual(template.status_code, 200)
        self.assertIn(b'first_name', template.content)
        self.assertIn(b'account_type', template.content)

        rows = [
            {
                '_row': 2, 'first_name': 'Valid', 'last_name': 'Student',
                'email': 'import-valid@example.com', 'password': 'pass12345',
                'account_type': 'student', 'department': 'BSIT',
                'program_scope': [], 'is_active': True, 'activation_required': False,
            },
            {
                '_row': 3, 'first_name': '', 'last_name': 'Invalid',
                'email': 'not-an-email', 'password': '',
                'account_type': 'student', 'department': 'BSIT',
                'program_scope': [], 'is_active': True, 'activation_required': True,
            },
        ]
        preview = self.client.post(
            '/api/accounts/import/', {'action': 'preview', 'rows': rows}, format='json'
        )
        self.assertEqual(preview.status_code, 200, _body(preview))
        payload = _body(preview)
        self.assertEqual(payload['summary']['total'], 2)
        self.assertEqual(payload['summary']['valid'], 1)
        self.assertEqual(payload['summary']['invalid'], 1)

        committed = self.client.post(
            '/api/accounts/import/', {'action': 'commit', 'rows': payload['rows']},
            format='json',
        )
        self.assertEqual(committed.status_code, 200, _body(committed))
        result = _body(committed)
        self.assertEqual(result['summary']['created'], 1)
        self.assertEqual(result['summary']['failed'], 1)
        self.assertTrue(UserAccount.objects.filter(email='import-valid@example.com').exists())

        failed = [row for row in result['rows'] if row['status'] in ('invalid', 'failed')][0]
        failed.update({
            'first_name': 'Retried', 'last_name': 'Student',
            'email': 'import-retry@example.com', 'password': 'pass12345',
            'activation_required': False,
        })
        retry = self.client.post(
            '/api/accounts/import/', {'action': 'commit', 'rows': [failed]}, format='json'
        )
        self.assertEqual(retry.status_code, 200, _body(retry))
        self.assertEqual(_body(retry)['summary']['created'], 1)
        self.assertTrue(UserAccount.objects.filter(email='import-retry@example.com').exists())
        self.assertFalse(UserAccount.objects.filter(email='not-an-email').exists())

    def test_import_cannot_create_superadmin(self):
        self.client.force_authenticate(user=self.root)
        preview = self.client.post('/api/accounts/import/', {
            'action': 'preview',
            'rows': [{
                '_row': 2, 'first_name': 'New', 'last_name': 'Owner',
                'email': 'import-owner@example.com', 'password': 'pass12345',
                'account_type': 'superadmin', 'department': 'BSIT',
                'program_scope': [], 'is_active': True, 'activation_required': False,
            }],
        }, format='json')
        self.assertEqual(preview.status_code, 200, _body(preview))
        payload = _body(preview)
        self.assertEqual(payload['summary']['valid'], 0)
        self.assertEqual(payload['summary']['invalid'], 1)
        self.assertFalse(UserAccount.objects.filter(email='import-owner@example.com').exists())

    def test_imported_panel_account_is_added_to_nomination_roster(self):
        self.client.force_authenticate(user=self.root)
        preview = self.client.post('/api/accounts/import/', {
            'action': 'preview',
            'rows': [{
                '_row': 2, 'first_name': 'Imported', 'last_name': 'Panel',
                'email': 'import-panel@example.com', 'password': 'pass12345',
                'account_type': 'panel', 'department': 'BSIT',
                'program_scope': [], 'is_active': True, 'activation_required': False,
            }],
        }, format='json')
        self.assertEqual(preview.status_code, 200, _body(preview))

        committed = self.client.post('/api/accounts/import/', {
            'action': 'commit', 'rows': _body(preview)['rows'],
        }, format='json')
        self.assertEqual(committed.status_code, 200, _body(committed))
        self.assertEqual(_body(committed)['summary']['created'], 1)
        faculty = Faculty.objects.get(user__email='import-panel@example.com')
        self.assertEqual(faculty.name, 'Imported Panel')
        self.assertEqual(faculty.department, 'BSIT')


class AcademicWorkflowTests(WorkflowTestBase):
    def _assign(self, app, *faculty_positions):
        for faculty, position in faculty_positions:
            PanelAssignment.objects.create(
                application=app, panelist=faculty, position=position,
                attempt=app.current_attempt, response='accepted', assigned_by=self.head,
            )

    def test_mentorship_request_response_is_role_scoped(self):
        self.client.force_authenticate(user=self.admin)
        denied = self.client.post(
            '/api/mentorship/requests/',
            {'faculty_id': self.p1.facultyID, 'research_title': 'Mentorship Research'},
            format='json',
        )
        self.assertEqual(denied.status_code, 403, _body(denied))

        self.client.force_authenticate(user=self.student)
        created = self.client.post(
            '/api/mentorship/requests/',
            {
                'faculty_id': self.p1.facultyID,
                'research_title': 'Mentorship Research',
                'message': 'Please advise our group.',
            },
            format='json',
        )
        self.assertEqual(created.status_code, 201, _body(created))
        request_id = _body(created)['request_id']
        self.assertTrue(MentorshipRequest.objects.filter(requestID=request_id).exists())

        self.client.force_authenticate(user=self.p2.user)
        wrong_panelist = self.client.post(
            f'/api/mentorship/requests/{request_id}/respond/',
            {'decision': 'accept'}, format='json',
        )
        self.assertEqual(wrong_panelist.status_code, 403, _body(wrong_panelist))

        self.client.force_authenticate(user=self.p1.user)
        accepted = self.client.post(
            f'/api/mentorship/requests/{request_id}/respond/',
            {'decision': 'accept', 'note': 'Happy to advise.'}, format='json',
        )
        self.assertEqual(accepted.status_code, 200, _body(accepted))
        self.assertEqual(_body(accepted)['status'], 'accepted')

    def test_endorsement_is_required_before_scheduling(self):
        app = self.make_app('final', title='Endorsement Gate Research', status='submitted', pre_endorsed=False)
        app.endorsements.all().delete()
        app.adviser = self.p1
        app.save(update_fields=['adviser'])
        self._assign(
            app, (self.p1, 'adviser'), (self.p2, 'panel_chair'), (self.p3, 'panel1')
        )

        self.client.force_authenticate(user=self.head)
        blocked = self.client.post(
            f'/api/applications/{app.applicationID}/schedule/',
            {
                'date': '2026-12-02', 'start_time': '09:00', 'end_time': '10:30',
                'venue_or_link': 'Room 201',
            },
            format='json',
        )
        self.assertEqual(blocked.status_code, 403)

        self.client.force_authenticate(user=self.p2.user)
        wrong_adviser = self.client.post(
            f'/api/academic/applications/{app.applicationID}/endorsement/',
            {'endorsed': True}, format='json',
        )
        self.assertEqual(wrong_adviser.status_code, 403, _body(wrong_adviser))

        self.client.force_authenticate(user=self.p1.user)
        endorsed = self.client.post(
            f'/api/academic/applications/{app.applicationID}/endorsement/',
            {'endorsed': True, 'date': '2026-12-02', 'start_time': '09:00', 'end_time': '10:30', 'venue': 'Room 201'}, format='json',
        )
        self.assertEqual(endorsed.status_code, 200, _body(endorsed))

        self.client.force_authenticate(user=self.head)
        allowed = self.client.post(
            f'/api/applications/{app.applicationID}/schedule/',
            {
                'date': '2026-12-02', 'start_time': '09:00', 'end_time': '10:30',
                'venue_or_link': 'Room 201',
            },
            format='json',
        )
        self.assertEqual(allowed.status_code, 403, _body(allowed))

    def test_revision_verification_and_retired_clearance_endpoint(self):
        app = self.make_app('final', title='Clearance Gate Research', status='approved')
        self._assign(app, (self.p1, 'adviser'), (self.p2, 'panel_chair'))
        item = RevisionItem.objects.create(
            application=app, requirement='Clarify the methodology chapter.'
        )

        self.client.force_authenticate(user=self.p1.user)
        detail = _body(self.client.get(f'/api/panel/students/{app.pk}/'))
        self.assertTrue(detail['defense_history'][0]['has_revisions'])
        self.assertFalse(detail['defense_history'][0]['can_score'])
        early_verify = self.client.post(
            f'/api/academic/applications/{app.applicationID}/revisions/{item.itemID}/verify/',
            {'note': 'Looks fine.'}, format='json',
        )
        self.assertEqual(early_verify.status_code, 409, _body(early_verify))

        self.client.force_authenticate(user=self.student)
        addressed = self.client.post(
            f'/api/academic/applications/{app.applicationID}/revisions/{item.itemID}/addressed/',
            {'note': 'Updated section 3.'}, format='json',
        )
        self.assertEqual(addressed.status_code, 200, _body(addressed))

        self.client.force_authenticate(user=self.p1.user)
        verified = self.client.post(
            f'/api/academic/applications/{app.applicationID}/revisions/{item.itemID}/verify/',
            {'note': 'Confirmed.'}, format='json',
        )
        self.assertEqual(verified.status_code, 200, _body(verified))

        self.client.force_authenticate(user=self.head)
        clearance = self.client.post(
            f'/api/academic/applications/{app.applicationID}/clearance/',
            {'final_grade': 'Passed', 'notes': 'All requirements satisfied.'},
            format='json',
        )
        self.assertEqual(clearance.status_code, 404)
        self.assertFalse(DepartmentalClearance.objects.filter(application=app).exists())

    def test_rubric_scores_are_validated_and_scoped_to_assigned_panelists(self):
        app = self.make_app('final', title='Rubric Research', status='approved')
        self._assign(app, (self.p2, 'panel_chair'))

        self.client.force_authenticate(user=self.root)
        created = self.client.post(
            '/api/academic/rubrics/',
            {
                'name': 'CITC Defense Rubric', 'version': '1.0',
                'criteria': [
                    {'name': 'Methodology', 'max_score': 50},
                    {'name': 'Contribution', 'max_score': 50},
                ],
            },
            format='json',
        )
        self.assertEqual(created.status_code, 201, _body(created))
        rubric = _body(created)
        criterion = rubric['criteria'][0]

        self.client.force_authenticate(user=self.p1.user)
        unassigned = self.client.post(
            f'/api/academic/applications/{app.applicationID}/scores/',
            {
                'rubric_id': rubric['rubric_id'],
                'scores': [{'criterion_id': criterion['criterion_id'], 'score': 40}],
            },
            format='json',
        )
        self.assertEqual(unassigned.status_code, 403, _body(unassigned))

        self.client.force_authenticate(user=self.p2.user)
        out_of_range = self.client.post(
            f'/api/academic/applications/{app.applicationID}/scores/',
            {
                'rubric_id': rubric['rubric_id'],
                'scores': [{'criterion_id': criterion['criterion_id'], 'score': 60}],
            },
            format='json',
        )
        self.assertEqual(out_of_range.status_code, 400, _body(out_of_range))

        valid = self.client.post(
            f'/api/academic/applications/{app.applicationID}/scores/',
            {
                'rubric_id': rubric['rubric_id'],
                'scores': [{'criterion_id': criterion['criterion_id'], 'score': 42}],
            },
            format='json',
        )
        self.assertEqual(valid.status_code, 200, _body(valid))
        self.assertTrue(PanelScore.objects.filter(application=app, score=42).exists())
        detail = _body(self.client.get(f'/api/panel/students/{app.pk}/'))
        record = detail['defense_history'][0]
        self.assertTrue(record['can_score'])
        self.assertTrue(record['has_scores'])
        self.assertFalse(record['has_revisions'])
        self.assertEqual(GradingRubric.objects.filter(name='CITC Defense Rubric').count(), 1)


class PublicationApprovalTests(RepositoryTestsBase):
    def test_publication_requires_approval_and_verified_revisions_without_clearance(self):
        manuscript = Manuscript.objects.create(
            user=self.student, application=self.defense,
            title='Rkive Research System', pdf=_make_pdf(), status='pending',
        )

        self.defense.status = 'recommended'
        self.defense.save(update_fields=['status'])
        blocked = self._approve(manuscript, actor=self.admin)
        self.assertEqual(blocked.status_code, 409, _body(blocked))
        self.defense.status = 'approved'
        self.defense.save(update_fields=['status'])
        item = RevisionItem.objects.create(application=self.defense, requirement='Update abstract')
        blocked = self._approve(manuscript, actor=self.admin)
        self.assertEqual(blocked.status_code, 409, _body(blocked))
        self.assertIn('revision', _body(blocked)['error'].lower())
        item.panel_verified = True
        item.save(update_fields=['panel_verified'])
        approved = self._approve(manuscript, actor=self.admin)
        self.assertEqual(approved.status_code, 200, _body(approved))
        manuscript.refresh_from_db()
        self.assertEqual(manuscript.status, 'approved')
