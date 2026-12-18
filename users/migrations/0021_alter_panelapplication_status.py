from django.db import migrations, models


def reopen_declines(apps, schema_editor):
    nominations = apps.get_model('users', 'PanelApplication')
    assignments = apps.get_model('users', 'PanelAssignment')
    declined = assignments.objects.filter(
        application__defense_type='concept', application__status='draft',
        attempt=models.F('application__current_attempt'), is_active=True, response='declined',
    ).values('application__nomination_id')
    nominations.objects.filter(pk__in=declined, status__in=['panel_invited', 'adviser_approved']).update(
        status='replacement_required')


def restore_invited(apps, schema_editor):
    apps.get_model('users', 'PanelApplication').objects.filter(
        status='replacement_required').update(status='panel_invited')


class Migration(migrations.Migration):
    dependencies = [('users', '0020_alter_reviewqueueclear_id')]
    operations = [
        migrations.AlterField(
            model_name='panelapplication', name='status',
            field=models.CharField(choices=[
                ('draft', 'Draft'), ('submitted', 'Submitted'), ('pending', 'Pending Review'),
                ('adviser_approved', 'Adviser Approved'), ('panel_invited', 'Panel Invitations Sent'),
                ('replacement_required', 'Replacement Required'), ('approved', 'Approved'),
                ('rejected', 'Rejected'), ('revision_required', 'Revision Required'),
            ], db_index=True, default='draft', max_length=20),
        ),
        migrations.RunPython(reopen_declines, restore_invited),
    ]
