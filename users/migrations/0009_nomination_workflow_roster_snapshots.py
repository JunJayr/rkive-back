"""Stateful Panel Nomination workflow and frozen defense faculty rosters.

Legacy PanelApplication rows are treated as already approved when they have no
explicit rejection, because the previous workflow allowed students to proceed
to Concept Defense without a nomination approval gate. Existing
ApplicationDefense rows receive a roster snapshot from their legacy faculty
fields so previously generated/approved forms keep the people they were
submitted with.
"""
from django.db import migrations, models


def _roster(faculty_map, ids):
    entries = []
    for role, label, faculty_id in ids:
        if not faculty_id:
            continue
        faculty = faculty_map.get(faculty_id)
        entries.append({
            'role': role,
            'label': label,
            'faculty_id': faculty_id,
            'name': getattr(faculty, 'name', '') if faculty else '',
            'title': getattr(faculty, 'title', '') if faculty else '',
        })
    return entries


def _proponents(obj):
    rows = []
    fields = ['co_researcher', 'co_researcher1', 'co_researcher2',
              'co_researcher3', 'co_researcher4']
    for field in fields:
        name = (getattr(obj, field, '') or '').strip()
        if name:
            rows.append({'name': name, 'email': '', 'user': None})
    return rows


def _norm(value):
    return (value or '').strip().casefold()


def backfill(apps, schema_editor):
    ContentType = apps.get_model('contenttypes', 'ContentType')
    PanelApplication = apps.get_model('users', 'PanelApplication')
    ApplicationDefense = apps.get_model('users', 'ApplicationDefense')
    Faculty = apps.get_model('users', 'Faculty')
    SubmissionReview = apps.get_model('users', 'SubmissionReview')

    faculty_map = {f.facultyID: f for f in Faculty.objects.all()}
    ct = None
    try:
        ct = ContentType.objects.get(app_label='users', model='panelapplication')
    except ContentType.DoesNotExist:
        pass

    legacy_roles = [
        ('adviser', 'Research Adviser', None),
        ('panel_chair', 'Panel Chair', None),
        ('panel1', 'Panel Member 1', None),
        ('panel2', 'Panel Member 2', None),
        ('panel3', 'Panel Member 3', None),
    ]

    for nomination in PanelApplication.objects.all().iterator():
        latest = None
        if ct is not None:
            latest = SubmissionReview.objects.filter(
                content_type=ct, object_id=nomination.panelID,
            ).order_by('-reviewed_at', '-reviewID').first()
        status = (latest.status if latest else '') or ''
        if status in ('approved', 'rejected', 'revision_required'):
            nomination.status = status
            if status == 'approved':
                nomination.approved_at = nomination.created_at
            else:
                nomination.decision_reason = latest.comments or ''
        else:
            # Legacy compatibility: no explicit rejection meant the group was
            # free to continue to defense, so preserve that behavior.
            nomination.status = 'approved'
            nomination.approved_at = nomination.created_at
        nomination.submitted_at = nomination.submitted_at or nomination.created_at
        if not nomination.proponents:
            nomination.proponents = _proponents(nomination)
        if not nomination.faculty_roster:
            ids = [
                ('adviser', 'Research Adviser', nomination.adviser_id),
                ('panel_chair', 'Panel Chair', nomination.panel_chair_id),
                ('panel1', 'Panel Member 1', nomination.panel1_id),
                ('panel2', 'Panel Member 2', nomination.panel2_id),
                ('panel3', 'Panel Member 3', nomination.panel3_id),
            ]
            nomination.faculty_roster = _roster(faculty_map, ids)
        nomination.save(update_fields=[
            'status', 'submitted_at', 'approved_at', 'decision_reason',
            'proponents', 'faculty_roster',
        ])

    nominations = list(PanelApplication.objects.filter(status='approved').order_by('created_at', 'panelID'))
    for app in ApplicationDefense.objects.all().iterator():
        if not app.faculty_roster:
            app.faculty_roster = _roster(faculty_map, [
                ('adviser', 'Research Adviser', app.adviser_id),
                ('panel_chair', 'Panel Chair', app.panel_chair_id),
                ('panel1', 'Panel Member 1', app.panel1_id),
                ('panel2', 'Panel Member 2', app.panel2_id),
                ('panel3', 'Panel Member 3', app.panel3_id),
            ])
        title = _norm(app.research_title)
        match = None
        for candidate in nominations:
            if candidate.user_id != app.user_id:
                continue
            candidate_title = _norm(candidate.research_title)
            if title and candidate_title and (candidate_title == title or title in candidate_title or candidate_title in title):
                match = candidate
        app.nomination = match
        app.save(update_fields=['faculty_roster', 'nomination'])


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0008_workflow_roles_assignments_schedules'),
    ]

    operations = [
        migrations.AddField(
            model_name='applicationdefense',
            name='nomination',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=models.SET_NULL,
                related_name='defenses', to='users.panelapplication',
            ),
        ),
        migrations.AddField(
            model_name='applicationdefense',
            name='faculty_roster',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='department',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='status',
            field=models.CharField(
                choices=[
                    ('draft', 'Draft'), ('submitted', 'Submitted'),
                    ('pending', 'Pending Review'), ('approved', 'Approved'),
                    ('rejected', 'Rejected'), ('revision_required', 'Revision Required'),
                ],
                db_index=True, default='draft', max_length=20,
            ),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='submitted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='approved_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='current_attempt',
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='decision_reason',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='proponents',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='faculty_roster',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='form_data',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='panelapplication',
            name='group_members',
            field=models.ManyToManyField(
                blank=True, related_name='research_group_nominations',
                to='users.useraccount',
                help_text="Accounts allowed to edit/submit this research group's nomination.",
            ),
        ),
        migrations.RunPython(backfill, noop),
    ]
