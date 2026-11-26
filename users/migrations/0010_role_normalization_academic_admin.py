"""Normalize account roles and add academic administration records.

Legacy ``is_faculty`` accounts become the canonical ``panel`` role; login IDs,
group assignments, reviews, signatures and all approval history are preserved.
Ambiguous legacy accounts are flagged for administrator review rather than
silently losing access.
"""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


ROLES = [
    ('student', 'Student'),
    ('panel', 'Panel / Adviser'),
    ('department_head', 'Department Head'),
    ('admin', 'Admin'),
    ('superadmin', 'Superadmin'),
]


def normalize_roles(apps, schema_editor):
    UserAccount = apps.get_model('users', 'UserAccount')
    Faculty = apps.get_model('users', 'Faculty')
    ApplicationDefense = apps.get_model('users', 'ApplicationDefense')
    DefenseEndorsement = apps.get_model('users', 'DefenseEndorsement')
    GradingRubric = apps.get_model('users', 'GradingRubric')
    RubricCriterion = apps.get_model('users', 'RubricCriterion')

    linked_faculty = set(Faculty.objects.exclude(user_id=None).values_list('user_id', flat=True))
    for user in UserAccount.objects.all().iterator():
        if user.is_superuser:
            role = 'superadmin'
        elif user.is_staff:
            role = 'admin'
        elif user.is_department_head or user.is_headdept:
            role = 'department_head'
        elif user.is_faculty or user.userID in linked_faculty:
            role = 'panel'
        else:
            role = 'student'
        ambiguous = (
            role == 'panel'
            and bool(user.is_student)
            and user.userID not in linked_faculty
            and not user.is_staff
            and not user.is_superuser
        )
        user.account_type = role
        user.role_needs_review = ambiguous
        # Keep the legacy alias synchronized so existing faculty-profile
        # queries continue to work without rewriting historical records.
        user.is_faculty = role == 'panel'
        user.save(update_fields=['account_type', 'role_needs_review', 'is_faculty'])

    for app in ApplicationDefense.objects.exclude(adviser_id=None).iterator():
        DefenseEndorsement.objects.get_or_create(
            application=app,
            adviser=app.adviser,
            defaults={
                'endorsed': app.status in {'submitted', 'pending', 'approved'},
                'comments': 'Backfilled from an existing defense application.',
                'decided_at': app.submitted_at or app.created_at,
            },
        )

    rubric, _ = GradingRubric.objects.get_or_create(
        name='CITC Capstone Defense Rubric',
        version='1.0',
        defaults={'description': 'Default rubric for capstone defense scoring.', 'is_active': True},
    )
    criteria = [
        ('Research problem and objectives', 15),
        ('Methodology and design', 20),
        ('Technical competence', 25),
        ('Analysis and results', 20),
        ('Documentation and presentation', 20),
    ]
    for order, (name, max_score) in enumerate(criteria, start=1):
        RubricCriterion.objects.get_or_create(
            rubric=rubric, name=name,
            defaults={'max_score': max_score, 'order': order},
        )


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0009_nomination_workflow_roster_snapshots'),
    ]

    operations = [
        migrations.AddField(
            model_name='useraccount',
            name='account_type',
            field=models.CharField(choices=ROLES, db_index=True, default='student', max_length=20),
        ),
        migrations.AddField(
            model_name='useraccount',
            name='program_scope',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='useraccount',
            name='role_needs_review',
            field=models.BooleanField(default=False),
        ),
        migrations.CreateModel(
            name='MentorshipRequest',
            fields=[
                ('requestID', models.AutoField(primary_key=True, serialize=False)),
                ('research_title', models.CharField(blank=True, default='', max_length=500)),
                ('message', models.TextField(blank=True, default='')),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('accepted', 'Accepted'), ('declined', 'Declined')], db_index=True, default='pending', max_length=20)),
                ('response_note', models.TextField(blank=True, default='')),
                ('responded_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('nomination', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='mentorship_requests', to='users.panelapplication')),
                ('panelist', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='mentorship_requests', to='users.faculty')),
                ('requester', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='mentorship_requests', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['-created_at', '-requestID']},
        ),
        migrations.CreateModel(
            name='DefenseEndorsement',
            fields=[
                ('endorsementID', models.AutoField(primary_key=True, serialize=False)),
                ('endorsed', models.BooleanField(default=False)),
                ('comments', models.TextField(blank=True, default='')),
                ('decided_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('adviser', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='defense_endorsements', to='users.faculty')),
                ('application', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='endorsements', to='users.applicationdefense')),
                ('reviewer', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='defense_endorsements', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['-created_at', '-endorsementID']},
        ),
        migrations.CreateModel(
            name='GradingRubric',
            fields=[
                ('rubricID', models.AutoField(primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=255)),
                ('version', models.CharField(default='1.0', max_length=50)),
                ('description', models.TextField(blank=True, default='')),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='grading_rubrics', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['name', '-version']},
        ),
        migrations.CreateModel(
            name='RubricCriterion',
            fields=[
                ('criterionID', models.AutoField(primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=255)),
                ('description', models.TextField(blank=True, default='')),
                ('max_score', models.DecimalField(decimal_places=2, default=100, max_digits=6)),
                ('order', models.PositiveIntegerField(default=0)),
                ('rubric', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='criteria', to='users.gradingrubric')),
            ],
            options={'ordering': ['order', 'criterionID']},
        ),
        migrations.CreateModel(
            name='PanelScore',
            fields=[
                ('scoreID', models.AutoField(primary_key=True, serialize=False)),
                ('rubric_snapshot', models.JSONField(blank=True, default=dict)),
                ('criterion_name', models.CharField(blank=True, default='', max_length=255)),
                ('score', models.DecimalField(decimal_places=2, max_digits=6)),
                ('max_score', models.DecimalField(decimal_places=2, default=100, max_digits=6)),
                ('attempt', models.PositiveIntegerField(default=1)),
                ('recorded_at', models.DateTimeField(auto_now_add=True)),
                ('application', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='panel_scores', to='users.applicationdefense')),
                ('criterion', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='scores', to='users.rubriccriterion')),
                ('panelist', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='panel_scores', to='users.faculty')),
                ('reviewer', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='panel_scores', to=settings.AUTH_USER_MODEL)),
                ('rubric', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='scores', to='users.gradingrubric')),
            ],
            options={
                'ordering': ['-recorded_at', '-scoreID'],
                'constraints': [models.UniqueConstraint(fields=['application', 'panelist', 'rubric', 'criterion', 'attempt'], name='uniq_panel_score_per_attempt')],
            },
        ),
        migrations.CreateModel(
            name='RevisionItem',
            fields=[
                ('itemID', models.AutoField(primary_key=True, serialize=False)),
                ('requirement', models.TextField()),
                ('student_addressed', models.BooleanField(default=False)),
                ('student_note', models.TextField(blank=True, default='')),
                ('student_addressed_at', models.DateTimeField(blank=True, null=True)),
                ('panel_verified', models.BooleanField(default=False)),
                ('panel_note', models.TextField(blank=True, default='')),
                ('panel_verified_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('application', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='revision_items', to='users.applicationdefense')),
                ('approval', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='revision_items', to='users.panelapproval')),
            ],
            options={'ordering': ['itemID']},
        ),
        migrations.CreateModel(
            name='DepartmentalClearance',
            fields=[
                ('clearanceID', models.AutoField(primary_key=True, serialize=False)),
                ('final_grade', models.CharField(blank=True, default='', max_length=20)),
                ('notes', models.TextField(blank=True, default='')),
                ('granted_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('application', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='clearance', to='users.applicationdefense')),
                ('head', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='departmental_clearances', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.RunPython(normalize_roles, noop),
    ]
