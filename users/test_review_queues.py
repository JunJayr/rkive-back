"""Coverage for personal review queues, panel eligibility and reconciliation."""
from io import BytesIO, StringIO
from importlib import import_module

from django.apps import apps
from django.core.management import call_command
from django.core.files.base import ContentFile
from django.utils import timezone

from .models import (
    AuditLog, DefenseApprovalRecord, Notification, PanelAssignment, PanelRegistration,
    PendingRegistration, PanelApproval, UserAccount,
)
from .services import get_faculty_profile
from .test_workflow import WorkflowTestBase, _body
from .workflow_services import (
    WorkflowError, panel_registration_eligibility, reconcile_admin_created_panel_registrations,
)


class PanelEligibilityTests(WorkflowTestBase):
    def _create(self, actor, email, account_type='panel', department='Information Technology'):
        self.client.force_authenticate(user=actor)
        return self.client.post('/api/list-users/', {
            'first_name': 'New', 'last_name': 'Panel', 'email': email,
            'password': 'pass12345', 'repassword': 'pass12345',
            'account_type': account_type, 'department': department,
            'activation_required': False,
        }, format='json')

    def test_admin_created_panel_account_is_approved_with_admin_created_source(self):
        response = self._create(self.admin, 'admin-panel@example.com')
        self.assertEqual(response.status_code, 201, _body(response))
        user = UserAccount.objects.get(email='admin-panel@example.com')
        reg = PanelRegistration.objects.get(user=user)
        self.assertEqual(reg.status, 'approved')
        self.assertEqual(reg.registration_source, 'ADMIN_CREATED')
        self.assertEqual(reg.reviewed_by_id, self.admin.userID)
        eligibility = panel_registration_eligibility(user)
        self.assertTrue(eligibility['eligible'])
        self.assertTrue(eligibility['is_admin_created'])
        self.assertEqual(eligibility['state'], 'approved')
        self.assertTrue(AuditLog.objects.filter(
            action='panel_registration.admin_created', target_id=str(reg.registrationID),
        ).exists())
        self.assertTrue(AuditLog.objects.filter(
            action='panel_registration.approved', target_id=str(reg.registrationID),
            metadata__approval_method='admin_account_creation',
        ).exists())

    def test_admin_role_assignment_provisions_panel_registration(self):
        target = UserAccount.objects.create_user(
            email='promoted-panel@example.com', password='pass12345',
            first_name='Pro', last_name='Moted', department='Information Technology',
        )
        self.client.force_authenticate(user=self.admin)
        response = self.client.put(
            f'/api/list-users/{target.userID}/', {'account_type': 'panel'}, format='json',
        )
        self.assertEqual(response.status_code, 200, _body(response))
        reg = PanelRegistration.objects.get(user=target)
        self.assertEqual(reg.status, 'approved')
        self.assertEqual(reg.registration_source, 'ADMIN_CREATED')
        self.assertTrue(panel_registration_eligibility(target)['eligible'])

    def test_department_head_created_panel_account_still_needs_approval(self):
        response = self._create(self.head, 'head-panel@example.com')
        self.assertEqual(response.status_code, 201, _body(response))
        user = UserAccount.objects.get(email='head-panel@example.com')
        self.assertFalse(PanelRegistration.objects.filter(user=user).exists())
        eligibility = panel_registration_eligibility(user)
        self.assertFalse(eligibility['eligible'])
        self.assertFalse(eligibility['is_admin_created'])
        self.assertTrue(eligibility['requires_approval'])

    def test_inactive_account_is_suspended_not_eligible(self):
        advisor = self.p1.user
        self.assertTrue(panel_registration_eligibility(advisor)['eligible'])
        advisor.is_active = False
        advisor.save(update_fields=['is_active'])
        eligibility = panel_registration_eligibility(advisor)
        self.assertFalse(eligibility['eligible'])
        self.assertEqual(eligibility['state'], 'suspended')
        self.assertIn('inactive', eligibility['message'].lower())

    def test_user_role_and_profile_expose_eligibility(self):
        self.client.force_authenticate(user=self.p1.user)
        role = _body(self.client.get('/api/user-role/'))
        self.assertTrue(role['panel_registration_approved'])
        self.assertTrue(role['can_accept_panel_invitations'])
        self.assertTrue(role['panel_registration_eligibility']['eligible'])
        profile = _body(self.client.get('/api/profile/'))
        self.assertTrue(profile['panel_registration_eligibility']['eligible'])


