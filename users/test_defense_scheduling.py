"""Adviser-owned defense scheduling: endorsement, reschedule, isolation, PDFs."""
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from .models import (
    ApplicationDefense, AuditLog, DefenseApprovalRecord, DefenseSchedule,
    Notification, UserAccount,
)
from .test_workflow import WorkflowTestBase, _body, _docx_text, _signature_bytes
from .workflow_services import (
    dean_final_approve_application,
    department_head_recommend_application, find_schedule_conflicts,
    record_panel_decision, render_signed_form,
    seed_assignments_from_roster,
)

DEPT = 'Information Technology'


def pdf_text(content):
    import fitz
    assert content.startswith(b'%PDF-')
    with fitz.open(stream=content, filetype='pdf') as doc:
        return ' '.join(' '.join(page.get_text() for page in doc).split())


def _png(color=(30, 120, 220)):
    return _signature_bytes(color)


class DefenseSchedulingTests(WorkflowTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.dean = UserAccount.objects.create_user(
            email='sched-dean@example.com', password='pass12345',
            first_name='Dee', last_name='Dean', account_type='dean',
            is_dean=True, is_student=False, department=DEPT,
        )
        # Separate panel for venue-only conflict scenarios.
        cls.adv2 = cls._make_faculty('Dr. Vera Advisor', DEPT)
        cls.chair2 = cls._make_faculty('Dr. Clara Chair', DEPT)
        cls.mem2a = cls._make_faculty('Dr. Mia Member', DEPT)
        cls.mem2b = cls._make_faculty('Dr. Noah Member', DEPT)

    # -- helpers -------------------------------------------------------------
    def ready_app(self, title, stage='concept', roster=None):
        nom = self.make_nomination(title, status='approved', roster=roster)
        roster = roster or nom.faculty_roster
        if roster[0]['faculty_id'] == self.p1.pk:
            adviser, chair, m1, m2, m3 = self.p1, self.p2, self.p3, self.p4, self.p5
        else:
            adviser = next(e['faculty_id'] for e in roster if e['role'] == 'adviser')
            adviser = self.p1 if adviser == self.p1.facultyID else self.adv2
            chair = next(e['faculty_id'] for e in roster if e['role'] == 'panel_chair')
            chair = self.p2 if chair == self.p2.facultyID else self.chair2
            m1 = next(e['faculty_id'] for e in roster if e['role'] == 'panel1')
            m1 = self.p3 if m1 == self.p3.facultyID else self.mem2a
            m2 = next(e['faculty_id'] for e in roster if e['role'] == 'panel2')
            m2 = self.p4 if m2 == self.p4.facultyID else self.mem2b
            m3 = None
        app = ApplicationDefense.objects.create(
            user=self.student, nomination=nom, defense_type=stage,
            status='submitted', submitted_at=timezone.now(), department=DEPT,
            research_title=title, lead_researcher='Juan Dela Cruz',
            lead_contactno='09171234567',
            datetime_defense='2026-12-20 09:00 AM', place_defense='Room 101',
            adviser=adviser, panel_chair=chair, panel1=m1, panel2=m2, panel3=m3,
            proponents=[
                {'name': 'Juan Dela Cruz'}, {'name': 'Maria Santos'}, {'name': 'Ana Reyes'},
            ],
            faculty_roster=roster,
        )
        seed_assignments_from_roster(app, roster, self.head)
        self.assertFalse(app.panel_assignments.filter(response='pending').exists())
        app.refresh_from_db()
        return app

    def test_staff_calendar_scopes_and_reservations(self):
        app = self.ready_app('Calendar')
        self.assertEqual(self.endorse(app).status_code, 200)
        def calendar(actor, scope='all'):
            self.client.force_authenticate(actor)
            return self.client.get('/api/staff/calendar/', {'scope': scope})

        for actor, scope in ((self.admin, 'institution'), (self.dean, 'college'),
                             (self.head, 'department'), (self.p2.user, 'personal'),
                             (self.p1.user, 'all')):
            row, = _body(calendar(actor, scope))
            self.assertFalse(row['published'])
            self.assertEqual(row['can_reschedule'], actor == self.p1.user)
            self.assertFalse(row['can_authorize'])
        self.assertEqual(calendar(self.student).status_code, 403)
        self.assertEqual(calendar(self.p2.user, 'department').status_code, 403)
        self.assertEqual(calendar(self.head, 'college').status_code, 403)
        self.assertEqual(_body(calendar(self.adv2.user)), [])
        ApplicationDefense.objects.filter(pk=app.pk).update(department='Other')
        self.assertEqual(_body(calendar(self.head)), [])
        self.assertEqual(len(_body(calendar(self.admin))), 1)
        self.assertEqual(len(_body(calendar(self.dean))), 1)
        with self.settings(DEAN_DEPARTMENTS={self.dean.email: [DEPT]}):
            self.assertEqual(_body(calendar(self.dean)), [])

    def test_staff_calendar_multiple_roles_and_revised_forms(self):
        from .rbac import assign_role
        app = self.ready_app('Revised defense')
        self.assertEqual(self.endorse(app).status_code, 200)
        app.refresh_from_db()
        self.full_approve(app)
        url = '/api/staff/calendar/'
        self.client.force_authenticate(self.admin)
        self.assertTrue(_body(self.client.get(url))[0]['published'])
        self.assertEqual(self.reschedule(app).status_code, 200)
        self.client.force_authenticate(self.dean)
        revised, = _body(self.client.get(url))
        self.assertFalse(revised['published'])
        self.assertTrue(revised['can_authorize'])
        self.assertEqual(_body(self.client.get(url, {'to': '2026-12-20'})), [])
        actor = self.p1.user
        # The legacy fixture has only is_faculty. Role grants require an explicit faculty type.
        actor.account_type = 'panel'
        actor.save(update_fields=['account_type'])
        assign_role(actor, 'department_head', actor=self.admin)
        self.client.force_authenticate(actor)
        combined, = _body(self.client.get(url))
        self.assertTrue(combined['can_reschedule'])
        department, = _body(self.client.get(url, {'scope': 'department'}))
        self.assertFalse(department['can_reschedule'])
        self.assertFalse(department['can_authorize'])

    def test_venue_closures_and_private_faculty_blocks(self):
        app = self.ready_app('Availability')
        venues, blocks = '/api/staff/venues/', '/api/staff/blocks/'
        room = {'name': 'Room 101', 'capacity': 24}
        from datetime import timedelta
        when = {'date': (timezone.localdate() + timedelta(days=30)).isoformat(),
                'start_time': '09:00', 'end_time': '10:00'}
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.get(venues).status_code, 403)
        self.assertEqual(self.client.get(blocks).status_code, 403)
        self.client.force_authenticate(self.p2.user)
        self.assertEqual(self.client.post(venues, room).status_code, 403)
        slot = _body(self.client.post(blocks, when))['id']
        self.assertEqual(self.client.post(blocks, when).status_code, 409)
        self.assertEqual(self.endorse(app, **when).status_code, 409)
        self.assertEqual(_body(self.client.get(blocks)), [])
        self.assertEqual(self.client.delete(f'{blocks}{slot}/').status_code, 404)
        self.client.force_authenticate(self.admin)
        self.assertEqual(_body(self.client.get(blocks)), [])
        rid = _body(self.client.post(venues, room))['id']
        self.assertEqual(self.client.post(venues, {**room, 'name': 'room   101'}).status_code, 409)
        closed = {**when, 'venue': rid}
        self.assertEqual(self.client.post(blocks, closed).status_code, 201)
        self.client.force_authenticate(self.p2.user)
        self.assertEqual(self.client.delete(f'{blocks}{slot}/').status_code, 204)
        self.assertEqual(self.client.post(blocks, closed).status_code, 403)
        self.assertTrue(_body(self.client.get(venues, when))[0]['busy'])
        self.assertEqual(self.endorse(app, venue_or_link='ROOM  101', **when).status_code, 409)
        later = {**when, 'start_time': '10:00', 'end_time': '11:00'}
        self.assertFalse(_body(self.client.get(venues, later))[0]['busy'])
        self.assertEqual(self.endorse(app, **later).status_code, 200)
        self.assertTrue(_body(self.client.get(venues, later))[0]['busy'])
        self.assertFalse(_body(self.client.get(venues, {**later, 'application': app.pk}))[0]['busy'])
        self.assertEqual(self.client.post(blocks, later).status_code, 409)
        self.assertEqual(self.reschedule(app, venue_or_link='Room 101', **when).status_code, 409)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(f'{venues}{rid}/', {'active': False}).status_code, 409)
        other = _body(self.client.post(venues, {'name': 'Annex', 'capacity': 30}))['id']
        self.assertEqual(self.client.post(f'{venues}{other}/', {'active': False}).status_code, 200)
        self.assertEqual(self.reschedule(app, venue_or_link='Annex', **when).status_code, 409)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(f'{venues}{other}/', {'active': True}).status_code, 200)
        self.assertEqual(self.reschedule(app, venue_or_link='Annex', **when).status_code, 200)

    def test_academic_period_permissions_and_history(self):
        url = '/api/staff/periods/'
        term = {'year': 2026, 'semester': 'First semester', 'start': '2026-08-01', 'end': '2026-12-20'}
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.get(url).status_code, 403)
        for user in (self.head, self.dean, self.p1.user):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.post(url, term).status_code, 403)
            self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_authenticate(self.admin)
        first = _body(self.client.post(url, term))
        self.assertEqual(self.client.post(url, {**term, 'semester': 'Other', 'start': term['end']}).status_code, 400)
        second = {**term, 'semester': 'Second semester', 'start': '2027-01-01', 'end': '2027-05-31'}
        self.assertEqual(self.client.post(url, {**second, 'semester': 'first SEMESTER'}).status_code, 400)
        self.assertEqual(self.client.post(url, second).status_code, 201)
        self.assertEqual(self.client.post(f"{url}{first['id']}/", term).status_code, 200)
        self.assertEqual(self.client.delete(f"{url}{first['id']}/").status_code, 405)
        app = self.ready_app('Academic history')
        self.assertEqual(self.endorse(app).status_code, 200)
        ApplicationDefense.objects.filter(pk=app.pk).update(submitted_at='2027-01-01T12:00:00Z')
        selected = {'period': f"term:{first['id']}"}
        year = {'period': 'year:2026'}
        calendar = '/api/staff/calendar/'
        self.assertEqual(len(_body(self.client.get(calendar, selected))), 1)
        self.assertEqual(self.client.get(calendar, {'period': 'term:9999999'}).status_code, 400)
        self.assertEqual(_body(self.client.get('/api/panel/students/', selected))['count'], 0)
        self.assertEqual(len(_body(self.client.get('/api/panel/students/', year))['results']), 1)
        self.client.force_authenticate(self.head)
        self.assertEqual(_body(self.client.get('/api/applications/?scope=department&period=year:2026'))[0]['application_id'], app.pk)
        self.assertEqual(_body(self.client.get('/api/applications/', {**selected, 'scope': 'department'})), [])
        workload = '/api/faculty/workload/'
        self.assertEqual(sum(r['adviser'] for r in _body(self.client.get(workload, selected))), 0)
        self.assertEqual(sum(r['adviser'] for r in _body(self.client.get(workload, year))), 1)
        self.client.force_authenticate(self.admin)
        self.assertEqual(_body(self.client.get('/api/document-count/', year))['stages']['concept'], 1)
        self.assertEqual(_body(self.client.get('/api/document-count/', selected))['stages']['concept'], 0)
        self.assertEqual(_body(self.client.get('/api/document-count/'))['stages']['concept'], 1)
        ApplicationDefense.objects.filter(pk=app.pk).update(submitted_at='2026-12-25T12:00:00Z')
        self.assertEqual(_body(self.client.get('/api/document-count/', year))['stages']['concept'], 0)
        ApplicationDefense.objects.filter(pk=app.pk).update(submitted_at=None, created_at='2026-08-01T00:00:00Z')
        self.assertEqual(_body(self.client.get('/api/document-count/', selected))['stages']['concept'], 1)

    def alternate_roster(self):
        return [
            {'role': 'adviser', 'faculty_id': self.adv2.facultyID},
            {'role': 'panel_chair', 'faculty_id': self.chair2.facultyID},
            {'role': 'panel1', 'faculty_id': self.mem2a.facultyID},
            {'role': 'panel2', 'faculty_id': self.mem2b.facultyID},
        ]

    def endorse(self, app, actor=None, **overrides):
        payload = {
            'endorsed': True, 'date': '2026-12-20', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 101',
        }
        payload.update(overrides)
        self.client.force_authenticate(user=actor or app.adviser.user)
        return self.client.post(
            f'/api/applications/{app.applicationID}/endorse/', {'signature_consent': True, **payload}, format='json',
        )

    def reschedule(self, app, actor=None, **overrides):
        payload = {
            'schedule_id': app.schedules.get(is_active=True).pk, 'attempt': app.current_attempt,
            'date': '2026-12-21', 'start_time': '09:00', 'end_time': '10:00',
            'venue_or_link': 'Room 202', 'reason': 'Panel requested a new schedule.',
        }
        payload.update(overrides)
        self.client.force_authenticate(user=actor or app.adviser.user)
        return self.client.post(
            f'/api/applications/{app.applicationID}/schedule/reschedule/',
            payload, format='json',
        )

    def panel_approve_all(self, app):
        app.refresh_from_db()
        for assignment in app.panel_assignments.filter(is_active=True, attempt=app.current_attempt):
            if assignment.position == 'adviser':
                continue
            record_panel_decision(
                app, assignment.panelist.user, 'approved',
                file_obj=SimpleUploadedFile(
                    f'{assignment.panelist.facultyID}.png', _png(), content_type='image/png',
                ),
                signature_consent=True,
            )

    def full_approve(self, app):
        self.panel_approve_all(app)
        app.refresh_from_db()
        department_head_recommend_application(app, self.head, approved=True, signature_consent=True)
        app.refresh_from_db()
        dean_final_approve_application(
            app, self.dean, approved=True,
            signature_file=SimpleUploadedFile('dean.png', _png(), content_type='image/png'),
            signature_consent=True,
        )
        app.refresh_from_db()
        return app

    # -- endorsement + schedule validation -----------------------------------
    def test_start_only_booking_and_rescheduling(self):
        first = self.ready_app('Start only')
        self.client.force_authenticate(user=first.adviser.user)
        response = self.client.post(
            f'/api/applications/{first.pk}/endorse/',
            {'signature_consent': True, 'endorsed': True, 'date': '2026-12-20',
             'start_time': '09:00', 'venue_or_link': 'Room 101'}, format='json')
        self.assertEqual(response.status_code, 200, _body(response))
        self.assertIsNone(first.schedules.get(is_active=True).end_time)
        second = self.ready_app('Second start', stage='proposal')
        self.assertEqual(self.endorse(second, end_time=None).status_code, 409)
        self.assertEqual(self.endorse(second, start_time='09:05', end_time=None).status_code, 200)
        first.refresh_from_db()
        moved = self.reschedule(first, end_time='')
        self.assertEqual(moved.status_code, 200, _body(moved))
        self.assertIsNone(first.schedules.get(is_active=True).end_time)

    def test_endorsement_requires_valid_schedule_fields_and_stays_atomic(self):
        app = self.ready_app('Schedule Validation Research')
        bad_payloads = [
            {'date': ''},
            {'start_time': ''},
            {'end_time': 'invalid'},
            {'venue_or_link': '   '},
            {'date': 'not-a-date'},
            {'start_time': '25:99'},
            {'start_time': '10:00', 'end_time': '09:00'},
        ]
        for override in bad_payloads:
            response = self.endorse(app, **override)
            self.assertEqual(response.status_code, 400, _body(response))
        # Missing schedule entirely is rejected by the API.
        self.client.force_authenticate(user=app.adviser.user)
        missing = self.client.post(
            f'/api/applications/{app.applicationID}/endorse/',
            {'signature_consent': 'true', 'endorsed': True}, format='json',
        )
        self.assertEqual(missing.status_code, 400, _body(missing))
        app.refresh_from_db()
        self.assertEqual(app.status, 'submitted')
        self.assertEqual(DefenseSchedule.objects.filter(application=app).count(), 0)
        self.assertFalse(DefenseApprovalRecord.objects.filter(
            application=app, action='adviser_endorsed',
        ).exists())

        ok = self.endorse(app, venue_or_link='  Room 305  ')
        self.assertEqual(ok.status_code, 200, _body(ok))
        app.refresh_from_db()
        self.assertEqual(app.status, 'panel_review')
        schedules = list(DefenseSchedule.objects.filter(application=app))
        self.assertEqual(len(schedules), 1)
        schedule = schedules[0]
        self.assertEqual(schedule.status, 'confirmed')
        self.assertTrue(schedule.is_active)
        self.assertEqual(schedule.stage, 'concept')
        self.assertEqual(schedule.attempt, app.current_attempt)
        self.assertEqual(schedule.venue_or_link, 'Room 305')
        self.assertEqual(schedule.confirmed_by_id, app.adviser.user_id)
        self.assertIn('2026-12-20', app.datetime_defense)
        self.assertIn('09:00', app.datetime_defense)
        self.assertEqual(app.place_defense, 'Room 305')
        # Repeat endorsement must not duplicate schedule or approval records.
        repeat = self.endorse(app)
        self.assertIn(repeat.status_code, (400, 409), _body(repeat))
        self.assertEqual(DefenseSchedule.objects.filter(application=app).count(), 1)
        self.assertEqual(DefenseApprovalRecord.objects.filter(
            application=app, action='adviser_endorsed',
        ).count(), 1)

    def test_endorsement_schedule_summary_visibility_all_roles(self):
        app = self.ready_app('Visibility Research')
        response = self.endorse(app)
        self.assertEqual(response.status_code, 200, _body(response))
        data = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        schedule = data['schedule']
        self.assertEqual(schedule['research_title'], 'Visibility Research')
        self.assertEqual(schedule['stage_label'], 'Concept Defense')
        self.assertEqual(schedule['date'], '2026-12-20')
        self.assertEqual(schedule['start_time'], '09:00')
        self.assertEqual(schedule['end_time'], '10:00')
        self.assertEqual(schedule['venue_or_link'], 'Room 101')
        self.assertEqual(schedule['group'], 'Juan Dela Cruz')
        self.assertEqual(schedule['adviser'], self.p1.name)
        self.assertEqual(schedule['panel_chair'], self.p2.name)
        self.assertEqual(schedule['panel_members'], [self.p3.name, self.p4.name, self.p5.name])
        self.assertEqual(schedule['department'], DEPT)
        self.assertEqual(schedule['scheduling_status'], 'schedule_confirmed')
        self.assertEqual(schedule['scheduling_status_label'], 'Provisional schedule')
        self.assertEqual(schedule['approval_status_label'], 'Pending Panel Approval')
        self.assertTrue(data['permissions']['can_reschedule'])
        self.assertEqual(data['scheduling_status_label'], 'Provisional schedule')

        expected = [
            (self.student, 200), (self.p1.user, 200), (self.p2.user, 200),
            (self.p3.user, 200), (self.head, 200), (self.dean, 200),
            (self.outsider.user, 403), (self.other_head, 403), (self.adv2.user, 403),
        ]
        for user, status_code in expected:
            self.client.force_authenticate(user=user)
            detail = self.client.get(f'/api/applications/{app.applicationID}/')
            self.assertEqual(detail.status_code, status_code, f'{user.email}: {_body(detail)}')
            sched = self.client.get(f'/api/applications/{app.applicationID}/schedule/')
            self.assertEqual(sched.status_code, status_code, f'{user.email}: {_body(sched)}')
            if status_code == 200:
                self.assertEqual(_body(sched)['schedule_id'], schedule['schedule_id'])

        self.assertFalse(schedule['published'])
        self.assertFalse(Notification.objects.filter(title__startswith='Defense schedule').exists())
        self.full_approve(app)
        recipients = set(
            Notification.objects.filter(title='Defense schedule confirmed')
            .values_list('recipient__email', flat=True)
        )
        for email in (
            self.student.email, self.p1.user.email, self.p2.user.email, self.p3.user.email,
            self.p4.user.email, self.p5.user.email, self.head.email, self.dean.email,
        ):
            self.assertIn(email, recipients)

    def test_rejection_does_not_publish_schedule(self):
        app = self.ready_app('Rejected Schedule Research')
        payload = {
            'endorsed': False, 'comments': 'Methods need work.',
            'date': '2026-12-20', 'start_time': '09:00', 'end_time': '10:00',
            'venue_or_link': 'Room 909',
        }
        self.client.force_authenticate(user=app.adviser.user)
        response = self.client.post(
            f'/api/applications/{app.applicationID}/endorse/', {'signature_consent': True, **payload}, format='json',
        )
        self.assertEqual(response.status_code, 200, _body(response))
        app.refresh_from_db()
        self.assertEqual(app.status, 'revision_required')
        self.assertEqual(DefenseSchedule.objects.filter(application=app).count(), 0)
        self.assertFalse(app.datetime_defense or app.place_defense)
        data = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertIsNone(data['schedule'])
        self.assertEqual(data['scheduling_status'], 'awaiting_adviser_schedule')
        self.assertEqual(data['scheduling_status_label'], 'Awaiting Adviser Schedule')
        self.assertEqual(data['approval_status_label'], 'Revision Required')

    def test_check_is_read_only_and_calendars_follow_revisions(self):
        app = self.ready_app('Calendar sync')
        path = f'/api/applications/{app.pk}/'
        slot = {'date': '2030-06-12', 'start_time': '08:00', 'end_time': '10:00', 'venue_or_link': 'Hall'}
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.post(path+'endorse/', slot).status_code, 403)
        self.assertEqual(self.client.post(path+'schedule/', {'check_only': True, 'schedule': slot}, format='json').status_code, 403)
        self.client.force_authenticate(self.p1.user)
        checked = self.client.post(path+'schedule/', {'check_only': True, 'schedule': slot}, format='json')
        self.assertEqual(_body(checked)['conflicts'], [])
        self.assertFalse(app.schedules.exists())
        stale = self.client.post(path+'endorse/', {'attempt': 2, 'schedule': slot}, format='json')
        self.assertEqual(stale.status_code, 409)
        endorsed = self.client.post(path+'endorse/', {'attempt': 1, 'schedule': slot}, format='json')
        self.assertEqual(_body(endorsed)['code'], 'signature_consent_required')
        self.assertFalse(app.schedules.exists())
        endorsed = self.client.post(path+'endorse/', {'attempt': 1, 'schedule': slot, 'signature_consent': True}, format='json')
        self.assertEqual(endorsed.status_code, 200, _body(endorsed))
        first = _body(endorsed)['schedule']['schedule_id']
        moved = self.reschedule(app)
        self.assertEqual(moved.status_code, 200, _body(moved))
        self.assertEqual(self.reschedule(app, schedule_id=first).status_code, 409)
        self.assertEqual(_body(self.client.get('/api/panel/schedule/')), [])
        self.full_approve(app)
        for actor in (self.p1.user, self.p2.user, self.p3.user):
            self.client.force_authenticate(actor)
            rows = _body(self.client.get('/api/panel/schedule/'))
            self.assertEqual([r['schedule_id'] for r in rows], [_body(moved)['schedule_id']])
            self.assertEqual(rows[0]['can_reschedule'], actor.pk == self.p1.user_id)
        for actor, scope in ((self.student, 'mine'), (self.head, 'department'), (self.dean, 'all')):
            self.client.force_authenticate(actor)
            rows = _body(self.client.get('/api/applications/?scope='+scope))
            self.assertEqual(rows[0]['schedule']['schedule_id'], _body(moved)['schedule_id'])
        with self.settings(DEAN_DEPARTMENTS={self.dean.email: ['Computer Science']}):
            self.assertEqual(_body(self.client.get('/api/applications/?scope=all')), [])
            self.assertEqual(self.client.get(path+'schedule/').status_code, 403)

    def test_student_fields_and_failed_notification_cannot_publish_a_schedule(self):
        from unittest.mock import patch
        draft = self.make_app(pre_endorsed=False, datetime_defense='', place_defense='')
        self.client.force_authenticate(self.student)
        changed = self.client.patch(f'/api/applications/{draft.pk}/', {
            'datetime_defense': '2030-01-01', 'place_defense': 'Unapproved venue',
        }, format='json')
        self.assertEqual(changed.status_code, 200)
        draft.refresh_from_db()
        self.assertFalse(draft.datetime_defense or draft.place_defense)
        app = self.ready_app('Rollback')
        with patch('users.workflow_services.notify', side_effect=RuntimeError('abort')):
            with self.assertRaisesRegex(RuntimeError, 'abort'):
                self.endorse(app)
        app.refresh_from_db()
        self.assertEqual(app.status, 'submitted')
        self.assertFalse(app.schedules.exists() or app.endorsements.exists() or app.approval_records.exists())

    def test_conflicts_block_endorsement_for_people_and_venue(self):
        first = self.ready_app('Conflict First Research')
        self.assertEqual(self.endorse(first).status_code, 200)

        # Same panelists, overlapping time, different venue -> person conflict.
        second = self.ready_app('Conflict Second Research', stage='proposal')
        conflict = self.endorse(
            second, date='2026-12-20', start_time='09:30', end_time='10:30',
            venue_or_link='Room 777',
        )
        self.assertEqual(conflict.status_code, 409, _body(conflict))
        payload = _body(conflict)
        self.assertEqual(payload['code'], 'conflict')
        self.assertTrue(payload['conflicts'])
        detected = payload['conflicts'][0]
        self.assertEqual(detected['conflict_type'], 'faculty')
        self.assertIn(self.p2.name, detected['conflicting_panelists'])
        self.assertIn(self.p1.name, detected['conflicting_panelists'])
        second.refresh_from_db()
        self.assertEqual(second.status, 'submitted')
        self.assertEqual(DefenseSchedule.objects.filter(application=second).count(), 0)

        # Different faculty but the same venue (case/space-insensitive) -> venue conflict.
        venue_app = self.ready_app('Venue Conflict Research', stage='final',
                                   roster=self.alternate_roster())
        venue_conflict = self.endorse(
            venue_app, actor=self.adv2.user,
            date='2026-12-20', start_time='09:15', end_time='09:45',
            venue_or_link='  room   101 ',
        )
        self.assertEqual(venue_conflict.status_code, 409, _body(venue_conflict))
        detected = _body(venue_conflict)['conflicts'][0]
        self.assertEqual(detected['conflict_type'], 'venue')
        self.assertTrue(detected['venue_conflict'])
        self.assertEqual(detected['conflicting_venue'], 'Room 101')
        self.assertEqual(detected['conflicting_panelists'], [])
        self.assertNotIn(first.research_title, str(_body(venue_conflict)))
        self.assertNotIn('application_id', detected)
        self.assertEqual(DefenseSchedule.objects.filter(application=venue_app).count(), 0)

        # Back-to-back intervals at the same venue are allowed.
        ok = self.endorse(
            venue_app, actor=self.adv2.user,
            date='2026-12-20', start_time='10:00', end_time='11:00',
            venue_or_link='Room 101',
        )
        self.assertEqual(ok.status_code, 200, _body(ok))

        direct = find_schedule_conflicts(
            venue_app, '2026-12-20', '09:30', '10:30', venue='room 101',
        )
        self.assertTrue(direct)
        self.assertTrue(any(c['venue_conflict'] for c in direct))

    # -- reschedule -----------------------------------------------------------
    def test_venue_only_change_keeps_nomination_and_roster_for_each_stage(self):
        for index, stage in enumerate(('concept', 'proposal', 'final')):
            with self.subTest(stage=stage):
                app = self.ready_app(f'Venue change {stage}', stage=stage)
                day = f'2027-02-0{index + 1}'
                response = self.endorse(app, date=day)
                self.assertEqual(response.status_code, 200, _body(response))
                nomination = app.nomination
                before = (nomination.current_attempt, nomination.status, nomination.faculty_roster)
                assignments = list(app.panel_assignments.values_list('pk', 'response', 'is_active'))
                response = self.reschedule(app, date=day, venue_or_link='Auditorium')
                self.assertEqual(response.status_code, 200, _body(response))
                detail = _body(self.client.get(f'/api/panel/students/{app.pk}/'))
                self.assertEqual(detail['application']['schedule']['venue_or_link'], 'Auditorium')
                self.assertEqual(len(detail['defense_history'][0]['schedule_history']), 2)
                nomination.refresh_from_db()
                self.assertEqual((nomination.current_attempt, nomination.status, nomination.faculty_roster), before)
                self.assertEqual(list(app.panel_assignments.values_list('pk', 'response', 'is_active')), assignments)

    def test_reschedule_authorization_reason_history_and_notifications(self):
        app = self.ready_app('Reschedule Research')
        self.assertEqual(self.endorse(app).status_code, 200)
        original = DefenseSchedule.objects.get(application=app, is_active=True)

        # Unauthorized roles cannot reschedule.
        for actor in (self.student, self.p2.user, self.head, self.dean, self.adv2.user):
            response = self.reschedule(app, actor=actor)
            self.assertEqual(response.status_code, 403, f'{actor.email}: {_body(response)}')

        # Reason is mandatory, and fields are validated.
        missing_reason = self.reschedule(app, reason='   ')
        self.assertEqual(missing_reason.status_code, 400, _body(missing_reason))
        self.assertEqual(_body(missing_reason)['code'], 'reason_required')
        invalid_time = self.reschedule(app, start_time='12:00', end_time='11:00')
        self.assertEqual(invalid_time.status_code, 400, _body(invalid_time))

        response = self.reschedule(
            app, date='2026-12-21', start_time='13:00', end_time='14:30',
            venue_or_link='Room 202', reason='Panel requested a new schedule.',
        )
        self.assertEqual(response.status_code, 200, _body(response))
        payload = _body(response)
        self.assertEqual(payload['scheduling_status'], 'rescheduled')
        self.assertEqual(payload['scheduling_status_label'], 'Provisional reschedule')
        self.assertEqual(payload['revision_number'], 2)
        self.assertEqual(payload['reschedule_reason'], 'Panel requested a new schedule.')
        self.assertEqual(payload['date'], '2026-12-21')

        original.refresh_from_db()
        self.assertFalse(original.is_active)
        self.assertEqual(original.defense_date.isoformat(), '2026-12-20')
        new_schedules = DefenseSchedule.objects.filter(application=app).order_by('scheduleID')
        self.assertEqual(new_schedules.count(), 2)
        active = new_schedules.last()
        self.assertTrue(active.is_active)
        self.assertEqual(active.status, 'confirmed')
        self.assertEqual(active.venue_or_link, 'Room 202')

        app.refresh_from_db()
        self.assertIn('2026-12-21', app.datetime_defense)
        self.assertIn('13:00', app.datetime_defense)
        self.assertEqual(app.place_defense, 'Room 202')
        self.assertEqual(app.form_data.get('place_defense'), 'Room 202')
        self.assertEqual(app.status, 'panel_review')

        audit = AuditLog.objects.filter(
            action='schedule.rescheduled', target_id=str(active.scheduleID),
        ).first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.metadata.get('reason'), 'Panel requested a new schedule.')
        self.assertEqual(audit.metadata.get('previous_schedule_id'), original.scheduleID)

        detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
        self.assertEqual(detail['schedule']['schedule_id'], active.scheduleID)
        self.assertEqual(len(detail['schedule_history']), 2)
        old_row = next(r for r in detail['schedule_history'] if r['schedule_id'] == original.scheduleID)
        self.assertTrue(old_row['superseded'])
        self.assertFalse(old_row['is_active'])
        schedule_response = _body(self.client.get(
            f'/api/applications/{app.applicationID}/schedule/'
        ))
        self.assertEqual(len(schedule_response['history']), 2)

        self.assertFalse(payload['published'])
        self.assertFalse(Notification.objects.filter(title__startswith='Defense schedule').exists())

    def test_reschedule_conflict_is_atomic_and_reports_venue_or_person(self):
        app = self.ready_app('Reschedule Conflict Research')
        self.assertEqual(self.endorse(app).status_code, 200)
        active_before = DefenseSchedule.objects.get(application=app, is_active=True)

        other = self.ready_app('Other Confirmed Defense', roster=self.alternate_roster())
        DefenseSchedule.objects.create(
            application=other, stage='concept', attempt=other.current_attempt,
            defense_date='2026-12-22', start_time='09:00', end_time='10:00',
            venue_or_link='Room 303', status='confirmed', is_active=True,
            created_by=self.head, confirmed_by=self.head, confirmed_at=timezone.now(),
        )
        blocked = self.reschedule(
            app, date='2026-12-22', start_time='09:30', end_time='10:30',
            venue_or_link='  room 303 ', reason='Try another slot.',
        )
        self.assertEqual(blocked.status_code, 409, _body(blocked))
        self.assertEqual(_body(blocked)['code'], 'conflict')
        detected = _body(blocked)['conflicts'][0]
        self.assertEqual(detected['conflict_type'], 'venue')
        self.assertEqual(len(DefenseSchedule.objects.filter(application=app)), 1)
        app.refresh_from_db()
        self.assertIn('2026-12-20', app.datetime_defense)
        active_before.refresh_from_db()
        self.assertTrue(active_before.is_active)

        # Person conflict: another confirmed defense with a shared panelist.
        other2 = self.ready_app('Other Person Defense', stage='proposal')
        DefenseSchedule.objects.create(
            application=other2, stage='proposal', attempt=other2.current_attempt,
            defense_date='2026-12-23', start_time='09:00', end_time='10:00',
            venue_or_link='Room 404', status='confirmed', is_active=True,
            created_by=self.head, confirmed_by=self.head, confirmed_at=timezone.now(),
        )
        blocked2 = self.reschedule(
            app, date='2026-12-23', start_time='09:30', end_time='10:30',
            venue_or_link='Room 505', reason='Try another slot.',
        )
        self.assertEqual(blocked2.status_code, 409, _body(blocked2))
        detected2 = _body(blocked2)['conflicts'][0]
        self.assertEqual(detected2['conflict_type'], 'faculty')
        self.assertIn(self.p3.name, detected2['conflicting_panelists'])
        self.assertEqual(len(DefenseSchedule.objects.filter(application=app)), 1)

    # -- stage/attempt isolation ---------------------------------------------
    def test_stage_and_attempt_isolation_for_all_three_stages(self):
        concept = self.ready_app('Isolation Concept', stage='concept')
        proposal = self.ready_app('Isolation Proposal', stage='proposal')
        final = self.ready_app('Isolation Final', stage='final')
        plans = [
            (concept, '2026-12-01', 'Room A', 'Concept Defense'),
            (proposal, '2026-12-02', 'Room B', 'Proposal Defense'),
            (final, '2026-12-03', 'Room C', 'Final Defense'),
        ]
        created = {}
        for app, day, venue, label in plans:
            response = self.endorse(app, date=day, start_time='09:00', end_time='10:00',
                                    venue_or_link=venue)
            self.assertEqual(response.status_code, 200, _body(response))
            created[app.pk] = DefenseSchedule.objects.get(application=app, is_active=True)

        # Deliberately add a wrong-stage schedule and a future-attempt schedule
        # to prove the serializer never leaks across stage/attempt boundaries.
        DefenseSchedule.objects.create(
            application=proposal, stage='concept', attempt=proposal.current_attempt,
            defense_date='2027-01-01', start_time='08:00', end_time='09:00',
            venue_or_link='Wrong Stage Room', status='confirmed', is_active=True,
            created_by=self.head, confirmed_by=self.head, confirmed_at=timezone.now(),
        )
        DefenseSchedule.objects.create(
            application=final, stage='final', attempt=final.current_attempt + 1,
            defense_date='2027-01-02', start_time='08:00', end_time='09:00',
            venue_or_link='Future Attempt Room', status='confirmed', is_active=True,
            created_by=self.head, confirmed_by=self.head, confirmed_at=timezone.now(),
        )

        self.client.force_authenticate(user=self.student)
        for app, day, venue, label in plans:
            detail = _body(self.client.get(f'/api/applications/{app.applicationID}/'))
            schedule = detail['schedule']
            self.assertEqual(schedule['schedule_id'], created[app.pk].scheduleID)
            self.assertEqual(schedule['stage'], app.defense_type)
            self.assertEqual(schedule['stage_label'], label)
            self.assertEqual(schedule['date'], day)
            self.assertEqual(schedule['venue_or_link'], venue)
            self.assertEqual(len(detail['schedule_history']), 1)
            by_id = _body(self.client.get(f'/api/applications/{app.applicationID}/schedule/'))
            self.assertEqual(by_id['schedule_id'], created[app.pk].scheduleID)

        # Advancing the attempt switches to the new attempt's schedule only.
        for actor, editable in ((self.p1.user, True), (self.p2.user, False)):
            self.client.force_authenticate(user=actor)
            for app, day, venue, label in plans:
                group = _body(self.client.get(f'/api/panel/students/{app.pk}/'))
                active = group['application']['schedule']
                self.assertEqual(active['schedule_id'], created[app.pk].pk)
                self.assertEqual(active['can_reschedule'], editable)
                self.assertEqual(len(group['defense_history'][0]['schedule_history']), 1)
        self.client.force_authenticate(user=self.student)
        final.status = 'submitted'
        final.current_attempt += 1
        final.save(update_fields=['status', 'current_attempt'])
        final_detail = _body(self.client.get(f'/api/applications/{final.applicationID}/'))
        self.assertEqual(final_detail['schedule']['venue_or_link'], 'Future Attempt Room')
        self.assertEqual(final_detail['schedule']['attempt'], final.current_attempt)

    # -- documents / PDFs ----------------------------------------------------
    def test_official_defense_time_format(self):
        from datetime import date, time
        from .workflow_services import _official_defense_datetime
        for start, expected in ((time(12), '12NN'), (time(0), '12AM'), (time(9, 5), '9:05AM'),
                                (time(12, 30), '12:30PM'), (time(14, 25), '2:25PM')):
            with self.subTest(start=start):
                self.assertEqual(_official_defense_datetime(date(2024, 11, 20), start),
                                 f'NOVEMBER 20, 2024 @ {expected}')

    def test_official_documents_use_authoritative_schedule_and_mark_revisions(self):
        app = self.ready_app('Schedule Document Research')
        self.assertEqual(self.endorse(app).status_code, 200)
        self.client.force_authenticate(user=self.student)
        locked = self.client.get(f'/api/applications/{app.applicationID}/form/')
        self.assertEqual(locked.status_code, 409, _body(locked))

        self.full_approve(app)
        self.client.force_authenticate(user=self.student)
        form = self.client.get(f'/api/applications/{app.applicationID}/form/')
        self.assertEqual(form.status_code, 200)
        text = pdf_text(b''.join(form.streaming_content))
        form.close()
        self.assertIn('DECEMBER 20, 2026 @ 9AM', text)
        self.assertIn('Room 101', text)
        self.assertNotIn('{{datetime_defense}}', text)
        self.assertNotIn('{{place_defense}}', text)
        self.assertNotIn('REVISED DEFENSE SCHEDULE', text)

        path1, count1 = render_signed_form(app)
        bytes1 = Path(path1).read_bytes()
        self.assertGreaterEqual(count1, 3)

        resched = self.reschedule(
            app, date='2026-12-23', start_time='13:00', end_time='14:30',
            venue_or_link='Room 505', reason='Venue double booking resolved.',
        )
        self.assertEqual(resched.status_code, 200, _body(resched))

        sid = _body(resched)['schedule_id']
        self.assertFalse(_body(resched)['published'])
        self.assertTrue(Notification.objects.filter(
            recipient=self.dean, link=f'/faculty/all-applications?id={app.pk}', metadata__schedule_id=sid,
        ).exists())
        self.assertEqual(_body(self.client.get('/api/panel/schedule/')), [])
        self.assertEqual(self.client.get(f'/api/applications/{app.pk}/form/').status_code, 409)
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.post(f'/api/schedules/{sid}/confirm/', {'authorize_reissue': True}).status_code, 403)
        self.client.force_authenticate(self.dean)
        self.assertEqual(self.client.post(f'/api/schedules/{sid}/confirm/', {'authorize_reissue': True}).status_code, 200)
        self.assertEqual(self.client.post(f'/api/schedules/{sid}/confirm/', {'authorize_reissue': True}).status_code, 403)
        self.client.force_authenticate(self.p2.user)
        self.assertEqual([row['schedule_id'] for row in _body(self.client.get('/api/panel/schedule/'))], [sid])
        path2, count2 = render_signed_form(app)
        self.assertNotEqual(path1, path2)
        self.assertTrue(Path(path1).exists())
        self.assertEqual(Path(path1).read_bytes(), bytes1)  # historical file preserved
        self.assertGreaterEqual(count2, 3)
        text2 = _docx_text(Path(path2).read_bytes())
        self.assertIn('REVISED DEFENSE SCHEDULE', text2)
        self.assertIn('DECEMBER 23, 2026 @ 1PM', text2)
        self.assertIn('Room 505', text2)
        self.assertIn('Venue double booking resolved.', text2)

        # Historical file content is untouched and still shows the old schedule.
        old_text = _docx_text(bytes1)
        self.assertIn('DECEMBER 20, 2026 @ 9AM', old_text)
        self.assertNotIn('REVISED DEFENSE SCHEDULE', old_text)

    def assert_locked(self, app):
        self.client.force_authenticate(self.student)
        base = f'/api/applications/{app.pk}/'
        detail = _body(self.client.get(base))
        self.assertFalse(detail['signed_form_ready'] or detail['pdf_file'] or detail['form_url'])
        self.assertFalse(detail['schedule'] and detail['schedule']['published'])
        mine = _body(self.client.get(f'/api/applications/?stage={app.defense_type}'))[0]
        self.assertFalse(mine['schedule'] or mine['datetime_defense'] or mine['form_data']['place_defense'])
        self.assertEqual(self.client.get(base+'form/').status_code, 409)
        review = f'/api/review-document/application/{app.pk}/{app.current_attempt}/'
        self.assertEqual(self.client.get(review+'?preview=1').status_code, 409)
        prefix = '' if app.defense_type == 'concept' else app.defense_type + '-'
        response = self.client.post(f'/api/{prefix}application-docx/', {'application_id': app.pk})
        self.assertIn(response.status_code, (400, 409))
        self.client.force_authenticate(app.adviser.user)
        self.assertFalse(any(r['application_id'] == app.pk for r in _body(self.client.get('/api/panel/schedule/'))))

    def test_signed_template_must_match_stage_and_form(self):
        from django.conf import settings
        from .official_forms import matches_defense
        from .workflow_services import BUILTIN_TEMPLATES, TEMPLATE_CODES
        directory = Path(settings.BASE_DIR) / 'rkive/templates/word_templates'
        for stage, code in TEMPLATE_CODES.items():
            with self.subTest(stage=stage):
                self.assertFalse(matches_defense(directory / 'template_panel.docx', stage))
                for other, filename in BUILTIN_TEMPLATES.items():
                    self.assertEqual(matches_defense(directory / filename, stage), code == other)

    def test_publication_chain_and_direct_urls_all_stages(self):
        self._give_signature(self.dean)
        for day, stage in enumerate(('concept', 'proposal', 'final'), 21):
            title = (f'Publication {stage}: Community-Based Flood Monitoring and Emergency Response '
                     'Coordination for Coastal Municipalities Using Distributed Sensors and Real-Time Analytics')
            app = self.ready_app(title, stage)
            for entry in app.faculty_roster:
                person = next(f for f in (self.p1, self.p2, self.p3, self.p4, self.p5)
                              if f.pk == entry['faculty_id'])
                entry['name'] = f'{person.name}, MSIT, PhD'
            app.documenter = 'Morgan Cruz'
            app.proponents += [{'name': 'Toni Garcia'}, {'name': 'Sam Lopez,'}]
            app.save(update_fields=['proponents', 'documenter', 'faculty_roster'])
            self.assert_locked(app)
            self.assertEqual(self.endorse(app, date=f'2030-12-{day}').status_code, 200)
            self.assert_locked(app)
            for assignment in app.panel_assignments.exclude(position='adviser'):
                record_panel_decision(app, assignment.panelist.user, 'approved',
                    file_obj=SimpleUploadedFile('vote.png', _png(), content_type='image/png'),
                    signature_consent=True)
                self.assert_locked(app)
            department_head_recommend_application(app, self.head, signature_consent=True)
            self.assert_locked(app)
            dean_final_approve_application(app, self.dean, signature_consent=True)
            review = f'/api/review-document/application/{app.pk}/1/'
            self.client.force_authenticate(self.outsider.user)
            for url in (review, f'/api/applications/{app.pk}/form/'):
                self.assertEqual(self.client.get(url).status_code, 403)
            prefix = '' if stage == 'concept' else stage + '-'
            self.assertEqual(self.client.post(f'/api/{prefix}application-docx/', {'application_id': app.pk}).status_code, 403)
            self.client.force_authenticate(self.student)
            response = self.client.get(review)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Cache-Control'], 'no-store')
            import fitz
            content = b''.join(response.streaming_content)
            with fitz.open(stream=content, filetype='pdf') as pdf:
                self.assertEqual(len(pdf), 1)
                printed = ' '.join(pdf[0].get_text().split())
                for value in (app.research_title, 'Morgan Cruz', 'Dana Head', 'Dee Dean',
                              'Name and Signature of Adviser', *(m['name'] for m in app.faculty_roster)):
                    self.assertIn(value, printed)
                lines = [pdf[0].search_for(p['name'].rstrip(','))[-1].y0 for p in app.proponents]
                self.assertTrue(all(b > a for a, b in zip(lines, lines[1:])))
                self.assertNotIn('Sam Lopez,', pdf[0].get_text())
                # Panel signatures plus adviser, department head and dean sign-off fields.
                self.assertGreaterEqual(sum(len(page.get_image_info()) for page in pdf),
                                        app.panel_assignments.exclude(position='adviser').count() + 3)
            text = pdf_text(content)
            self.assertIn(f'DECEMBER {day}, 2030 @ 9AM', text)
            self.assertIn('Room 101', text)
            self.assertNotIn('UNSIGNED', text)
            for actor, scope in ((self.student, 'mine'), (self.head, 'department'), (self.dean, 'all')):
                self.client.force_authenticate(actor)
                rows = _body(self.client.get(f'/api/applications/?scope={scope}&stage={stage}'))
                self.assertTrue(rows[0]['schedule']['published'] and rows[0]['signed_form_ready'])
            for actor in (self.p1.user, self.p2.user, self.p3.user, self.p4.user, self.p5.user):
                self.client.force_authenticate(actor)
                rows = _body(self.client.get('/api/panel/schedule/'))
                self.assertEqual(sum(r['application_id'] == app.pk and r['published'] for r in rows), 1)
            for action in ('adviser_endorsed', 'dh_recommended', 'dean_approved'):
                rec = app.approval_records.get(action=action)
                app.approval_records.filter(pk=rec.pk).update(signature='')
                self.assert_locked(app)
                rec.save(update_fields=['signature'])
            vote = app.panel_approvals.first()
            vote.signature = ''
            vote.save(update_fields=['signature'])
            self.assert_locked(app)

    def test_return_and_revision_revoke_schedule_preserving_snapshots(self):
        app = self.ready_app('Returned defense')
        self.assertEqual(self.endorse(app).status_code, 200)
        self.panel_approve_all(app)
        department_head_recommend_application(app, self.head, signature_consent=True)
        dean_final_approve_application(app, self.dean, approved=False, comments='Revise')
        self.assertFalse(app.adviser_endorsed_at or app.panel_review_completed_at or app.dh_recommended_at)
        self.assertFalse(app.schedules.filter(is_active=True).exists())
        self.assert_locked(app)
        self.client.force_authenticate(self.student)
        base = f'/api/applications/{app.pk}/'
        self.assertEqual(self.client.post(base+'revise/').status_code, 200)
        app.refresh_from_db()
        self.assertEqual(app.current_attempt, 2)
        self.assertTrue(app.approval_records.get(attempt=1, action='adviser_endorsed').signature)
        self.assertFalse(app.approval_records.filter(attempt=2).exists())
        self.assertEqual(self.client.get(f'/api/review-document/application/{app.pk}/1/').status_code, 404)
        self.assert_locked(app)
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.post(base+'submit/').status_code, 200)
        self.assertEqual(self.endorse(app, attempt=1).status_code, 409)
        self.assertEqual(self.endorse(app, attempt=2, date='').status_code, 400)
        self.assertEqual(self.endorse(app, attempt=2, date='2031-03-04').status_code, 200)
        self.assert_locked(app)
        self.assertFalse(app.panel_approvals.filter(attempt=2, status='approved').exists())
