"""Renumber existing account IDs to a contiguous 1..N sequence.

Usage:
    python manage.py renumber_account_ids           # dry run
    python manage.py renumber_account_ids --force   # apply

Live foreign keys, audit-log targets, and admin-log object IDs that point to
the renumbered accounts are updated so existing records keep working.
"""

import sqlite3
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from users.models import AuditLog, UserAccount


class Command(BaseCommand):
    help = 'Renumber existing accounts to 1..N and remap the records that reference them.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--force',
            action='store_true',
            help='Required to actually apply the renumbering. Without it, this is a dry run.',
        )

    def handle(self, *args, **options):
        if connection.vendor != 'sqlite':
            raise CommandError('This command only supports the SQLite database.')

        accounts = list(
            UserAccount.objects.order_by('userID').values_list('userID', 'email')
        )
        mapping = {
            old_id: index
            for index, (old_id, _email) in enumerate(accounts, start=1)
            if old_id != index
        }

        if not mapping:
            self.stdout.write(self.style.SUCCESS('Account IDs are already contiguous.'))
            return

        emails = dict(accounts)
        self.stdout.write('Accounts to renumber:')
        for old_id in sorted(mapping):
            self.stdout.write(f'  {old_id:>4} -> {mapping[old_id]:<4}  {emails[old_id]}')
        self.stdout.write(f'Accounts after renumbering: 1..{len(accounts)}')

        if not options['force']:
            self.stdout.write(self.style.WARNING('\nDry run only. Re-run with --force to apply.'))
            return

        backup = self._backup_database()
        self._apply(mapping, len(accounts))

        remaining = list(
            UserAccount.objects.order_by('userID').values_list('userID', flat=True)
        )
        if backup is not None:
            self.stdout.write(self.style.SUCCESS(f'\nBackup saved to: {backup}'))
        self.stdout.write(self.style.SUCCESS(
            f'Renumbered {len(mapping)} account(s). Remaining IDs: {remaining}'
        ))

    def _apply(self, mapping, account_count):
        user_table = UserAccount._meta.db_table
        references = self._user_reference_columns(user_table)
        audit_table = AuditLog._meta.db_table
        audit_type = f'{UserAccount._meta.app_label}.{UserAccount._meta.model_name}'
        admin_table = LogEntry._meta.db_table
        content_type_table = ContentType._meta.db_table

        disabled = connection.disable_constraint_checking()
        if not disabled:
            raise CommandError(
                'Could not disable foreign-key checks. '
                'Run this command outside of a transaction.'
            )

        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f'SELECT id FROM "{content_type_table}" '
                        'WHERE app_label = %s AND model = %s',
                        [UserAccount._meta.app_label, UserAccount._meta.model_name],
                    )
                    content_type_row = cursor.fetchone()
                    user_content_type_id = content_type_row[0] if content_type_row else None

                    for old_id in sorted(mapping):
                        new_id = mapping[old_id]
                        for table, column in references:
                            cursor.execute(
                                f'UPDATE "{table}" SET "{column}" = %s '
                                f'WHERE "{column}" = %s',
                                [new_id, old_id],
                            )
                        cursor.execute(
                            f'UPDATE "{user_table}" SET "userID" = %s '
                            'WHERE "userID" = %s',
                            [new_id, old_id],
                        )
                        cursor.execute(
                            f'UPDATE "{audit_table}" SET "target_id" = %s '
                            'WHERE "target_type" = %s AND "target_id" = %s',
                            [str(new_id), audit_type, str(old_id)],
                        )
                        if user_content_type_id is not None:
                            cursor.execute(
                                f'UPDATE "{admin_table}" SET "object_id" = %s '
                                'WHERE "content_type_id" = %s AND "object_id" = %s',
                                [str(new_id), user_content_type_id, str(old_id)],
                            )

                    cursor.execute(
                        'UPDATE sqlite_sequence SET seq = %s WHERE name = %s',
                        [account_count, user_table],
                    )
                    if cursor.rowcount == 0:
                        cursor.execute(
                            'INSERT INTO sqlite_sequence (name, seq) VALUES (%s, %s)',
                            [user_table, account_count],
                        )

                    violations = cursor.execute('PRAGMA foreign_key_check').fetchall()
                    if violations:
                        raise CommandError(
                            f'Foreign key errors after renumbering: {violations[:5]}'
                        )
        finally:
            if disabled:
                connection.enable_constraint_checking()

    def _user_reference_columns(self, user_table):
        """Return every (table, column) pair that references the account table."""
        columns = []
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
            tables = [row[0] for row in cursor.fetchall()]
            for table in tables:
                escaped = table.replace('"', '""')
                cursor.execute(f'PRAGMA foreign_key_list("{escaped}")')
                for foreign_key in cursor.fetchall():
                    if foreign_key[2] == user_table:
                        columns.append((table, foreign_key[3]))
        return columns

    def _backup_database(self):
        database = settings.DATABASES['default']
        name = str(database['NAME'])
        if not name or name == ':memory:' or name.startswith('file:'):
            self.stdout.write(
                self.style.WARNING('In-memory database; skipping file backup.')
            )
            return None

        source = Path(name)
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
