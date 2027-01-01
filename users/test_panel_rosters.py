from django.utils import timezone

from .models import ApplicationDefense, AuditLog, Notification, PanelApplication, PanelRegistration
from .test_workflow import WorkflowTestBase, _body
from .workflow_services import (
    adviser_review_nomination, department_head_review_nomination, seed_assignments_from_roster,
    student_registration_gate,
)


class PanelRosterTests(WorkflowTestBase):
    def setUp(self):
        super().setUp()
        self.student.registration_adviser = self.p1
        self.student.registration_reviewed_by = self.p1.user
        self.student.registration_status = 'approved'
        self.student.registration_legacy_exempt = False
        self.student.save()
        self.entries = [{'role': role, 'faculty_id': faculty.pk} for role, faculty in (
            ('adviser', self.p1), ('panel_chair', self.p2), ('panel1', self.p3), ('panel2', self.p4))]

    def manage(self, actor, nom=None, entries=None, **extra):
        self.client.force_authenticate(user=actor)
        return self.client.put('/api/panel/rosters/', {
            'student_id': self.student.pk, 'nomination_id': nom.pk if nom else None,
            'faculty_roster': entries if entries is not None else self.entries, **extra,
        }, format='json')

    def test_department_monitor_groups_stages_and_limits_record_fields(self):
        url = '/api/registration/student/?scope=department&include=groups'
        self.student.registration_proponents.create(name='Juan Dela Cruz', student_number='2023-123', is_lead=True)
        self.client.force_authenticate(user=self.head)
        row, = self.client.get(url).data
        self.assertEqual(row['stage'], 'Registration')
        self.assertEqual(row['members'][0]['student_number'], '2023-123')
        nom = self.make_nomination('Crop monitoring')
        self.make_nomination('Other department', department='Computer Science')
        for stage in ['concept', 'proposal']:
            ApplicationDefense.objects.create(user=self.student, nomination=nom, department=self.head.department,
                                              research_title=nom.research_title, defense_type=stage)
        row, = self.client.get(url).data
        self.assertEqual(row['stage'], 'Proposal Defense')
        self.assertEqual(row['title'], nom.research_title)
        self.assertEqual(row['chair'], self.p2.name)
        self.assertEqual(row['panel'], [self.p3.name, self.p4.name, self.p5.name])
        self.assertEqual(len(row['members']), 3)
        self.assertNotIn('email', row['members'][0])
        self.client.force_authenticate(user=self.other_head)
        self.assertEqual(self.client.get(url).data, [])
        self.client.force_authenticate(user=self.p1.user)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_registration_nomination_and_accepted_panel_share_one_group(self):
        def rows(actor):
            self.client.force_authenticate(user=actor)
            return _body(self.client.get('/api/panel/students/'))['results']

        url = f'/api/panel/rosters/?student_id={self.student.pk}'
        self.assertEqual(rows(self.p1.user)[0]['status'], 'awaiting_submission')
        self.assertEqual(len(_body(self.client.get(url))), 1)
        nomination = self.make_nomination('Unified list', status='submitted')
        self.assertEqual(rows(self.p1.user)[0]['id'], f'group-{self.student.pk}-{nomination.pk}')
        adviser_review_nomination(nomination, self.p1.user, 'approved', signature_consent=True)
        self.assertEqual(rows(self.p2.user), [])
        self.assertEqual(_body(self.client.get(url)), [])
        self.accept_all(nomination.defenses.get())
        for actor in (self.p1.user, self.p2.user):
            group, = rows(actor)
            self.assertEqual(group['stage'], 'panel_nomination')
            self.assertEqual(group['id'], nomination.defenses.get().pk)
        department_head_review_nomination(nomination, self.head, 'approved', signature_consent=True)
        for actor in (self.p1.user, self.p2.user):
            group, = rows(actor)
            self.assertEqual(group['stage'], 'concept')

    def test_adviser_renames_only_active_forms_and_restarts_review(self):
        nom = self.make_nomination('Names', status='submitted')
        adviser_review_nomination(nom, self.p1.user, 'approved', signature_consent=True)
        app = nom.defenses.get()
        completed = ApplicationDefense.objects.create(user=self.student, nomination=nom,
            status='approved', defense_type='proposal', adviser=self.p1, proponents=app.proponents)
        old = [p['name'] for p in app.proponents]
        payload = {'attempt': app.current_attempt, 'previous_names': old, 'names': ['New Name', *old[1:]]}
        url = f'/api/panel/students/{app.pk}/'
        for actor in [self.student, self.head, self.p2.user]:
            self.client.force_authenticate(user=actor)
            self.assertEqual(self.client.patch(url, payload, format='json').status_code, 403)
        self.client.force_authenticate(user=self.p1.user)
        response = self.client.patch(url, payload, format='json')
        self.assertEqual(response.status_code, 204, response.data)
        for form in [app, nom]:
            form.refresh_from_db()
            self.assertEqual(form.status, 'draft')
            self.assertEqual(form.form_data['proponents'][0]['name'], 'New Name')
        completed.refresh_from_db()
        self.assertEqual(completed.proponents[0]['name'], old[0])
        self.assertEqual(self.client.patch(url, payload, format='json').status_code, 409)

    def test_nomination_export_embeds_decision_snapshots(self):
        from docx import Document
        from .workflow_services import render_panel_nomination_docx
        title = ('Community-Based Flood Monitoring and Emergency Response Coordination for Coastal '
                 'Municipalities Using Distributed Sensors and Real-Time Geospatial Analytics')
        nom = self.make_nomination(title, status='submitted')
        for entry, faculty in zip(nom.faculty_roster, (self.p1, self.p2, self.p3, self.p4, self.p5)):
            entry['name'] = faculty.name + ', MSIT, PhD'
        nom.proponents += [{'name': 'Lourdes A. Martinez'}, {'name': 'Ellis Mae V. Rivera'}]
        nom.save(update_fields=['faculty_roster', 'proponents'])
        adviser_review_nomination(nom, self.p1.user, 'approved', signature_consent=True)
        self.accept_all(nom.defenses.get())
        department_head_review_nomination(nom, self.head, 'approved', signature_consent=True)
        path, _, _ = render_panel_nomination_docx(self.student, {}, nom)
        table = Document(path).tables[0]
        header = next(i for i, row in enumerate(table.rows) if row.cells[3].text.strip() == 'Signature')
        for row in table.rows[header + 1:header + 6]:
            self.assertTrue(row.cells[3]._tc.xpath('.//w:drawing'))
        self.assertTrue(table.rows[-1].cells[0]._tc.xpath('.//w:drawing'))
        import fitz
        self.client.force_authenticate(self.student)
        response = self.client.post('/api/panel-docx/', {'nomination_id': nom.pk}, format='json')
        self.assertEqual(response['Content-Type'], 'application/pdf')
        with fitz.open(stream=b''.join(response.streaming_content), filetype='pdf') as pdf:
            self.assertEqual(len(pdf), 1)
            printed = ' '.join(pdf[0].get_text().split())
            self.assertIn(title, printed)
            for entry in nom.faculty_roster:
                self.assertIn(entry['name'], printed)
            names = ', '.join(p['name'] for p in nom.proponents)
            self.assertIn(f'Research Proponents: {names} Lead Researcher:', printed)
            self.assertAlmostEqual(pdf[0].search_for('Name and Signature of Department Chair')[0].x0,
                                   pdf[0].search_for('Approved:')[0].x0, delta=5)
            self.assertAlmostEqual(pdf[0].search_for('Dana Head')[0].x0,
                                   pdf[0].search_for('Approved:')[0].x0, delta=5)
            self.assertGreaterEqual(sum(len(page.get_image_info()) for page in pdf), 5)

    def test_permissions_registration_only_group_and_transfer(self):
        self.client.force_authenticate(user=self.p1.user)
        groups = _body(self.client.get('/api/panel/rosters/'))
        self.assertEqual([g['student_id'] for g in groups], [self.student.pk])
        for actor in (self.student, self.head, self.other_head, self.p2.user, self.admin):
            self.assertEqual(self.manage(actor).status_code, 403)
        self.assertEqual(self.manage(self.p1.user, entries=self.entries[:3]).status_code, 400)
        self.assertEqual(self.manage(self.p1.user, entries=self.entries + [
            {'role': 'panel3', 'faculty_id': self.p2.pk}]).status_code, 400)
        PanelRegistration.objects.filter(user=self.p5.user).update(status='rejected')
        self.assertEqual(self.manage(self.p1.user, entries=self.entries + [
            {'role': 'panel3', 'faculty_id': self.p5.pk}]).status_code, 400)
        self.entries.append({'role': 'panel3', 'faculty_id': self.outsider.pk})
        response = self.manage(self.p1.user)
        self.assertEqual(response.status_code, 200, _body(response))
        nom = PanelApplication.objects.get(user=self.student)
        self.assertEqual(nom.panel3_id, self.outsider.pk)
        self.assertTrue(Notification.objects.filter(recipient=self.student, title='Panel roster updated').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.outsider.user, title='Panel roster updated').exists())
        transfer = [{'role': 'adviser', 'faculty_id': self.p5.pk}, *self.entries[1:]]
        PanelRegistration.objects.filter(user=self.p5.user).update(status='approved')
        self.assertEqual(self.manage(self.head, nom, transfer[:-1], reason='Move').status_code, 403)
        self.assertEqual(self.manage(self.p1.user, nom, transfer, reason='Move').status_code, 403)
        self.assertEqual(self.manage(self.head, nom, transfer).status_code, 400)
        self.assertEqual(self.manage(self.head, nom, transfer, reason='Move').status_code, 200)
        self.assertEqual(self.manage(self.p1.user, nom).status_code, 403)
        self.assertEqual(_body(self.client.get('/api/panel/rosters/')), [])
        self.assertEqual(self.manage(self.p5.user, nom, transfer).status_code, 200)
        self.client.force_authenticate(user=self.p1.user)
        self.assertEqual(self.client.post(f'/api/panel-nominations/{nom.pk}/replace/', {
            'role': 'panel1', 'faculty_id': self.p4.pk, 'reason': 'Former adviser',
        }, format='json').status_code, 403)
        self.student.refresh_from_db()
        self.assertTrue(student_registration_gate(self.student)[0])
        self.assertEqual(self.student.registration_reviewed_by_id, self.p1.user_id)

    def test_student_cannot_choose_faculty_or_submit_incomplete_roster(self):
        self.client.force_authenticate(user=self.student)
        data = {'research_title': 'Student title', 'proponents': [{'name': 'Student'}],
                'faculty_roster': self.entries, 'adviser': self.outsider.pk}
        response = self.client.post('/api/panel-nominations/', data, format='json')
        self.assertEqual(response.status_code, 201, _body(response))
        nom = PanelApplication.objects.get(user=self.student)
        self.assertEqual(nom.adviser_id, self.p1.pk)
        self.assertIsNone(nom.panel1_id)
        url = f'/api/panel-nominations/{nom.pk}/'
        self.assertEqual(self.client.post(url + 'submit/', {}, format='json').status_code, 400)
        self.assertEqual(self.manage(self.p1.user, nom).status_code, 200)
        self.client.force_authenticate(user=self.student)
        response = self.client.patch(url, {'faculty_roster': [], 'panel_chair': self.outsider.pk}, format='json')
        self.assertEqual(response.status_code, 200)
        nom.refresh_from_db()
        self.assertEqual(nom.panel_chair_id, self.p2.pk)
        self.assertEqual(nom.research_title, 'Student title')
        self.assertEqual(self.client.post(url + 'submit/', {}, format='json').status_code, 200)

    def test_adviser_created_blank_draft_is_reused_by_student(self):
        response = self.manage(self.p1.user)
        self.assertEqual(response.status_code, 200, _body(response))
        nomination_id = _body(response)['nomination_id']
        self.assertEqual(_body(response)['research_title'], '')
        self.assertEqual(self.manage(self.p1.user, PanelApplication.objects.get(pk=nomination_id),
                                     attempt=99, reason='stale').status_code, 409)
        self.client.force_authenticate(user=self.student)
        response = self.client.post('/api/panel-nominations/', {
            'research_title': 'Student supplied title', 'lead_researcher': 'Juan Dela Cruz',
            'lead_contactno': '09171234567',
            'proponents': [{'name': 'Juan Dela Cruz'}, {'name': 'Maria Santos'}],
            'faculty_roster': [{'role': 'adviser', 'faculty_id': self.outsider.pk}],
            'adviser': self.outsider.pk,
        }, format='json')
        self.assertEqual(response.status_code, 201, _body(response))
        nom = PanelApplication.objects.get(user=self.student)
        self.assertEqual(nom.pk, nomination_id)
        self.assertEqual(PanelApplication.objects.filter(user=self.student).count(), 1)
        self.assertEqual(nom.research_title, 'Student supplied title')
        self.assertEqual(nom.adviser_id, self.p1.pk)
        self.assertEqual(nom.panel2_id, self.p4.pk)
        self.assertEqual(nom.lead_researcher, 'Juan Dela Cruz')
        self.assertEqual(nom.form_data.get('lead_contactno'), '09171234567')
        self.assertEqual(self.client.post(f'/api/panel-nominations/{nom.pk}/submit/').status_code, 200)

    def test_pending_registration_student_appears_in_roster_groups(self):
        from django.contrib.auth.hashers import make_password

        from .models import PendingRegistration
        from .workflow_services import review_pending_registration

        pending = PendingRegistration.objects.create(
            kind='student', first_name='New', last_name='Student', email='new.student@example.com',
            password_hash=make_password('pass12345'), department=self.head.department,
            adviser=self.p1, status='submitted', submitted_at=timezone.now(),
            proponents=[{'name': 'New Student', 'email': 'new.student@example.com', 'is_lead': True}],
        )
        review_pending_registration(pending, self.p1.user, 'approved')
        pending.refresh_from_db()
        student = pending.created_user
        self.client.force_authenticate(user=self.p1.user)
        groups = _body(self.client.get('/api/panel/rosters/'))
        self.assertIn(student.pk, [group['student_id'] for group in groups])
        group = next(group for group in groups if group['student_id'] == student.pk)
        self.assertEqual(group['nomination_id'], None)
        self.assertEqual([entry['role'] for entry in group['faculty_roster']], ['adviser'])

    def test_prefill_across_renamed_stages_preserves_drafts(self):
        nom = self.make_nomination('Original', status='submitted')
        nom.form_data = {'lead_contactno': '09123456789', 'place_defense': 'Never copy'}
        nom.save()
        adviser_review_nomination(nom, self.p1.user, 'approved', signature_consent=True)
        concept = nom.defenses.get()
        self.assertEqual(concept.lead_contactno, '09123456789')
        self.assertEqual(concept.proponents[1]['email'], 'maria@example.com')
        self.assertFalse(concept.place_defense)
        self.accept_all(concept)
        department_head_review_nomination(nom, self.head, 'approved', signature_consent=True)
        self.client.force_authenticate(user=self.student)
        previous = concept
        for stage in ('proposal', 'final'):
            previous.research_title = 'Approved before ' + stage
            previous.lead_contactno = '09876543210'
            previous.proponents = [{'name': stage, 'email': stage + '@example.com'}]
            previous.status = 'approved'
            previous.approved_at = timezone.now()
            previous.pdf_file = 'old.pdf'
            previous.datetime_defense = '2026-12-21T09:00'
            previous.place_defense = 'Old venue'
            previous.documenter = 'Old documenter'
            previous.save()
            stages = _body(self.client.get('/api/workflow/status/'))['stages']
            prefill = next(item for item in stages if item['key'] == stage)['prefill']
            self.assertEqual(prefill['research_title'], previous.research_title)
            payload = {'stage': stage, 'nomination_id': nom.pk,
                       'research_title': '', 'lead_contactno': '', 'proponents': []}
            response = self.client.post('/api/applications/', payload, format='json')
            self.assertEqual(response.status_code, 201, _body(response))
            draft = ApplicationDefense.objects.get(pk=_body(response)['application_id'])
            self.assertEqual(draft.proponents[0]['email'], stage + '@example.com')
            self.assertEqual(draft.lead_contactno, previous.lead_contactno)
            self.assertEqual(draft.status, 'draft')
            self.assertFalse(any((draft.approved_at, draft.place_defense, draft.datetime_defense,
                                  draft.pdf_file, draft.documenter, draft.adviser_endorsed_at)))
            self.assertFalse(draft.panel_approvals.exists())
            self.assertEqual(self.client.patch(f'/api/applications/{draft.pk}/', {
                'research_title': 'Edited', 'lead_contactno': '', 'faculty_roster': [],
            }, format='json').status_code, 200)
            self.assertEqual(self.client.post('/api/applications/', payload, format='json').status_code, 201)
            draft.refresh_from_db()
            previous.refresh_from_db()
            self.assertEqual(draft.research_title, 'Edited')
            self.assertEqual(draft.lead_contactno, '')
            self.assertEqual(draft.adviser_id, self.p1.pk)
            self.assertEqual(previous.research_title, 'Approved before ' + stage)
            previous = draft

    def test_roster_reapproval_reuses_unfinished_stage_only(self):
        nom = self.make_nomination('History')
        concept = ApplicationDefense.objects.create(user=self.student, nomination=nom, defense_type='concept',
            research_title='Concept', status='approved', faculty_roster=nom.faculty_roster, pdf_file='original.pdf',
            final_approval_signature='original.png', approved_at=timezone.now())
        proposal = ApplicationDefense.objects.create(user=self.student, nomination=nom, defense_type='proposal',
            research_title='Student edit', status='draft', faculty_roster=nom.faculty_roster, adviser=self.p1)
        seed_assignments_from_roster(proposal, nom.faculty_roster)
        self.assertEqual(self.manage(self.p1.user, nom).status_code, 400)
        response = self.manage(self.p1.user, nom, reason='Smaller panel')
        self.assertEqual(response.status_code, 200, _body(response))
        nom.refresh_from_db()
        proposal.refresh_from_db()
        self.assertEqual(nom.status, 'draft')
        self.assertEqual(proposal.research_title, 'Student edit')
        self.assertEqual(len(proposal.faculty_roster), 4)
        self.assertFalse(proposal.panel_assignments.filter(is_active=True).exists())
        self.assertTrue(AuditLog.objects.filter(action='nomination.roster_changed', metadata__reason='Smaller panel').exists())
        self.client.force_authenticate(user=self.student)
        self.assertEqual(self.client.post(f'/api/panel-nominations/{nom.pk}/submit/').status_code, 200)
        adviser_review_nomination(nom, self.p1.user, 'approved', signature_consent=True)
        proposal.refresh_from_db()
        self.assertEqual(proposal.research_title, 'Student edit')
        self.assertEqual(proposal.panel_assignments.filter(is_active=True, response='pending').count(), 3)
        self.accept_all(proposal)
        department_head_review_nomination(nom, self.head, 'approved', signature_consent=True)
        concept.refresh_from_db()
        self.assertEqual(nom.defenses.count(), 2)
        self.assertEqual((concept.status, concept.current_attempt, len(concept.faculty_roster)), ('approved', 1, 5))
        self.assertEqual((concept.pdf_file.name, concept.final_approval_signature.name), ('original.pdf', 'original.png'))