class PanelRegistrationReconciliationTests(WorkflowTestBase):
    def _panel(self, email, active=True):
        user = UserAccount.objects.create_user(
            email=email, password='pass12345', first_name='Legacy', last_name='Panel',
            account_type='panel', is_faculty=True, is_student=False,
            department='Information Technology', is_active=active,
        )
        return user, get_faculty_profile(user)

    def _evidence(self, user, faculty, account_type='panel'):
        return AuditLog.objects.create(
            actor=self.admin, action='user.create', target_type='users.useraccount',
            target_id=str(user.userID),
            metadata={'account_type': account_type, 'faculty_roster_id': faculty.facultyID},
        )

    def test_reconciliation_is_evidence_based_idempotent_and_never_approves_ineligible(self):
        verified, verified_faculty = self._panel('legacy-verified@example.com')
        evidence = self._evidence(verified, verified_faculty)

        inactive, inactive_faculty = self._panel('legacy-inactive@example.com', active=False)
        self._evidence(inactive, inactive_faculty)

        public, public_faculty = self._panel('legacy-public@example.com')
        self._evidence(public, public_faculty)
        PendingRegistration.objects.create(
            kind='panel', email=public.email, password_hash='pbkdf2_sha256$irrelevant',
            status='rejected', decision_reason='Declined by Department Head.',
        )

        ambiguous, _faculty = self._panel('legacy-ambiguous@example.com')

        dry = reconcile_admin_created_panel_registrations(actor=self.admin, apply=False)
        self.assertEqual(dry['summary']['would_create'], 1)
        self.assertEqual(dry['summary']['ambiguous'], 1)
        self.assertFalse(PanelRegistration.objects.filter(user=verified).exists())
        self.assertEqual(
            {row['user_id'] for row in dry['skipped']}, {inactive.userID, public.userID},
        )

        applied = reconcile_admin_created_panel_registrations(actor=self.admin, apply=True)
        self.assertEqual(applied['summary']['created'], 1)
        reg = PanelRegistration.objects.get(user=verified)
        self.assertEqual(reg.status, 'approved')
        self.assertEqual(reg.registration_source, 'ADMIN_CREATED')
        self.assertEqual(reg.reviewed_by_id, self.admin.userID)
        self.assertFalse(PanelRegistration.objects.filter(user__in=[inactive, public, ambiguous]).exists())
        self.assertTrue(AuditLog.objects.filter(
            action='panel_registration.reconciled', target_id=str(reg.registrationID),
            metadata__evidence_audit_id=evidence.logID,
        ).exists())

        again = reconcile_admin_created_panel_registrations(actor=self.admin, apply=True)
        self.assertEqual(again['summary']['created'], 0)
        self.assertEqual(PanelRegistration.objects.filter(user=verified).count(), 1)

    def test_reconciliation_skips_returned_registration_history(self):
        user, faculty = self._panel('legacy-returned@example.com')
        self._evidence(user, faculty)
        AuditLog.objects.create(
            actor=self.admin, action='panel_registration.rejected',
            target_type='users.panelregistration', target_id='999',
            metadata={'user_id': user.userID, 'reason': 'Returned by Department Head.'},
        )
        report = reconcile_admin_created_panel_registrations(actor=self.admin, apply=True)
        self.assertFalse(PanelRegistration.objects.filter(user=user).exists())
        self.assertTrue(any(row['user_id'] == user.userID for row in report['skipped']))

    def test_reconciliation_requires_admin_actor(self):
        with self.assertRaises(WorkflowError):
            reconcile_admin_created_panel_registrations(actor=self.head, apply=False)

    def test_management_command_dry_run_does_not_write(self):
        user, faculty = self._panel('legacy-command@example.com')
        self._evidence(user, faculty)
        output = StringIO()
        call_command('reconcile_panel_registrations', stdout=output)
        self.assertIn('DRY RUN', output.getvalue())
        self.assertFalse(PanelRegistration.objects.filter(user=user).exists())

    def test_admin_endpoint_is_admin_only(self):
        self.client.force_authenticate(user=self.head)
        self.assertEqual(self.client.get('/api/panel-registrations/reconcile/').status_code, 403)
        self.client.force_authenticate(user=self.admin)
        response = self.client.get('/api/panel-registrations/reconcile/')
        self.assertEqual(response.status_code, 200, _body(response))
        self.assertTrue(_body(response)['dry_run'])


