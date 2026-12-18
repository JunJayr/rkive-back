from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0018_notification_dismissal'),
    ]

    operations = [
        migrations.AddField(
            model_name='panelregistration',
            name='registration_source',
            field=models.CharField(
                choices=[
                    ('SELF_REGISTERED', 'Self-registered (public application approved by Department Head)'),
                    ('ADMIN_CREATED', 'Admin-created account'),
                ],
                db_index=True,
                default='SELF_REGISTERED',
                max_length=32,
            ),
        ),
        migrations.CreateModel(
            name='ReviewQueueClear',
            fields=[
                ('id', models.AutoField(primary_key=True, serialize=False, verbose_name='ID')),
                ('queue', models.CharField(choices=[
                    ('student_registrations', 'Student Registrations'),
                    ('panel_nominations', 'Panel Nominations'),
                    ('concept_defense', 'Concept Defense'),
                    ('proposal_defense', 'Proposal Defense'),
                    ('final_defense', 'Final Defense'),
                ], max_length=32)),
                ('item_key', models.CharField(max_length=255)),
                ('cleared_at', models.DateTimeField(auto_now_add=True)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='review_queue_clears', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-cleared_at', '-id'],
                'constraints': [
                    models.UniqueConstraint(fields=('user', 'queue', 'item_key'), name='uniq_review_queue_clear_user_queue_key'),
                ],
            },
        ),
    ]
