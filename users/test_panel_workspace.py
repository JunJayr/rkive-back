"""Panel workspace APIs: assigned students, assignments, evaluations.

Covers server-side pagination/search/filter/sort, panel-member scoping
(only the assigned Adviser / accepted panelists see a record), student
detail authorization, schedule filters, and notification pagination.
"""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .models import (
    ApplicationDefense, DefenseSchedule, Department, Notification,
    PanelApproval, PanelAssignment, StudentProponent, UserAccount,
)
from .services import ensure_faculty_profile

DEPT = 'Information Technology'
DEPT2 = 'Computer Science'


def body(res):
    try:
        return res.json()
    except Exception:
        return getattr(res, 'content', b'').decode('utf-8', 'replace')


class PanelWorkspaceTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        Department.objects.create(name=DEPT, code='BSIT')
        Department.objects.create(name=DEPT2, code='BSCS')
        today = timezone.localdate()

        def panel_user(email, first, last, department=DEPT):
            user = UserAccount.objects.create_user(
                email=email, password='pass12345', first_name=first, last_name=last,
                account_type='panel', is_faculty=True, department=department, is_active=True,
            )
            return user, ensure_faculty_profile(user)

        self.adviser_user, self.adviser = panel_user('adv@example.com', 'Ad', 'Viser')
        self.adviser2_user, self.adviser2 = panel_user('adv2@example.com', 'Ad', 'Two', DEPT2)
        self.p1_user, self.p1 = panel_user('p1@example.com', 'P', 'One')
        self.p2_user, self.p2 = panel_user('p2@example.com', 'P', 'Two')
        self.outsider_user, self.outsider = panel_user('out@example.com', 'Out', 'Sider')
        self.dh = UserAccount.objects.create_user(
            email='dh@example.com', password='pass12345', first_name='Dept', last_name='Head',
            account_type='department_head', is_department_head=True, department=DEPT, is_active=True,
        )

        self.student = UserAccount.objects.create_user(
            email='student@example.com', password='pass12345', first_name='Stu', last_name='Dent',
            account_type='student', is_student=True, department=DEPT,
            registration_status='approved', registration_department=DEPT,
            registration_adviser=self.adviser, is_active=True,
        )
        self.student2 = UserAccount.objects.create_user(
            email='student2@example.com', password='pass12345', first_name='Bea', last_name='Tap',
            account_type='student', is_student=True, department=DEPT2,
            registration_status='approved', registration_department=DEPT2,
            registration_adviser=self.adviser2, is_active=True,
        )
        StudentProponent.objects.create(
            student=self.student, name='Stu Dent', email='student@example.com',
            student_number='2024-001', is_lead=True, order=0,
        )

        now = timezone.now()
        self.app1 = ApplicationDefense.objects.create(
            user=self.student, adviser=self.adviser, defense_type='concept',
            research_title='Alpha Study', lead_researcher='Stu Dent', department=DEPT,
            status='panel_review', current_attempt=1, submitted_at=now,
            proponents=[{'name': 'Stu Dent', 'email': 'student@example.com'}, {'name': 'Peer One'}],
        )
        self.app2 = ApplicationDefense.objects.create(
            user=self.student2, adviser=self.adviser2, defense_type='proposal',
            research_title='Beta Study', lead_researcher='Bea Tap', department=DEPT2,
            status='panel_review', current_attempt=1, submitted_at=now,
            proponents=[{'name': 'Bea Tap', 'email': 'student2@example.com'}],
        )
        self.app3 = ApplicationDefense.objects.create(
            user=self.student2, adviser=self.adviser2, defense_type='final',
            research_title='Gamma Study', lead_researcher='Bea Tap', department=DEPT2,
            status='submitted', current_attempt=1, submitted_at=now,
            proponents=[{'name': 'Bea Tap', 'email': 'student2@example.com'}],
        )

        def assign(app, faculty, position, response):
            return PanelAssignment.objects.create(
                application=app, panelist=faculty, position=position, attempt=1,
                response=response, is_active=True, assigned_by=self.dh,
            )

        assign(self.app1, self.adviser, 'adviser', 'accepted')
        assign(self.app1, self.p1, 'panel1', 'accepted')
        assign(self.app1, self.p2, 'panel2', 'pending')  # invitation not yet accepted
        assign(self.app2, self.adviser2, 'adviser', 'accepted')
        assign(self.app2, self.p1, 'panel2', 'accepted')
        assign(self.app3, self.adviser2, 'adviser', 'accepted')
        assign(self.app3, self.p1, 'panel1', 'pending')

        self.sched1 = DefenseSchedule.objects.create(
            application=self.app1, stage='concept', attempt=1,
            defense_date=today + timedelta(days=7), start_time='09:00', end_time='10:00',
            venue_or_link='AVR 1', status='confirmed', is_active=True,
        )
        self.sched2 = DefenseSchedule.objects.create(
            application=self.app2, stage='proposal', attempt=1,
            defense_date=today + timedelta(days=2), start_time='13:00', end_time='14:00',
            venue_or_link='Room 2', status='proposed', is_active=True,
        )

        PanelApproval.objects.create(
            application=self.app1, panelist=self.p1, reviewer=self.p1_user,
            attempt=1, status='approved', decided_at=now,
        )

        Notification.objects.create(recipient=self.p1_user, title='One', message='m1', is_read=False)
        Notification.objects.create(recipient=self.p1_user, title='Two', message='m2', is_read=False)
        Notification.objects.create(recipient=self.p1_user, title='Three', message='m3', is_read=True)
        Notification.objects.create(recipient=self.outsider_user, title='Other', message='mx', is_read=False)

    def auth(self, user):
        self.client.force_authenticate(user=user)

    def students(self, params=''):
        res = self.client.get(f'/api/panel/students/{params}')
        self.assertEqual(res.status_code, 200, body(res))
        return body(res)

    # -- assigned students -----------------------------------------------------
    def test_group_progression_and_dashboard_counts(self):
        self.auth(self.adviser_user)
        student = UserAccount.objects.create_user(
            email='new@example.com', first_name='New', last_name='Leader', account_type='student',
            is_student=True, is_active=True, registration_adviser=self.adviser,
            registration_status='approved', registration_reviewed_by=self.adviser_user,
        )
        row = self.students('?status=awaiting_submission')['results'][0]
        self.assertEqual(row['id'], f'group-{student.pk}-new')
        self.assertEqual(row['stage'], 'panel_nomination')
        unified = self.students('?role=adviser&status=active')
        self.assertEqual(unified['count'], 2)
        self.assertIn(row, unified['results'])
        self.assertEqual(self.students()['stats']['active_advisees'], 2)
        self.assertTrue(any(g['student_id'] == student.pk for g in body(self.client.get('/api/panel/rosters/'))))
        for stage in ('concept', 'proposal', 'final'):
            latest = ApplicationDefense.objects.create(
                user=student, adviser=self.adviser, defense_type=stage, status='approved',
                research_title='Group Project', lead_researcher='New Leader', department=DEPT,
            )
        data = self.students('?q=Group%20Project')
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['results'][0]['id'], latest.pk)
        self.assertEqual(data['stats']['active_advisees'], 1)
        self.assertEqual(self.students('?role=adviser&status=active')['count'], 1)
        history = body(self.client.get(f'/api/panel/students/{latest.pk}/'))['defense_history']
        self.assertEqual(len(history), 3)
        self.auth(self.p1_user)
        self.assertEqual(self.students()['stats']['panel_assignments'], 2)
        self.assertEqual(self.students('?q=Group%20Project')['count'], 0)
        latest.research_title = self.app1.research_title
        latest.user = self.student
        latest.save()
        PanelAssignment.objects.create(application=latest, panelist=self.p1, position='panel1',
                                       attempt=1, response='accepted', assigned_by=self.dh)
        active = self.students('?role=panelist&status=active')
        self.assertEqual(active['stats']['panel_assignments'], 1)
        self.assertEqual(active['count'], 1)
        self.assertEqual(active['results'][0]['id'], self.app2.pk)

    def test_students_scoped_to_adviser_and_accepted_panelists(self):
        self.auth(self.adviser_user)
        data = self.students()
        self.assertEqual([r['application_id'] for r in data['results']], [self.app1.applicationID])
        self.assertEqual(data['results'][0]['my_role'], 'adviser')
        self.assertEqual(data['results'][0]['student']['student_number'], '2024-001')
        self.assertIsNone(data['results'][0]['next_defense'])

        self.auth(self.p1_user)
        data = self.students()
        ids = {r['application_id'] for r in data['results']}
        self.assertEqual(ids, {self.app1.applicationID, self.app2.applicationID})
        roles = {r['application_id']: r['my_role'] for r in data['results']}
        self.assertEqual(roles[self.app1.applicationID], 'panelist')

        # Pending invitation does not grant visibility.
        self.auth(self.p2_user)
        self.assertEqual(self.students()['results'], [])
        # Unrelated faculty and non-faculty accounts see nothing.
        self.auth(self.outsider_user)
        self.assertEqual(self.students()['results'], [])
        self.auth(self.student)
        data = self.students()
        self.assertEqual(data['results'], [])
        self.assertEqual(data['stats']['total_students'], 0)

    def test_students_search_filters_and_sorting(self):
        self.auth(self.p1_user)
        # Search by title, lead email, and student number.
        self.assertEqual(len(self.students('?q=alpha')['results']), 1)
        self.assertEqual(len(self.students('?q=Peer%20One')['results']), 1)
        self.assertEqual(len(self.students('?q=student2@example.com')['results']), 1)
        self.assertEqual(len(self.students('?q=2024-001')['results']), 1)
        # Filters.
        self.assertEqual(len(self.students(f'?department={DEPT2}')['results']), 1)
        self.assertEqual(len(self.students('?stage=concept')['results']), 1)
        self.assertEqual(len(self.students('?status=panel_review')['results']), 2)
        self.assertEqual(len(self.students('?role=panelist')['results']), 2)
        self.auth(self.adviser_user)
        self.assertEqual(len(self.students('?role=panelist')['results']), 0)
        # Sorting: title alphabetical; defense_date puts app2 (sooner) first.
        self.auth(self.p1_user)
        data = self.students('?sort=title')
        self.assertEqual(data['results'][0]['research_title'], 'Alpha Study')
        data = self.students('?sort=defense_date')
        self.assertEqual(data['results'][0]['application_id'], self.app2.applicationID)

    def test_students_pagination_and_stats(self):
        self.auth(self.p1_user)
        data = self.students('?page=1&page_size=1')
        self.assertEqual(data['count'], 2)
        self.assertEqual(data['total_pages'], 2)
        self.assertTrue(data['has_next'])
        self.assertEqual(len(data['results']), 1)
        page2 = self.students('?page=2&page_size=1')
        self.assertEqual(len(page2['results']), 1)
        self.assertNotEqual(page2['results'][0]['application_id'], data['results'][0]['application_id'])
        stats = data['stats']
        self.assertEqual(stats['active_research_groups'], 2)
        self.assertEqual(stats['total_students'], 2)
        self.assertEqual(stats['students_with_upcoming_defenses'], 0)
        self.assertEqual(stats['completed_defenses'], 0)

    def test_student_detail_authorization_and_sections(self):
        url = f'/api/panel/students/{self.app1.applicationID}/'
        self.auth(self.adviser_user)
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200, body(res))
        data = body(res)
        self.assertEqual(data['student']['student_number'], '2024-001')
        self.assertEqual(data['research']['research_title'], 'Alpha Study')
        roster = data['application']['faculty_roster']
        self.assertEqual(next(m['department'] for m in roster if m['role'] == 'adviser'), DEPT)
        self.assertEqual(len(data['proponents']), 2)
        self.assertEqual(data['my_role'], 'adviser')
        self.assertEqual(data['schedules'], [])
        self.assertFalse(data['application']['schedule']['published'])
        self.assertEqual(data['defense_history'][0]['schedule']['venue_or_link'], 'AVR 1')
        self.assertEqual(data['defense_history'][0]['approvals'], data['application']['approvals'])
        progress = data['application']['panel_confirmations']
        self.assertEqual(data['defense_history'][0]['panel_count'], progress['count'])
        self.assertEqual(data['defense_history'][0]['panel_approved'], len(progress['approved']))
        self.assertIn('approvals', data['application'])

        self.auth(self.p1_user)
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['my_role'], 'panelist')

        self.auth(self.p2_user)
        res = self.client.get(url)
        self.assertEqual(res.status_code, 403, body(res))
        self.auth(self.outsider_user)
        res = self.client.get(url)
        self.assertEqual(res.status_code, 403, body(res))
        self.auth(self.adviser_user)
        res = self.client.get('/api/panel/students/999999/')
        self.assertEqual(res.status_code, 404, body(res))

    # -- assignments -------------------------------------------------------------
    def test_assignments_scoped_and_filtered(self):
        self.auth(self.p1_user)
        res = self.client.get('/api/panel/assignments/')
        self.assertEqual(res.status_code, 200, body(res))
        data = body(res)
        self.assertEqual(data['count'], 3)  # incl. the pending app3 invitation row
        by_response = self.client.get('/api/panel/assignments/?response=accepted')
        self.assertEqual(body(by_response)['count'], 2)
        by_q = self.client.get('/api/panel/assignments/?q=beta')
        self.assertEqual(body(by_q)['count'], 1)
        self.assertEqual(body(by_q)['results'][0]['position_label'], 'Member 2')
        by_page = self.client.get('/api/panel/assignments/?page=2&page_size=2')
        self.assertEqual(body(by_page)['count'], 3)
        self.assertEqual(len(body(by_page)['results']), 1)

        self.auth(self.outsider_user)
        res = self.client.get('/api/panel/assignments/')
        self.assertEqual(body(res)['count'], 0)

    # -- evaluations ---------------------------------------------------------------
    def test_evaluations_pending_and_completed(self):
        self.auth(self.p1_user)
        res = self.client.get('/api/panel/evaluations/?tab=pending')
        self.assertEqual(res.status_code, 200, body(res))
        pending = body(res)
        # app1 already decided by p1; app2 awaiting p1's decision.
        self.assertEqual([r['application_id'] for r in pending['results']], [self.app2.applicationID])
        self.assertIsNone(pending['results'][0]['next_defense'])

        res = self.client.get('/api/panel/evaluations/?tab=completed')
        completed = body(res)
        self.assertEqual(completed['count'], 1)
        self.assertEqual(completed['results'][0]['decision'], 'approved')
        self.assertEqual(completed['results'][0]['application_id'], self.app1.applicationID)

        # p2 never accepted, so nothing is pending for them.
        self.auth(self.p2_user)
        res = self.client.get('/api/panel/evaluations/?tab=pending')
        self.assertEqual(body(res)['count'], 0)
        self.assertEqual(body(res)['results'], [])

    # -- schedules -------------------------------------------------------------------
    def test_schedule_filters(self):
        self.auth(self.p1_user)
        for query in ('', 'status=confirmed', 'q=beta', f'from={self.sched1.defense_date}',
                      f'to={self.sched2.defense_date}'):
            res = self.client.get('/api/panel/schedule/?' + query)
            self.assertEqual(res.status_code, 200, body(res))
            self.assertEqual(body(res), [])

    # -- notifications -----------------------------------------------------------------
    def test_notifications_pagination_and_read_all(self):
        self.auth(self.p1_user)
        # Legacy plain-list shape preserved without page params.
        res = self.client.get('/api/notifications/')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertIsInstance(body(res), list)
        self.assertEqual(len(body(res)), 3)

        res = self.client.get('/api/notifications/?page=1&page_size=2')
        data = body(res)
        self.assertEqual(data['count'], 3)
        self.assertEqual(len(data['results']), 2)
        self.assertTrue(data['has_next'])
        self.assertEqual(data['unread_count'], 2)

        res = self.client.get('/api/notifications/?status=unread&page=1&page_size=10')
        self.assertEqual(body(res)['count'], 2)

        res = self.client.post('/api/notifications/read-all/')
        self.assertEqual(res.status_code, 200, body(res))
        self.assertEqual(body(res)['updated'], 2)
        self.assertEqual(Notification.objects.filter(recipient=self.p1_user, is_read=False).count(), 0)
        # Other users' notifications untouched.
        self.assertTrue(Notification.objects.filter(recipient=self.outsider_user, is_read=False).exists())
        res = self.client.post('/api/notifications/read-all/')
        self.assertEqual(body(res)['updated'], 0)