class InvitationResponseTests(WorkflowTestBase):
    def _app_with_assignment(self, faculty):
        app = self.make_app('final', status='submitted')
        assignment = PanelAssignment.objects.create(
            application=app, panelist=faculty, position='panel1',
            attempt=app.current_attempt, response='pending', assigned_by=self.head,
        )
        return app, assignment

    def test_decline_requires_reason_persists_and_cannot_repeat(self):
        app, assignment = self._app_with_assignment(self.p2)
        empty = self.respond(assignment, accept=False, reason='   ')
        self.assertEqual(empty.status_code, 400, _body(empty))
        self.assertEqual(_body(empty)['code'], 'reason_required')

        declined = self.respond(assignment, accept=False, reason='Schedule conflict')
        self.assertEqual(declined.status_code, 200, _body(declined))
        assignment.refresh_from_db()
        self.assertEqual(assignment.response, 'declined')
        self.assertEqual(assignment.response_reason, 'Schedule conflict')
        self.assertIsNotNone(assignment.responded_at)
        self.assertTrue(Notification.objects.filter(
            recipient=self.student, category='panel_response',
        ).exists())

        repeat = self.respond(assignment, accept=False, reason='Again')
        self.assertEqual(repeat.status_code, 400, _body(repeat))
        self.assertEqual(_body(repeat)['code'], 'invalid')
        assignment.refresh_from_db()
        self.assertEqual(assignment.response_reason, 'Schedule conflict')

    def test_accept_requires_approved_registration(self):
        _app, assignment = self._app_with_assignment(self.p3)
        PanelRegistration.objects.filter(user=self.p3.user).delete()
        blocked = self.respond(assignment, accept=True)
        self.assertEqual(blocked.status_code, 400, _body(blocked))
        self.assertEqual(_body(blocked)['code'], 'panel_registration_required')
        assignment.refresh_from_db()
        self.assertEqual(assignment.response, 'pending')


