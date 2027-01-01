import json
from datetime import timedelta

from django.utils import timezone
from rest_framework.test import APITestCase

from . import rbac
from .models import ApplicationDefense, AuditLog, Faculty, Notification, PanelAssignment, PendingRegistration, RoleAssignment, UserAccount
from .workflow_services import (
    WorkflowError,
    dean_final_approve_application,
    department_head_recommend_application,
)


class MultiRoleRBACTests(APITestCase):
    def setUp(self):
        self.admin = UserAccount.objects.create_user(
            email='rbac-admin@example.com', password='pass12345',
            first_name='RBAC', last_name='Admin', account_type='admin',
            is_staff=True, is_student=False, is_active=True,
        )
        self.panel_user = UserAccount.objects.create_user(
            email='rbac-panel@example.com', password='pass12345',
            first_name='Rbac', last_name='Panel', account_type='panel',
            is_faculty=True, is_student=False, is_active=True,
            department='Information Technology',
        )
        self.head_user = UserAccount.objects.create_user(
            email='rbac-head@example.com', password='pass12345',
            first_name='Rbac', last_name='Head', account_type='department_head',
            is_department_head=True, is_headdept=True, is_student=False,
            is_active=True, department='Information Technology',
        )
        self.student = UserAccount.objects.create_user(
            email='rbac-student@example.com', password='pass12345',
            first_name='Rbac', last_name='Student', account_type='student',
            is_student=True, is_active=True, department='Information Technology',
        )

    def test_admin_creates_concurrent_faculty_roles_and_session_lists_them(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post('/api/list-users/', {
            'first_name': 'Multi', 'last_name': 'Role',
            'email': 'multi@example.com', 'department': 'Information Technology',
            'roles': [
                {'role': 'panel'},
                {'role': 'department_head'},
                {'role': 'dean'},
            ],
            'password': 'pass12345', 'repassword': 'pass12345',
            'activation_required': False,
        }, format='json')
        payload = json.loads(res.content)
        self.assertEqual(res.status_code, 201, payload)
        created = UserAccount.objects.get(email='multi@example.com')
        self.assertEqual(set(rbac.get_active_roles(created)), {'panel', 'department_head', 'dean'})
        self.assertEqual(created.account_type, 'dean')
        self.assertEqual(set(payload['roles']), {'panel', 'department_head', 'dean'})
        self.assertEqual(len([r for r in payload['role_details'] if r['is_active']]), 3)

        self.client.force_authenticate(created)
        role = self.client.get('/api/user-role/')
        self.assertEqual(role.status_code, 200)
        self.assertEqual(set(role.data['roles']), {'panel', 'department_head', 'dean'})
        for perm in (
            'panel.dashboard', 'department_head.dashboard',
            'dean.final_approve', 'faculty.workspace',
        ):
            self.assertIn(perm, role.data['permissions'])
        self.assertTrue(role.data['is_panel'])
        self.assertTrue(role.data['is_department_head'])
        self.assertTrue(role.data['is_dean'])

    def test_revocation_updates_session_immediately_and_audits(self):
        rbac.set_user_roles(
            self.panel_user,
            [{'role': 'panel'}, {'role': 'department_head'}, {'role': 'dean'}],
            actor=self.admin,
        )
        self.client.force_authenticate(self.admin)
        res = self.client.delete(
            f'/api/list-users/{self.panel_user.userID}/roles/',
            {'role': 'dean', 'reason': 'Temporary dean duty ended.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(set(res.data['roles']), {'panel', 'department_head'})
        self.assertTrue(AuditLog.objects.filter(
            action='role.revoked', target_id=str(self.panel_user.pk),
        ).exists())

        self.client.force_authenticate(self.panel_user)
        role = self.client.get('/api/user-role/').data
        self.assertEqual(set(role['roles']), {'panel', 'department_head'})
        self.assertNotIn('dean.final_approve', role['permissions'])
        self.assertFalse(role['is_dean'])
        self.assertTrue(role['is_department_head'])
        self.assertTrue(role['is_panel'])
        # The remaining explicit roles still grant access.
        self.assertEqual(self.client.get('/api/panel/queue/').status_code, 200)

    def test_expiration_removes_role_from_access_and_audits_once(self):
        rbac.assign_role(
            self.panel_user, 'dean', actor=self.admin,
            expires_at=timezone.now() + timedelta(days=1),
        )
        self.assertIn('dean', rbac.get_active_roles(self.panel_user))
        RoleAssignment.objects.filter(
            user=self.panel_user, role='dean', revoked_at__isnull=True,
        ).update(expires_at=timezone.now() - timedelta(minutes=1))

        self.client.force_authenticate(self.panel_user)
        first = self.client.get('/api/user-role/').data
        second = self.client.get('/api/user-role/').data
        self.assertNotIn('dean', first['roles'])
        self.assertNotIn('dean', second['roles'])
        self.assertIn('panel', first['roles'])
        self.assertEqual(AuditLog.objects.filter(
            action='role.expired', target_id=str(self.panel_user.pk),
        ).count(), 1)
        # Expired role rows remain stored (audited) but inactive.
        row = RoleAssignment.objects.get(user=self.panel_user, role='dean')
        self.assertIsNotNone(row.expired_at)
        self.assertEqual(rbac.expire_due_assignments(), 0)

    def test_role_assignment_authorization_guards(self):
        # Department Head cannot grant or revoke faculty roles through the
        # dedicated role API.
        self.client.force_authenticate(self.head_user)
        res = self.client.post(
            f'/api/list-users/{self.panel_user.userID}/roles/',
            {'role': 'dean'}, format='json',
        )
        self.assertEqual(res.status_code, 403)
        res = self.client.delete(
            f'/api/list-users/{self.panel_user.userID}/roles/',
            {'role': 'panel'}, format='json',
        )
        self.assertEqual(res.status_code, 403)

        # Department Head cannot grant Dean through legacy list-users edit.
        res = self.client.put(
            f'/api/list-users/{self.student.userID}/',
            {'account_type': 'dean'}, format='json',
        )
        self.assertEqual(res.status_code, 403)

        # Student accounts cannot hold faculty roles.
        self.client.force_authenticate(self.admin)
        res = self.client.post(
            f'/api/list-users/{self.student.userID}/roles/',
            {'role': 'panel'}, format='json',
        )
        self.assertEqual(res.status_code, 400)

        # Admins cannot change their own roles.
        res = self.client.put(
            f'/api/list-users/{self.admin.userID}/',
            {'roles': [{'role': 'dean'}]}, format='json',
        )
        self.assertEqual(res.status_code, 403)
        self.assertNotIn('dean', rbac.get_active_roles(self.admin))

    def test_department_monitor_and_adviser_queue_have_independent_scope(self):
        adviser, _ = Faculty.objects.get_or_create(user=self.panel_user, defaults={'name': 'IT Adviser'})
        self.student.registration_adviser = adviser
        self.student.registration_department = 'IT'
        self.student.registration_status = 'submitted'
        self.student.save()
        PendingRegistration.objects.create(
            kind='student', full_name='IT Applicant', email='it-applicant@example.com',
            department='BSIT', adviser=adviser,
        )
        monitor = '/api/registration/student/?scope=department'
        queue = '/api/registration/student/?scope=assigned'
        self.client.force_authenticate(self.panel_user)
        self.assertEqual(self.client.get(monitor).status_code, 403)
        self.client.force_authenticate(self.head_user)
        self.assertEqual(self.client.get(queue).status_code, 403)
        self.assertEqual(self.client.patch('/api/profile/', {'department': 'CS'}, format='json').status_code, 403)
        self.assertEqual(len(self.client.get(monitor).data), 2)
        rbac.set_user_roles(self.head_user, [{'role': 'panel'}, {'role': 'department_head'}], actor=self.admin)
        head_faculty, _ = Faculty.objects.get_or_create(user=self.head_user, defaults={'name': 'IT Head'})
        other = UserAccount.objects.create_user(
            email='cs-student@example.com', password='pass12345', first_name='CS', last_name='Student',
            account_type='student', is_student=True, is_active=True, department='Information Technology',
            registration_department='Computer Science', registration_adviser=head_faculty,
            registration_status='submitted',
        )
        rows = self.client.get(monitor).data
        self.assertEqual({r['name'] for r in rows}, {'Rbac Student', 'IT Applicant'})
        self.assertEqual(set(rows[0]), {'key', 'name', 'status', 'adviser', 'submitted_at'})
        self.assertEqual([r['user_id'] for r in self.client.get(queue).data], [other.pk])
        def approve(student):
            return self.client.post(f'/api/registration/student/{student.pk}/review/',
                                    {'decision': 'approved'}, format='json')
        self.assertEqual(approve(self.student).status_code, 403)
        self.assertEqual(approve(other).status_code, 200)

    def test_workload_only_exposes_aggregate_current_assignments_to_heads(self):
        url = '/api/faculty/workload/'
        self.client.force_authenticate(self.panel_user)
        self.assertEqual(self.client.get(url).status_code, 403)
        faculty, _ = Faculty.objects.get_or_create(user=self.panel_user, defaults={'name': 'IT Faculty'})
        app = ApplicationDefense.objects.create(
            user=self.student, department='Computer Science', research_title='Private research',
            status='panel_review', current_attempt=2, adviser=faculty,
        )
        PanelAssignment.objects.create(application=app, panelist=faculty, attempt=2, position='adviser')
        other = ApplicationDefense.objects.create(user=self.student, status='submitted', current_attempt=2)
        PanelAssignment.objects.create(application=other, panelist=faculty, attempt=1, position='panel_chair')
        self.client.force_authenticate(self.head_user)
        result = self.client.get(url)
        self.assertEqual(result.status_code, 200)
        row = next(r for r in result.data if r['id'] == faculty.pk)
        self.assertEqual(set(row), {'id', 'name', 'department', 'adviser', 'chair', 'member'})
        self.assertEqual((row['adviser'], row['chair'], row['member']), (0, 0, 0))
        self.assertNotIn('Private research', str(result.data))
        groups = f'{url}{faculty.pk}/'
        self.assertEqual(self.client.get(groups).data['count'], 0)
        self.assertEqual(self.client.get(f'{groups}{app.pk}/').status_code, 404)
        app.department = 'IT'
        app.save()
        page = self.client.get(groups).data
        self.assertEqual(page['count'], 1)
        self.assertEqual(page['faculty']['email'], self.panel_user.email)
        self.assertEqual(self.client.get(groups, {'role': 'chair'}).data['count'], 0)
        self.assertEqual(self.client.get(groups, {'role': 'member'}).data['count'], 0)
        detail = self.client.get(f'{groups}{app.pk}/').data['detail']
        self.assertFalse(detail['can_edit_names'])
        self.assertEqual(detail['research']['research_title'], 'Private research')
        self.assertNotIn('documents', detail)
        self.assertEqual(self.client.patch(f'{groups}{app.pk}/', {}).status_code, 405)
        app.defense_type = 'final'
        app.status = 'approved'
        app.save()
        self.assertEqual(self.client.get(groups).data['count'], 0)
        self.assertEqual(self.client.get(groups, {'tab': 'completed'}).data['count'], 1)

    def test_directory_filters_active_panel_duties_before_pagination(self):
        faculty, _ = Faculty.objects.get_or_create(user=self.panel_user, defaults={'name': 'IT Faculty'})
        for position in ('panel_chair', 'panel1', 'panel2'):
            app = ApplicationDefense.objects.create(user=self.student, department='IT',
                                                    research_title=position, status='submitted')
            PanelAssignment.objects.create(application=app, panelist=faculty, attempt=1, position=position)
        self.client.force_authenticate(self.head_user)
        url = f'/api/faculty/workload/{faculty.pk}/'
        chair = self.client.get(url, {'role': 'chair'}).data
        self.assertEqual([row['research_title'] for row in chair['results']], ['panel_chair'])
        members = self.client.get(url, {'role': 'member', 'page_size': 1}).data
        self.assertEqual(members['count'], 2)
        self.assertEqual(members['faculty']['chair'], 1)
        self.assertEqual(members['faculty']['member'], 2)

    def test_directory_limits_faculty_and_drilldowns_by_role(self):
        url = '/api/faculty/workload/'
        self.panel_user.department = 'Computer Science'
        self.panel_user.save()
        faculty, _ = Faculty.objects.get_or_create(user=self.panel_user, defaults={'name': 'CS Panel'})
        app = ApplicationDefense.objects.create(user=self.student, department='Computer Science',
                                                status='submitted', adviser=faculty)
        self.client.force_authenticate(self.head_user)
        self.assertFalse(self.client.get(url).data)
        self.assertEqual(self.client.get(f'{url}{faculty.pk}/').status_code, 404)
        self.assertEqual(self.client.get(f'{url}{faculty.pk}/{app.pk}/').status_code, 404)
        rbac.assign_role(self.head_user, 'dean')
        self.assertIn(faculty.pk, [r['id'] for r in self.client.get(url).data])
        self.assertEqual(self.client.get(f'{url}{faculty.pk}/').data['count'], 1)
        self.assertEqual(self.client.get(f'{url}{faculty.pk}/{app.pk}/').status_code, 200)
        self.client.force_authenticate(self.panel_user)
        self.assertEqual(self.client.get(f'{url}{faculty.pk}/').status_code, 403)

    def test_reminder_checks_department_attempt_age_and_recipient(self):
        faculty, _ = Faculty.objects.get_or_create(user=self.panel_user, defaults={'name': 'Adviser'})
        app = ApplicationDefense.objects.create(
            user=self.student, adviser=faculty, defense_type='proposal', status='submitted',
            department='Computer Science', submitted_at=timezone.now(),
        )
        url = f'/api/applications/{app.pk}/remind-adviser/'
        self.client.force_authenticate(self.head_user)
        self.assertEqual(self.client.post(url, {'attempt': 1}).status_code, 403)
        app.department = 'IT'
        app.save()
        self.assertEqual(self.client.post(url, {'attempt': 1}).status_code, 409)
        app.submitted_at = timezone.now() - timedelta(days=8)
        app.save()
        self.assertEqual(self.client.post(url, {'attempt': 2}).status_code, 409)
        self.assertEqual(self.client.post(url, {'attempt': 1}).status_code, 200)
        self.assertEqual(self.client.post(url, {'attempt': 1}).status_code, 409)
        self.assertEqual(Notification.objects.get(category='adviser_reminder').recipient, self.panel_user)
        self.assertTrue(AuditLog.objects.filter(action='application.adviser_reminder').exists())
        app.refresh_from_db()
        self.assertEqual(app.status, 'submitted')

    def test_overlapping_roles_cannot_self_approve(self):
        actor = UserAccount.objects.create_user(
            email='overlap@example.com', password='pass12345',
            first_name='Over', last_name='Lap', account_type='dean',
            is_dean=True, is_student=False, is_active=True,
            department='Information Technology',
        )
        rbac.set_user_roles(
            actor,
            [{'role': 'panel'}, {'role': 'department_head'}, {'role': 'dean'}],
            actor=self.admin,
        )
        app = ApplicationDefense.objects.create(
            user=self.student, defense_type='concept', status='recommended',
            research_title='Overlap Guard Research',
            department='Information Technology', lead_researcher='Student',
            dh_recommended_at=timezone.now(), dh_recommended_by=actor,
        )
        with self.assertRaises(WorkflowError) as ctx:
            dean_final_approve_application(app, actor, approved=True, comments='ok', signature_consent=True)
        self.assertEqual(ctx.exception.code, 'forbidden')

        app2 = ApplicationDefense.objects.create(
            user=self.student, defense_type='proposal', status='panel_review',
            research_title='Overlap Recommendation Guard',
            department='Information Technology', lead_researcher='Student',
            panel_review_completed_at=timezone.now(),
            adviser_endorsed_by=actor,
        )
        with self.assertRaises(WorkflowError) as ctx:
            department_head_recommend_application(app2, actor, approved=True, comments='ok', signature_consent=True)
        self.assertEqual(ctx.exception.code, 'forbidden')
