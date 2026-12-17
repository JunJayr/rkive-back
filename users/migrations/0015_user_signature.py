"""Add the centralized per-user profile signature.

Additive only: a new nullable FileField on UserAccount. Existing panel
registrations' signature images are copied (bytes duplicated under the new
storage path) into the linked user's profile signature where the user has
none yet, so panelists keep their signature without re-drawing.
Historical approval signature files (PanelApproval, DefenseApprovalRecord,
final approval) are untouched snapshots and are never modified here.
Reverse data migration is a no-op (profile signatures are user data).
"""
import os

from django.core.files.base import ContentFile
from django.db import migrations, models


def backfill_profile_signatures(apps, schema_editor):
    UserAccount = apps.get_model('users', 'UserAccount')
    PanelRegistration = apps.get_model('users', 'PanelRegistration')
    for reg in PanelRegistration.objects.exclude(signature='').exclude(signature__isnull=True):
        user = UserAccount.objects.filter(userID=reg.user_id).first()
        if not user or user.signature:
            continue
        try:
            with reg.signature.open('rb') as handle:
                content = handle.read()
        except Exception:
            continue
        if not content:
            continue
        ext = os.path.splitext(reg.signature.name)[1].lower() or '.png'
        if ext not in ('.png', '.jpg', '.jpeg', '.gif', '.webp'):
            ext = '.png'
        user.signature.save(f'user_{user.userID}{ext}', ContentFile(content), save=False)
        user.save(update_fields=['signature'])


class Migration(migrations.Migration):
    dependencies = [
        ('users', '0014_five_roles_legacy_exemption'),
    ]

    operations = [
        migrations.AddField(
            model_name='useraccount',
            name='signature',
            field=models.FileField(
                blank=True,
                help_text='Centralized digital signature maintained on the Profile page.',
                null=True,
                upload_to='profile_signatures/',
            ),
        ),
        migrations.RunPython(backfill_profile_signatures, migrations.RunPython.noop),
    ]
