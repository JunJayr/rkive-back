"""Five-role consolidation and explicit legacy student exemption.

Changes:
1. Role choices shrink from six to five: the former Superadmin role is
   consolidated into Admin. Existing accounts stored with
   account_type='superadmin' become 'admin' (data preserved, no academic
   approval authority granted: Admin remains system-management only).
   Legacy is_superuser flags are left untouched for Django admin access;
   application code maps them to the Admin role.
2. Adds explicit, auditable grandfathering for legitimate pre-existing
   student accounts (registration_legacy_exempt) and a registration
   attempt counter. Draft status alone never grants exemption.
   Grandfathered here: students whose registration was already approved,
   or who already have defense/nomination/manuscript records. New
   accounts always default to exempt=False and must complete Adviser
   approved academic registration.
3. Reversible: account_type choices revert via AlterField; data changes
   are one-way by design (reversing would resurrect the removed role),
   so reverse data migration is a no-op that only restores field absence
   through the schema operations.

No users are deleted and no workflow history is altered.
"""

from django.db import migrations, models


FIVE_ROLE_CHOICES = [
    ('student', 'Student'),
    ('panel', 'Panel / Adviser'),
    ('department_head', 'Department Head'),
    ('dean', 'Dean'),
    ('admin', 'Admin'),
]


def consolidate_roles_and_grandfather(apps, schema_editor):
    UserAccount = apps.get_model('users', 'UserAccount')

    # 1) Former Superadmin accounts become Admin (system management only).
    UserAccount.objects.filter(account_type='superadmin').update(account_type='admin')

    # Guarantee at least one authorized Admin remains operable: any legacy
    # superuser without a canonical admin account_type is mapped to Admin.
    UserAccount.objects.filter(is_superuser=True).exclude(
        account_type__in=('student', 'panel', 'department_head', 'dean')
    ).update(account_type='admin')

    # 2) Grandfather only legitimate pre-existing student accounts.
    ApplicationDefense = apps.get_model('users', 'ApplicationDefense')
    PanelApplication = apps.get_model('users', 'PanelApplication')
    Manuscript = apps.get_model('users', 'Manuscript')

    student_ids = set(
        UserAccount.objects.filter(account_type='student')
        .values_list('userID', flat=True)
    )
    # Students created through legacy flags may still carry the 'student'
    # default account_type; also consider is_student students with no
    # other canonical role flags.
    student_ids.update(
        UserAccount.objects.filter(is_student=True, account_type='student')
        .values_list('userID', flat=True)
    )

    approved_ids = set(
        UserAccount.objects.filter(registration_status='approved', userID__in=student_ids)
        .values_list('userID', flat=True)
    )
    defense_ids = set(
        ApplicationDefense.objects.filter(user_id__in=student_ids)
        .values_list('user_id', flat=True)
    )
    nomination_ids = set(
        PanelApplication.objects.filter(user_id__in=student_ids)
        .values_list('user_id', flat=True)
    )
    manuscript_ids = set()
    try:
        manuscript_ids = set(
            Manuscript.objects.filter(user_id__in=student_ids)
            .values_list('user_id', flat=True)
        )
    except Exception:
        # Manuscript owner field name differs across history; defense and
        # nomination records above are the authoritative workflow evidence.
        manuscript_ids = set()

    exempt_ids = approved_ids | defense_ids | nomination_ids | manuscript_ids
    if exempt_ids:
        UserAccount.objects.filter(userID__in=exempt_ids).update(
            registration_legacy_exempt=True
        )


class Migration(migrations.Migration):
    dependencies = [
        ('users', '0013_phase4_registration_adviser_link'),
    ]

    operations = [
        migrations.AlterField(
            model_name='useraccount',
            name='account_type',
            field=models.CharField(
                choices=FIVE_ROLE_CHOICES, db_index=True, default='student', max_length=20
            ),
        ),
        migrations.AddField(
            model_name='useraccount',
            name='registration_attempts',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='useraccount',
            name='registration_legacy_exempt',
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text='Grandfathered legacy student: registration gate waived for historical records.',
            ),
        ),
        migrations.RunPython(
            consolidate_roles_and_grandfather,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