class ReviewQueueTests(WorkflowTestBase):
    def test_one_review_per_attempt_from_nomination_through_final(self):
        title = 'Membership across defenses'
        nomination = self.make_nomination(title, status='submitted')
        dean = UserAccount.objects.create_user(email='workflow-dean@example.com', password='pass12345',
            first_name='Workflow', last_name='Dean', account_type='dean', is_dean=True, is_student=False)
        self._give_signature(dean)
        voters = (self.p2, self.p3, self.p4, self.p5)

        def post(user, path, **payload):
            self.client.force_authenticate(user=user)
            response = self.client.post('/api/' + path, payload, format='multipart')
            self.assertIn(response.status_code, (200, 201), _body(response))
            return _body(response)

        url = f'panel-nominations/{nomination.pk}/'
        self.assertEqual(self.counts(self.p1)['nominations'], 1)
        invited = post(self.p1.user, url + 'adviser-review/', signature_consent=True, decision='approved')
        self.assertEqual(len(invited['panel_invitations']), len(voters))
        self.assertEqual(self.counts(self.p1)['nominations'], 0)
        concept = nomination.defenses.get()
        self.assertEqual(self.respond(concept.panel_assignments.get(position='adviser')).status_code, 403)
        self.accept_all(concept)
        post(self.head, url + 'department-head-review/', signature_consent=True, decision='approved')
        self.assertEqual(nomination.decisions.filter(role='endorsement').count(), 1)
        self.assertEqual(nomination.decisions.filter(decision='accepted').count(), len(voters))
        for stage in ('concept', 'proposal', 'final'):
            self.client.force_authenticate(user=self.student)
            created = self.client.post('/api/applications/', {
                'stage': stage, 'department': nomination.department, 'research_title': title,
                'lead_researcher': 'Juan Dela Cruz', 'proponents': nomination.proponents,
                'place_defense': 'Room 101', 'datetime_defense': '2026-12-20T09:00',
            }, format='json')
            self.assertEqual(created.status_code, 201, _body(created))
            app_id = _body(created)['application_id']
            path = f'applications/{app_id}/'
            for attempt in (1, 2):
                submit = post(self.student, path + 'submit/')
                self.assertEqual(submit['attempt'], attempt)
                self.assertEqual(submit['panel_confirmations']['count'], len(voters))
                self.assertFalse(submit['panel_confirmations']['approved'])
                self.assertFalse(submit['panel_confirmations']['pending'])
                self.assertEqual(self.counts(self.p1)[stage], 1)
                self.assertEqual(_body(self.client.get('/api/panel/invitations/?include_history=1')), [])
                self.assertEqual(self.counts(self.p2)[stage], 0)
                if attempt == 2:
                    self.client.force_authenticate(user=self.p1.user)
                    stale = self.client.post('/api/' + path + 'endorse/', {'attempt': 1}, format='json')
                    self.assertEqual(stale.status_code, 409)
                post(self.p1.user, path + 'endorse/', signature_consent=True, endorsed=True, attempt=attempt,
                     date=f'2031-01-{app_id % 28 + 1:02}', start_time='09:00', end_time='10:00',
                     venue_or_link='Room 101')
                self.assertEqual(self.counts(self.p1)[stage], 0)
                self.assertEqual(_body(self.client.get('/api/panel/evaluations/?tab=pending'))['count'], 0)
                self.assertEqual(self.client.post('/api/' + path + 'approve/', {}, format='multipart').status_code, 403)
                self.assertNotEqual(self.client.post('/api/' + path + 'endorse/', {}, format='json').status_code, 200)
                self.assertEqual(DefenseApprovalRecord.objects.filter(
                    application_id=app_id, attempt=attempt, action='adviser_endorsed').count(), 1)
                self.assertEqual(Notification.objects.filter(recipient=self.p1.user,
                    metadata__application_id=app_id, category='application_review').count(), attempt)
                self.assertEqual(self.counts(self.p2)[stage], 1)
                post(self.p2.user, path + 'approve/', signature_consent=True, attempt=attempt)
                self.assertEqual(self.counts(self.p2)[stage], 0)
                if attempt == 1:
                    post(self.p3.user, path + 'revision/', reason='Update the schedule')
                    revised = post(self.student, path + 'revise/')
                    self.assertIsNone(revised['schedule'])
                    self.assertFalse(revised['datetime_defense'])
                    self.assertFalse(revised['adviser_endorsed_at'])
                    self.assertFalse(revised['panel_review_completed_at'])
                    self.assertFalse(revised['panel_confirmations']['approved'])
                    self.assertTrue(any(d['has_signature'] for d in revised['approvals']))
            for member in voters[1:]:
                result = post(member.user, path + 'approve/', signature_consent=True, attempt=2)['application']
            self.assertTrue(result['panel_confirmations']['all_approved'])
            self.assertEqual(len(result['panel_confirmations']['approved']), len(voters))
            post(self.head, path + 'recommend/', signature_consent=True, approved=True)
            final = post(dean, path + 'final-approve/', signature_consent=True, approved=True)
            self.assertEqual(final['status'], 'approved')
            self.assertTrue(final['signed_form_ready'])
        self.assertEqual(Notification.objects.filter(recipient=self.p1.user, category='panel_assignment').count(), 0)
        self.assertFalse(Notification.objects.filter(recipient=self.p1.user, title='Application ready for panel review').exists())
        for voter in voters:
            self.assertEqual(Notification.objects.filter(recipient=voter.user, category='panel_assignment').count(), 1)

    def test_reconcile_existing_membership_preserves_direct_invitations_and_history(self):
        reconcile = import_module('users.migrations.0023_assignment_membership').reconcile_membership
        nom = self.make_nomination('Migration')
        app = self.make_app('proposal', title=nom.research_title, nomination=nom,
                            nomination_status=None, adviser=self.p1, pre_endorsed=False)
        adviser = PanelAssignment.objects.create(application=app, panelist=self.p1, position='adviser')
        chair = PanelAssignment.objects.create(application=app, panelist=self.p2, position='panel_chair')
        direct = PanelAssignment.objects.create(application=app, panelist=self.outsider, position='extra')
        notice = Notification.objects.create(recipient=self.p1.user, title='Defense panel assignment',
            category='panel_assignment', metadata={'assignment_id': adviser.pk})
        historical = PanelAssignment.objects.create(application=app, panelist=self.p4, position='panel2',
            response='accepted', responded_at=timezone.now(), is_active=False)
        for _ in range(2):
            reconcile(apps, None)
        for row in (adviser, chair, direct, notice):
            row.refresh_from_db()
        self.assertEqual(adviser.response, 'assigned')
        self.assertTrue(notice.is_dismissed)
        self.assertEqual((chair.source, chair.response, chair.responded_at), ('roster', 'accepted', None))
        self.assertEqual(direct.response, 'pending')
        self.assertEqual(self.counts(self.outsider)['nominations'], 1)
        self.assertEqual(self.counts(self.outsider)['proposal'], 0)
        self.assertEqual(self.counts(self.p2)['proposal'], 0)
        self.assertEqual(self.counts(self.p1)['proposal'], 0)
        self.assertEqual(PanelAssignment.objects.get(pk=historical.pk).responded_at, historical.responded_at)

    def replace_declined(self, nom, member, replacement):
        nom.refresh_from_db()
        roster = [{**row, 'faculty_id': replacement.pk} if row['faculty_id'] == member.panelist_id
                  else row for row in nom.faculty_roster]
        self.client.force_authenticate(user=self.p1.user)
        response = self.client.put('/api/panel/rosters/', {'nomination_id': nom.pk, 'student_id': nom.user_id,
            'faculty_roster': roster, 'reason': 'Panelist declined'}, format='json')
        self.assertEqual(response.status_code, 200, _body(response))
        self.assertEqual(_body(response)['status'], 'draft')

    def test_late_member_decline_during_reendorsement(self):
        nom = self.make_nomination('Late decline', status='submitted')
        url = f'/api/panel-nominations/{nom.pk}/'

        def endorse(attempt):
            self.client.force_authenticate(user=self.p1.user)
            return self.client.post(url + 'adviser-review/', {
            'signature_consent': 'true',
                'decision': 'approved', 'attempt': attempt,
            }, format='json')

        self.assertEqual(endorse(1).status_code, 200)
        app = nom.defenses.get()
        second = self._make_faculty('Dr. Extra Member', self.head.department)
        for attempt, (position, replacement) in enumerate([('panel1', self.outsider), ('panel2', second)], 1):
            member = app.panel_assignments.get(position=position, is_active=True)
            pending = app.panel_assignments.get(position='panel3', is_active=True)
            self.assertEqual(self.respond(member, False, 'Conflict').status_code, 200)
            self.replace_declined(nom, member, replacement)
            self.client.force_authenticate(user=self.student)
            response = self.client.post(url + 'submit/', {}, format='json')
            self.assertEqual(response.status_code, 200, _body(response))
            self.assertNotEqual(self.respond(pending, False, 'Late').status_code, 200)
            self.assertFalse(app.panel_assignments.filter(is_active=True).exists())
            self.assertNotEqual(endorse(attempt).status_code, 200)
            if attempt == 1:
                self.assertEqual(endorse(2).status_code, 200)
                self.assertNotEqual(self.respond(pending).status_code, 200)
        self.assertEqual(endorse(3).status_code, 200)
        self.assertEqual(app.panel_assignments.filter(is_active=True, response='pending').count(), 4)
        self.assertTrue(app.panel_assignments.filter(panelist=second, position='panel2').exists())
        self.assertTrue(app.panel_assignments.filter(panelist=self.outsider, position='panel1').exists())

    def test_students_resubmit_declined_slots_and_reset_all_acceptances(self):
        nom = self.make_nomination('Replacement cycle', status='submitted')
        url = f'/api/panel-nominations/{nom.pk}/'

        def post(user, path, **body):
            self.client.force_authenticate(user=user)
            return self.client.post(url + path + '/', body, format='json')

        self.assertEqual(post(self.p1.user, 'adviser-review', decision='approved', signature_consent=True).status_code, 200)
        app = nom.defenses.get()
        accepted = app.panel_assignments.get(position='panel1')
        self.assertEqual(self.respond(accepted).status_code, 200)
        accepted.refresh_from_db()
        stamp = accepted.responded_at
        for attempt, replacement in enumerate([self.outsider, self.p2], 2):
            chair = app.panel_assignments.get(position='panel_chair', is_active=True)
            self.assertEqual(self.respond(chair, False, 'Unavailable').status_code, 200)
            nom.refresh_from_db()
            self.assertEqual(nom.status, 'replacement_required')
            choices = {str(chair.pk): replacement.pk}
            self.assertEqual(post(self.other_student, 'submit', replacements=choices).status_code, 403)
            self.assertEqual(post(self.student, 'submit', replacements=choices).status_code, 403)
            self.assertTrue(Notification.objects.filter(recipient=self.p1.user, title='Panel replacement needed').exists())
            self.assertEqual(post(self.head, 'department-head-review', decision='approved', signature_consent=True).status_code, 400)
            self.replace_declined(nom, chair, replacement)
            result = post(self.student, 'submit')
            self.assertEqual(result.status_code, 200, _body(result))
            self.assertEqual(_body(result)['attempt'], attempt)
            self.assertEqual(_body(result)['status'], 'submitted')
            self.assertFalse(app.panel_assignments.filter(is_active=True).exists())
            self.assertEqual(_body(result)['panel_invitations'], [])
            self.assertIsNone(_body(result)['adviser_approved_at'])
            self.assertIsNone(_body(result)['department_head_approved_at'])
            self.assertEqual(self.counts(self.p3)['nominations'], 0)
            self.assertTrue(any(d['comments'] == 'Unavailable' for d in _body(result)['submission_history']))
            self.assertEqual(self.counts(replacement)['nominations'], 0)
            self.assertGreaterEqual(self.counts(self.p1)['nominations'], 1)
            self.assertNotEqual(post(self.student, 'submit', replacements=choices).status_code, 200)
            self.assertEqual(post(self.p1.user, 'adviser-review', decision='approved', signature_consent=True).status_code, 200)
            self.assertEqual(self.counts(replacement)['nominations'], 1)
            self.assertEqual(app.panel_assignments.filter(is_active=True).count(), 5)
            accepted.refresh_from_db()
            self.assertFalse(accepted.is_active)
            self.assertEqual(accepted.responded_at, stamp)
            self.assertEqual(app.panel_assignments.filter(is_active=True, response='pending',
                                                          responded_at=None).count(), 4)
            self.assertEqual(self.counts(self.p3)['nominations'], 1)
            self.assertNotEqual(post(self.head, 'department-head-review', decision='approved', signature_consent=True).status_code, 200)
            self.assertEqual(self.respond(app.panel_assignments.get(position='panel1', is_active=True)).status_code, 200)
        self.assertEqual(nom.defenses.count(), 1)
        self.assertEqual(app.panel_assignments.filter(response='declined', response_reason='Unavailable', is_active=False).count(), 2)
        app.refresh_from_db()
        self.accept_all(app)
        self.assertEqual(post(self.head, 'department-head-review', decision='approved', signature_consent=True).status_code, 200)

    def test_review_returns_restart_the_whole_roster_and_preserve_signed_history(self):
        nom = self.make_nomination('Review returns', status='submitted')
        url = f'/api/panel-nominations/{nom.pk}/'

        def post(user, path, **body):
            self.client.force_authenticate(user=user)
            response = self.client.post(url + path + '/', body, format='json')
            self.assertEqual(response.status_code, 200, _body(response))
            return _body(response)

        self.p2.user.signature.save('chair.png', self.signature())
        post(self.p1.user, 'adviser-review', decision='approved', signature_consent=True)
        app = nom.defenses.get()
        self.accept_all(app)
        signed = nom.decisions.get(role='panel_chair')
        self.assertTrue(signed.signature)
        self.p2.user.signature.save('new.png', self.signature(color=(255, 0, 0)))
        post(self.head, 'department-head-review', decision='revision_required', comments='Revise title')
        for attempt in (2, 3):
            post(self.student, 'revise')
            row = post(self.student, 'submit')
            self.assertEqual(row['attempt'], attempt)
            self.assertEqual(row['status_label'], 'Pending Adviser Endorsement')
            self.assertEqual(row['panel_invitations'], [])
            self.assertFalse(row['ready_for_department_head'])
            self.assertTrue(any(d['comments'] == 'Revise title' for d in row['submission_history']))
            if attempt == 2:
                post(self.p1.user, 'adviser-review', decision='rejected', comments='Please correct')
        post(self.p1.user, 'adviser-review', decision='approved', signature_consent=True, attempt=3)
        app.refresh_from_db()
        self.assertEqual(app.panel_assignments.filter(is_active=True, response='pending').count(), 4)
        self.accept_all(app)
        post(self.head, 'department-head-review', decision='approved', signature_consent=True, attempt=3)
        self.assertEqual(nom.decisions.get(pk=signed.pk).signature, signed.signature)
        self.assertNotEqual(nom.decisions.get(role='panel_chair', attempt=3).signature, signed.signature)

    def test_archive_restore_and_delete_are_personal_and_attempt_scoped(self):
        student = self._student('rejected', self.p1)
        student.registration_reason = 'Incomplete group'
        student.save()
        self.client.force_authenticate(user=self.p1.user)
        listing = '/api/registration/student/?scope=assigned'
        url = '/api/review-visibility/'
        token = _body(self.client.get(listing))[0]['review_token']
        def change(action):
            return self.client.post(url, {'token': token, 'action': action}, format='json')
        self.assertEqual(_body(change('archive')), {token: 'archive'})
        self.client.force_authenticate(user=self.p2.user)
        self.assertEqual(_body(self.client.get(url)), {})
        self.assertEqual(change('delete').status_code, 403)
        self.client.force_authenticate(user=self.p1.user)
        self.assertEqual(_body(change('restore')), {})
        self.assertEqual(_body(change('delete')), {token: 'delete'})
        student.refresh_from_db()
        self.assertEqual(student.registration_reason, 'Incomplete group')
        student.registration_status = 'submitted'
        student.registration_attempts += 1
        student.save()
        self.assertNotIn('review_token', _body(self.client.get(listing))[0])
        self.assertEqual(self.counts(self.p1)['registrations'], 1)

    def test_document_preview_checks_role_and_attempt(self):
        from docx import Document
        nomination = self.make_nomination('Preview', status='submitted')
        buf = BytesIO()
        doc = Document()
        doc.add_paragraph('Review copy')
        doc.save(buf)
        nomination.docx_file.save('queue.docx', ContentFile(buf.getvalue()))
        url = f'/api/review-document/nomination/{nomination.pk}/{nomination.current_attempt}/'
        self.client.force_authenticate(user=self.outsider.user)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_authenticate(user=self.p1.user)
        self.assertEqual(_body(self.client.get(url + '?preview=1'))['text'], 'Review copy')
        response = self.client.get(url)
        self.assertEqual(b''.join(response.streaming_content), buf.getvalue())
        nomination.current_attempt += 1
        nomination.save()
        self.assertEqual(self.client.get(url).status_code, 404)

    def _student(self, status, adviser, attempts=1):
        return UserAccount.objects.create_user(
            email=f'queue-{status}@example.com', password='pass12345',
            first_name='Queue', last_name=status.title(),
            department='Information Technology',
            registration_status=status, registration_adviser=adviser,
            registration_attempts=attempts,
            registration_approved_at=timezone.now() if status == 'approved' else None,
            registration_submitted_at=timezone.now(),
        )

    def counts(self, faculty):
        self.client.force_authenticate(user=faculty.user)
        response = self.client.get('/api/review-queue-counts/')
        self.assertEqual(response.status_code, 200, _body(response))
        return _body(response)

    def test_registration_resubmission_and_scope(self):
        student = self._student('submitted', self.p1)
        self.assertEqual(self.counts(self.p1)['registrations'], 1)
        self.assertEqual(self.counts(self.p2)['registrations'], 0)
        student.registration_status = 'revision_required'
        student.save()
        self.assertEqual(self.counts(self.p1)['registrations'], 0)
        student.registration_status = 'submitted'
        student.registration_attempts += 1
        student.save()
        self.assertEqual(self.counts(self.p1)['registrations'], 1)
        self.assertEqual(self.client.post('/api/review-queue-clear/').status_code, 404)

    def test_new_attempt_is_not_hidden_by_previous_review_or_another_panelist(self):
        app = self.make_app('proposal', status='panel_review', current_attempt=2)
        PanelAssignment.objects.create(application=app, panelist=self.p2, position='panel1',
                                       attempt=2, response='accepted', assigned_by=self.head)
        PanelApproval.objects.create(application=app, panelist=self.p2, attempt=1, status='approved')
        PanelApproval.objects.create(application=app, panelist=self.p3, attempt=2, status='approved')
        self.assertEqual(self.counts(self.p2)['proposal'], 1)
        url = '/api/panel/evaluations/?stage=proposal&full=1&tab='
        self.assertEqual(_body(self.client.get(url + 'pending'))['count'], 1)
        PanelApproval.objects.create(application=app, panelist=self.p2, attempt=2,
                                     status='rejected', reason='Missing appendix')
        self.assertEqual(self.counts(self.p2)['proposal'], 0)
        self.assertEqual(_body(self.client.get(url + 'pending'))['count'], 0)
        history = _body(self.client.get(url + 'completed'))['results']
        self.assertEqual({r['decision'] for r in history}, {'approved', 'rejected'})
        self.assertIn('Missing appendix', [r['reason'] for r in history])

    def test_invitation_counts_move_to_history(self):
        app = self.make_app('final', status='submitted')
        invitation = PanelAssignment.objects.create(application=app, panelist=self.p2,
            position='panel1', attempt=app.current_attempt, response='pending', assigned_by=self.head)
        self.assertEqual(self.counts(self.p2)['nominations'], 1)
        self.assertEqual(self.respond(invitation, accept=False, reason='Conflict').status_code, 200)
        self.assertEqual(self.counts(self.p2)['nominations'], 0)
        rows = _body(self.client.get('/api/panel/invitations/?include_history=1'))
        self.assertEqual(rows[0]['response_reason'], 'Conflict')
        self.assertFalse(rows[0]['can_respond'])
        self.assertEqual(rows[0]['application']['research_title'], app.research_title)

    def test_nomination_and_invitation_counts_follow_personal_roles(self):
        nomination = self.make_nomination('Queue scope', status='submitted')
        self.assertEqual(self.counts(self.p2)['nominations'], 0)
        self.assertEqual(self.counts(self.p1)['nominations'], 1)
        url = f'/api/panel-nominations/{nomination.pk}/'
        approved = self.client.post(url + 'adviser-review/', {'signature_consent': 'true', 'decision': 'approved'}, format='json')
        self.assertEqual(approved.status_code, 200, _body(approved))
        self.assertEqual(self.counts(self.p2)['nominations'], 1)
        self.assertEqual(self.counts(self.p2)['concept'], 0)
        self.accept_all(nomination.defenses.get())
        self.client.force_authenticate(user=self.head)
        returned = self.client.post(url + 'department-head-review/', {
            'decision': 'revision_required', 'comments': 'Update the roster',
        }, format='json')
        self.assertEqual(returned.status_code, 200, _body(returned))
        head = _body(self.client.get('/api/panel-nominations/?scope=department'))[0]
        self.assertEqual(head['my_reviews'][0]['reason'], 'Update the roster')
        self.assertEqual(self.counts(self.p1)['nominations'], 0)
        adviser = _body(self.client.get('/api/panel-nominations/?scope=adviser'))[0]
        self.assertEqual(adviser['status'], 'revision_required')
        self.assertEqual(adviser['my_reviews'][0]['decision'], 'approved')
        self.assertTrue(adviser['my_approval'])

    def test_endorsement_returns_to_queue_after_resubmission(self):
        app = self.make_app('concept', status='submitted', adviser=self.p1, pre_endorsed=False)
        assignment = PanelAssignment.objects.create(application=app, panelist=self.p1,
            position='adviser', attempt=app.current_attempt, response='pending', assigned_by=self.head)
        self.assertEqual(self.counts(self.p1)['concept'], 1)
        self.assertEqual(self.respond(assignment).status_code, 403)
        self.assertEqual(_body(self.client.get('/api/panel/invitations/?include_history=1')), [])
        self.assertEqual(self.counts(self.p1)['concept'], 1)
        response = self.client.post(f'/api/applications/{app.pk}/endorse/', {
            'endorsed': False, 'comments': 'Update methods',
        }, format='json')
        self.assertEqual(response.status_code, 200, _body(response))
        self.assertEqual(self.counts(self.p1)['concept'], 0)
        app.refresh_from_db()
        app.current_attempt += 1
        app.status = 'submitted'
        app.save()
        PanelAssignment.objects.create(application=app, panelist=self.p1, position='adviser',
            attempt=app.current_attempt, response='accepted', assigned_by=self.head)
        self.assertEqual(self.counts(self.p1)['concept'], 1)
        row = _body(self.client.get('/api/applications/?scope=endorsements&stage=concept'))[0]
        self.assertEqual(row['action'], 'adviser_endorse')
        self.assertEqual(row['my_reviews'][0]['reason'], 'Update methods')
        self.assertNotEqual(row['my_reviews'][0]['attempt'], row['attempt'])

