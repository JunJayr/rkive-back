"""Reset account IDs while preserving selected system accounts.

Usage:
    python manage.py reset_account_ids                 # dry run
    python manage.py reset_account_ids --force        # apply
    python manage.py reset_account_ids --keep 1,2 --force
"""

import sqlite3
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Q

from users.models import AuditLog, UserAccount


class Command(BaseCommand):
    help = 'Delete accounts outside --keep, clear their history, and reset the next account ID.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--keep',
            default='1,2',
            help='Comma-separated account IDs to preserve (default: 1,2). ID 1 is always preserved.',
        )
        parser.add_argument(
            '--force',
            action='store_true',
            help='Required to actually apply the reset. Without it, this is a dry run.',
        )

    def handle(self, *args, **options):
        keep = set()
        for raw in str(options['keep']).split(','):
            value = raw.strip()
            if not value:
                continue
            try:
                keep.add(int(value))
            except ValueError:
                raise CommandError(f'Invalid account ID in --keep: {value!r}')

        if 1 not in keep:
            raise CommandError('Superadmin account ID 1 must be preserved.')

        existing = {
            user.userID: user for user in UserAccount.objects.order_by('userID')
        }
        missing = sorted(keep - set(existing))
        if missing:
            raise CommandError(f'Account ID(s) to keep do not exist: {missing}')

        doomed = [user for uid, user in existing.items() if uid not in keep]
        next_id = max(keep) + 1

        self.stdout.write('Accounts to keep:')
        for uid in sorted(keep):
            user = existing[uid]
            self.stdout.write(f'  {uid:>4}  {user.email}  ({user.account_type})')

        self.stdout.write('Accounts to delete:')
        if doomed:
            for user in doomed:
                self.stdout.write(f'  {user.userID:>4}  {user.email}  ({user.account_type})')
        else:
            self.stdout.write('  (none)')

        self.stdout.write(f'Next new account ID will be: {next_id}')

        gaps = [uid for uid in range(1, next_id) if uid not in keep]
        if gaps:
            self.stdout.write(
                self.style.WARNING(
                    f'Note: IDs {gaps} will remain unused, so the counter will skip them.'
                )
            )

        if not options['force']:
            self.stdout.write(self.style.WARNING('\nDry run only. Re-run with --force to apply.'))
            return

        doomed_ids = [user.userID for user in doomed]
        doomed_id_strings = [str(uid) for uid in doomed_ids]
        backup_path = self._backup_database()

        with transaction.atomic():
            audit_q = Q(actor_id__in=doomed_ids) | Q(target_id__in=doomed_id_strings)
            if doomed_ids:
                audit_q |= Q(metadata__userID__in=doomed_ids)
            audit_removed = AuditLog.objects.filter(audit_q).delete()[0]

            user_content_type = ContentType.objects.get_for_model(UserAccount)
            admin_q = Q(user_id__in=doomed_ids)
            if doomed_ids:
                admin_q |= Q(content_type=user_content_type, object_id__in=doomed_id_strings)
            admin_removed = LogEntry.objects.filter(admin_q).delete()[0]

            UserAccount.objects.filter(userID__in=doomed_ids).delete()

            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE sqlite_sequence SET seq = %s WHERE name = %s',
                    [next_id - 1, UserAccount._meta.db_table],
                )

        remaining = list(
            UserAccount.objects.order_by('userID').values_list('userID', flat=True)
        )
        self.stdout.write(self.style.SUCCESS(f'\nBackup saved to: {backup_path}'))
        self.stdout.write(self.style.SUCCESS(
            f'Deleted {len(doomed_ids)} account(s), {audit_removed} audit log(s) '
            f'and {admin_removed} admin log entry(ies).'
        ))
        self.stdout.write(self.style.SUCCESS(
            f'Sequence set to {next_id - 1}; next account ID is {next_id}. '
            f'Remaining IDs: {remaining}'
        ))

    def _backup_database(self):
        database = settings.DATABASES['default']
        if database['ENGINE'] != 'django.db.backends.sqlite3':
            raise CommandError('This command only supports the SQLite database.')
        source = Path(database['NAME'])
        if not source.exists():
            raise CommandError(f'Database not found: {source}')

        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        backup = source.with_name(f'{source.name}.bak-{stamp}')
        src = sqlite3.connect(str(source))
        dst = sqlite3.connect(str(backup))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return backup
