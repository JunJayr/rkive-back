from django.db import migrations
from django.utils import timezone


def backfill_flag_roles(apps, schema_editor):
    UserAccount = apps.get_model('users', 'UserAccount')
    RoleAssignment = apps.get_model('users', 'RoleAssignment')
    now = timezone.now()
    for user in UserAccount.objects.all().iterator():
        if RoleAssignment.objects.filter(user_id=user.pk).exists():
            continue
        stored = (user.account_type or '').strip().lower()
        if stored == 'superadmin':
            stored = 'admin'
        if stored == 'admin' or user.is_superuser or user.is_staff:
            continue
        roles = []
        if stored in ('panel', 'department_head', 'dean'):
            roles.append(stored)
        else:
            if user.is_department_head or user.is_headdept:
                roles.append('department_head')
            if user.is_dean:
                roles.append('dean')
            if user.is_faculty:
                roles.append('panel')
        for role in roles:
            RoleAssignment.objects.create(
                user_id=user.pk, role=role, assigned_at=now,
                reason='Migrated from existing account flags.',
            )


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ('users', '0024_role_assignments'),
    ]
    operations = [
        migrations.RunPython(backfill_flag_roles, noop),
    ]
