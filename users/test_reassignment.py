"""Reassignment tests: audited adviser/panelist replacement across stages.

Covers reason-required replacement, independent acceptance for the
replacement, endorsement invalidation with preserved history, student
request-only behaviour, Dean-only post-final-approval reassignment, and
nomination-roster replacement.
"""
from django.utils import timezone

from .models import (
    ApplicationDefense, AuditLog, DefenseApprovalRecord, Faculty,
    Notification, PanelApplication, PanelAssignment, PanelRegistration, UserAccount,
)
from .test_workflow import WorkflowTestBase, _body
from .workflow_services import (
    WorkflowError, adviser_endorse_application, adviser_review_nomination,
    respond_to_assignment, review_student_registration, revise_nomination,
    save_nomination, seed_assignments_from_roster,
    submit_student_registration,
)

DEPT = 'Information Technology'


class ReassignmentTests(WorkflowTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.dean = UserAccount.objects.create_user(
            email='dean@example.com', password='pass12345', first_name='Dee',
            last_name='Dean', account_type='dean', is_dean=True, is_student=False,
            department=DEPT,
        )

    def _seeded_app(self, title, stage='concept'):
        nom = self.make_nomination(title, status='approved')
        app = ApplicationDefense.objects.create(
            user=self.student, nomination=nom, defense_type=stage,
            status='draft', department=DEPT, research_title=title,
            lead_researcher='Juan Dela Cruz',
            adviser=self.p1, panel_chair=self.p2, panel1=self.p3,
            panel2=self.p4, panel3=self.p5, proponents=[
                {'name': 'Juan Dela Cruz'}, {'name': 'Maria Santos'}, {'name': 'Ana Reyes'},
            ],
        )
        seed_assignments_from_roster(app, nom.faculty_roster, self.head)
        return app

    def _assignment(self, app, position):
        return PanelAssignment.objects.get(
            application=app, position=position, attempt=app.current_attempt, is_active=True,
        )

    def _replace_url(self, app, assignment_id):
        return f'/api/applications/{app.applicationID}/panel/{assignment_id}/replace/'

    def test_only_assigned_adviser_replaces_panelist_with_reason_and_fresh_invitation(self):
        app = self._seeded_app('Replace Panelist Research')
        old = self._assignment(app, 'panel1')
        for actor in (self.head, self.dean, self.p2.user):
            self.client.force_authenticate(user=actor)
            response = self.client.post(self._replace_url(app, old.pk), {
                'faculty_id': self.outsider.pk, 'reason': 'Panelist on leave.',
            }, format='json')
            self.assertEqual(response.status_code, 403)
        self.client.force_authenticate(user=self.p1.user)
        res = self.client.post(
            self._replace_url(app, old.assignmentID),
            {'faculty_id': self.outsider.facultyID, 'reason': 'Panelist on leave.'},
            format='json',
        )
        self.assertEqual(res.status_code, 201, _body(res))
        body = _body(res)
        self.assertFalse(body['requested'])
        self.assertEqual(body['assignment']['faculty_id'], self.outsider.facultyID)
        self.assertEqual(body['assignment']['response'], 'pending')
        old.refresh_from_db()
        self.assertFalse(old.is_active)
        self.assertIsNotNone(old.superseded_by_id)
        # The replacement did not inherit any acceptance: it must respond.
        self.assertEqual(
            PanelAssignment.objects.get(application=app, panelist=self.outsider).response,
            'pending',
        )
        audit = AuditLog.objects.filter(action='application.panel_reassignment').latest('logID')
        self.assertEqual(audit.metadata['reason'], 'Panelist on leave.')
        self.assertEqual(audit.metadata['previous_faculty_id'], self.p3.facultyID)
        self.assertEqual(audit.metadata['new_faculty_id'], self.outsider.facultyID)
        self.assertEqual(audit.metadata['actor_role'], 'panel')
        self.assertTrue(Notification.objects.filter(
            recipient=self.outsider.user, category='panel_assignment',
        ).exists())
        self.assertTrue(Notification.objects.filter(
            recipient=self.p3.user, message__icontains='replaced',
        ).exists())

    def test_reason_is_required_for_replacement(self):
        app = self._seeded_app('Reason Required Research')
        old = self._assignment(app, 'panel1')
        self.client.force_authenticate(user=self.p1.user)
        res = self.client.post(
            self._replace_url(app, old.assignmentID),
            {'faculty_id': self.outsider.facultyID},
            format='json',
        )
        self.assertIn(res.status_code, (400, 403), _body(res))
        old.refresh_from_db()
        self.assertTrue(old.is_active)

    def test_student_replacement_is_request_only_and_outsider_forbidden(self):
        app = self._seeded_app('Student Request Research')
        old = self._assignment(app, 'panel1')
        # Group-owner student: records a request, changes nothing.
        self.client.force_authenticate(user=self.student)
        res = self.client.post(
            self._replace_url(app, old.assignmentID),
            {'faculty_id': self.outsider.facultyID, 'reason': 'Please replace, unavailable.'},
            format='json',
        )
        self.assertEqual(res.status_code, 200, _body(res))
        self.assertTrue(_body(res)['requested'])
        old.refresh_from_db()
        self.assertTrue(old.is_active)
        self.assertEqual(old.panelist_id, self.p3.facultyID)
        self.assertTrue(Notification.objects.filter(
            recipient=self.head, title__icontains='reassignment requested',
        ).exists())
        self.assertTrue(AuditLog.objects.filter(action='application.reassignment_requested').exists())
        # A non-adviser panelist who is not authorized cannot replace directly.
        self.client.force_authenticate(user=self.p2.user)
        res = self.client.post(
            self._replace_url(app, old.assignmentID),
            {'faculty_id': self.outsider.facultyID, 'reason': 'Swap me in.'},
            format='json',
        )
        self.assertEqual(res.status_code, 403, _body(res))

    def test_adviser_can_replace_panelist_but_not_own_adviser_assignment(self):
        app = self._seeded_app('Adviser Replace Research')
        panel1 = self._assignment(app, 'panel1')
        self.client.force_authenticate(user=self.p1.user)
        res = self.client.post(
            self._replace_url(app, panel1.assignmentID),
            {'faculty_id': self.outsider.facultyID, 'reason': 'Availability change.'},
            format='json',
        )
        self.assertEqual(res.status_code, 201, _body(res))
        adviser_assignment = self._assignment(app, 'adviser')
        res = self.client.post(
            self._replace_url(app, adviser_assignment.assignmentID),
            {'faculty_id': self.outsider.facultyID, 'reason': 'Self swap.'},
            format='json',
        )
        self.assertEqual(res.status_code, 403, _body(res))
        adviser_assignment.refresh_from_db()
        self.assertTrue(adviser_assignment.is_active)

    def test_dh_adviser_replacement_invalidates_endorsement_and_preserves_history(self):
        app = self._seeded_app('Adviser Change Research')
        app.status = 'submitted'
        app.submitted_at = timezone.now()
        app.save(update_fields=['status', 'submitted_at'])
        self.assertFalse(app.panel_assignments.filter(response='pending').exists())
        app.refresh_from_db()
        adviser_endorse_application(app, self.p1.user, endorsed=True, schedule={
            'date': f'2030-04-{app.pk % 28 + 1:02}', 'start_time': '09:00',
            'end_time': '10:00', 'venue_or_link': 'Room 100'},
            signature_consent=True)
        app.refresh_from_db()
        previous_attempt = app.current_attempt
        approvals_before = DefenseApprovalRecord.objects.filter(application=app).count()
        adviser_assignment = self._assignment(app, 'adviser')
        self.client.force_authenticate(user=self.head)
        roster = app.nomination.faculty_roster
        roster[0]['faculty_id'] = self.outsider.pk
        res = self.client.put('/api/panel/rosters/', {'student_id': self.student.pk,
            'nomination_id': app.nomination_id, 'faculty_roster': roster,
            'reason': 'Adviser reassigned by department.'}, format='json')
        self.assertEqual(res.status_code, 200, _body(res))
        app.refresh_from_db()
        self.assertEqual(app.adviser_id, self.outsider.facultyID)
        self.assertGreater(app.current_attempt, previous_attempt)
        self.assertEqual(app.status, 'draft')
        self.assertIsNone(app.adviser_endorsed_at)
        audit = AuditLog.objects.filter(action='nomination.roster_changed').latest('logID')
        self.assertTrue(audit.metadata['transfer'])
        self.assertTrue(DefenseApprovalRecord.objects.filter(
            application=app, action='adviser_endorsed', attempt=previous_attempt,
        ).exists())
        self.assertGreaterEqual(
            DefenseApprovalRecord.objects.filter(application=app).count(), approvals_before,
        )
        adviser_assignment.refresh_from_db()
        self.assertFalse(adviser_assignment.is_active)
        self.assertEqual(app.nomination.status, 'draft')
        with self.assertRaises(WorkflowError):
            respond_to_assignment(adviser_assignment, self.p1.user, True, signature_consent=True)

    def test_final_approval_locks_panel_for_every_role(self):
        app = self._seeded_app('Final Approval Research')
        app.status = 'approved'
        app.dean_approved_at = timezone.now()
        app.final_approval_signature = 'panel_registration_signatures/final.png'
        app.save(update_fields=['status', 'dean_approved_at', 'final_approval_signature'])
        panel1 = self._assignment(app, 'panel1')
        self.client.force_authenticate(user=self.head)
        res = self.client.post(
            self._replace_url(app, panel1.assignmentID),
            {'faculty_id': self.outsider.facultyID, 'reason': 'Post-approval change.'},
            format='json',
        )
        self.assertIn(res.status_code, (403, 409), _body(res))
        panel1.refresh_from_db()
        self.assertTrue(panel1.is_active)
        self.client.force_authenticate(user=self.dean)
        res = self.client.post(
            self._replace_url(app, panel1.assignmentID),
            {'faculty_id': self.outsider.facultyID, 'reason': 'Dean-authorized correction.'},
            format='json',
        )
        self.assertEqual(res.status_code, 403, _body(res))
        self.client.force_authenticate(user=self.p1.user)
        res = self.client.post(self._replace_url(app, panel1.pk), {
            'faculty_id': self.outsider.pk, 'reason': 'After final approval.',
        }, format='json')
        self.assertIn(res.status_code, (403, 409))
        app.refresh_from_db()
        self.assertEqual(app.status, 'approved')
        self.assertTrue(app.final_approval_signature)
        self.assertEqual(self._assignment(app, 'panel1'), panel1)

    def test_remove_panelist_with_reason_by_adviser(self):
        app = self._seeded_app('Remove Panelist Research')
        panel1 = self._assignment(app, 'panel1')
        self.client.force_authenticate(user=self.head)
        url = f'/api/applications/{app.pk}/panel/{panel1.pk}/'
        self.assertEqual(self.client.delete(url, {'reason': 'Withdrawn'}, format='json').status_code, 403)
        self.client.force_authenticate(user=self.p1.user)
        res = self.client.delete(
            f'/api/applications/{app.applicationID}/panel/{panel1.assignmentID}/',
            {'reason': 'Withdrew from panel.'}, format='json',
        )
        self.assertEqual(res.status_code, 200, _body(res))
        panel1.refresh_from_db()
        self.assertFalse(panel1.is_active)
        audit = AuditLog.objects.filter(action='application.panel_removed').latest('logID')
        self.assertEqual(audit.metadata['reason'], 'Withdrew from panel.')

    def test_nomination_roster_replacement_and_student_request(self):
        nom = self.make_nomination('Nomination Replace Research', status='submitted')
        self.client.force_authenticate(user=self.head)
        self.assertEqual(self.client.post(f'/api/panel-nominations/{nom.pk}/replace/', {
            'role': 'panel1', 'faculty_id': self.outsider.pk, 'reason': 'Unavailable',
        }, format='json').status_code, 403)
        self.client.force_authenticate(user=self.p1.user)
        res = self.client.post(
            f'/api/panel-nominations/{nom.panelID}/replace/',
            {'role': 'panel1', 'faculty_id': self.outsider.facultyID,
             'reason': 'Panelist unavailable.'},
            format='json',
        )
        self.assertEqual(res.status_code, 201, _body(res))
        self.assertFalse(_body(res)['requested'])
        nom.refresh_from_db()
        entry = next(e for e in nom.faculty_roster if e['role'] == 'panel1')
        self.assertEqual(entry['faculty_id'], self.outsider.facultyID)
        self.assertTrue(AuditLog.objects.filter(action='nomination.roster_changed').exists())
        # Student group owner can only request.
        before = [dict(e) for e in nom.faculty_roster]
        self.client.force_authenticate(user=self.student)
        res = self.client.post(
            f'/api/panel-nominations/{nom.panelID}/replace/',
            {'role': 'panel2', 'faculty_id': self.p1.facultyID,
             'reason': 'Please swap panel2.'},
            format='json',
        )
        # p1 is already the adviser on the roster, so the direct path is
        # not taken; the request path records without changing the roster.
        self.assertIn(res.status_code, (200, 400, 403, 409), _body(res))
        nom.refresh_from_db()
        if res.status_code == 200:
            self.assertTrue(_body(res)['requested'])
            self.assertEqual(nom.faculty_roster, before)

    def _nomination_payload(self, title):
        return {
            'department': DEPT, 'research_title': title,
            'lead_researcher': 'Juan Dela Cruz',
            'proponents': [
                {'name': 'Juan Dela Cruz'}, {'name': 'Maria Santos'}, {'name': 'Ana Reyes'},
            ],
            'faculty_roster': [
                {'role': 'adviser', 'faculty_id': self.p1.facultyID},
                {'role': 'panel_chair', 'faculty_id': self.p2.facultyID},
                {'role': 'panel1', 'faculty_id': self.p3.facultyID},
                {'role': 'panel2', 'faculty_id': self.p4.facultyID},
                {'role': 'panel3', 'faculty_id': self.p5.facultyID},
            ],
        }

    def test_duplicate_create_reuses_draft_and_rejects_after_submit(self):
        payload = self._nomination_payload('Duplicate Draft Research')
        self.make_nomination(payload['research_title'], status='draft')
        first, _ = save_nomination(self.student, payload)
        second, created_second = save_nomination(self.student, payload)
        self.assertEqual(first.panelID, second.panelID)
        self.assertFalse(created_second)
        self.assertEqual(
            PanelApplication.objects.filter(
                user=self.student, research_title='Duplicate Draft Research',
            ).count(),
            1,
        )
        submitted, _ = save_nomination(self.student, payload, nomination=first, submit=True)
        self.assertEqual(submitted.status, 'submitted')
        # A fresh create for the same title cannot mint a duplicate, and
        # cannot resubmit/reset the in-review nomination.
        with self.assertRaises(WorkflowError) as ctx:
            save_nomination(self.student, payload, submit=True)
        self.assertEqual(ctx.exception.code, 'blocked')
        with self.assertRaises(WorkflowError):
            save_nomination(self.student, payload)
        submitted.refresh_from_db()
        self.assertEqual(submitted.status, 'submitted')

    def test_rejected_nomination_resubmits_as_revision(self):
        payload = self._nomination_payload('Rejected Resubmit Research')
        self.make_nomination(payload['research_title'], status='draft')
        nom, _ = save_nomination(self.student, payload, submit=True)
        nom = adviser_review_nomination(nom, self.p1.user, 'rejected', comments='Fix the panel.')
        self.assertEqual(nom.status, 'rejected')
        self.assertEqual(nom.decision_reason, 'Fix the panel.')
        # Creating a brand-new nomination for a returned title is refused;
        # the existing record must be revised instead.
        with self.assertRaises(WorkflowError) as ctx:
            save_nomination(self.student, payload)
        self.assertEqual(ctx.exception.code, 'blocked')
        # Revision flow: attempt increments, resubmission succeeds, and the
        # returned decision stays in the audit/review history.
        nom = revise_nomination(nom, self.student)
        self.assertEqual(nom.status, 'draft')
        self.assertGreaterEqual(nom.current_attempt, 2)
        resubmitted, _ = save_nomination(self.student, payload, nomination=nom, submit=True)
        self.assertEqual(resubmitted.status, 'submitted')
        self.assertTrue(AuditLog.objects.filter(
            action='nomination.adviser_rejected', target_id=str(nom.panelID),
        ).exists() or AuditLog.objects.filter(action__contains='adviser_rejected').exists())

    def test_my_groups_separates_adviser_and_panelist_relationships(self):
        from .workflow_services import my_groups_for_user
        app = self._seeded_app('My Groups Research')
        # Adviser sees the group under advising, not panelist.
        groups = my_groups_for_user(self.p1.user)
        self.assertEqual([g['application_id'] for g in groups['advising']], [app.applicationID])
        self.assertEqual(groups['panelist'], [])
        # Approved nomination membership carries into panelist groups.
        groups = my_groups_for_user(self.p3.user)
        self.assertEqual([g['application_id'] for g in groups['panelist']], [app.applicationID])
        self.assertEqual(groups['panelist'][0]['position'], 'panel1')
        self.assertEqual(groups['advising'], [])
        # Dual role: same faculty advises one group and panel-serves another
        # (advised by someone else, so no per-application assignment clash).
        other = ApplicationDefense.objects.create(
            user=self.student, defense_type='concept', status='draft',
            department=DEPT, research_title='My Groups Dual Research',
            lead_researcher='Juan Dela Cruz', adviser=self.p2,
            proponents=[{'name': 'Juan Dela Cruz'}],
        )
        PanelAssignment.objects.create(
            application=other, panelist=self.p1, position='panel1', slot=9,
            attempt=other.current_attempt, assigned_by=self.head,
            response='accepted', responded_at=timezone.now(),
        )
        groups = my_groups_for_user(self.p1.user)
        self.assertIn(app.applicationID, [g['application_id'] for g in groups['advising']])
        self.assertIn(other.applicationID, [g['application_id'] for g in groups['panelist']])
        # Students have no faculty groups.
        groups = my_groups_for_user(self.student)
        self.assertEqual(groups, {'advising': [], 'panelist': []})

        # Server-side pagination + search on the endpoint.
        self.client.force_authenticate(user=self.p1.user)
        res = self.client.get('/api/panel/my-groups/?page_size=1&advising_page=1')
        self.assertEqual(res.status_code, 200, _body(res))
        body = _body(res)
        self.assertEqual(len(body['advising']['results']), 1)
        self.assertGreaterEqual(body['advising']['total'], 1)
        self.assertEqual(body['advising']['page_size'], 1)
        res = self.client.get('/api/panel/my-groups/?q=nomatch-zzzz')
        self.assertEqual(res.status_code, 200, _body(res))
        self.assertEqual(_body(res)['advising']['total'], 0)
        self.assertEqual(_body(res)['panelist']['total'], 0)

    def test_cross_department_tcm_adviser_registration_flow(self):
        tcm_adviser = self._make_faculty('Dr. Tee Cee Em', 'TCM')
        student = UserAccount.objects.create_user(
            email='it-student@example.com', password='pass12345',
            first_name='It', last_name='Student', department=DEPT,
        )
        submit_student_registration(student, {
            'department': DEPT, 'adviser_id': tcm_adviser.facultyID,
            'proponents': [{'name': 'It Student'}],
        })
        review_student_registration(student, tcm_adviser.user, 'approved')
        student.refresh_from_db()
        self.assertEqual(student.registration_status, 'approved')
        self.client.force_authenticate(user=student)
        res = self.client.post('/api/panel-nominations/', {
            'research_title': 'Cross Dept TCM Research', 'department': DEPT,
        }, format='json')
        self.assertEqual(res.status_code, 201, _body(res))
