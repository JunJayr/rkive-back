"""Reconcile legacy Admin-created Panel accounts with PanelRegistration.

Usage:
    python manage.py reconcile_panel_registrations            # dry run
    python manage.py reconcile_panel_registrations --apply    # provision

Only accounts with reliable evidence (an Admin ``user.create`` audit entry for
a panel account whose recorded Faculty roster identity matches the account's
current Faculty profile) are reconciled. Public/self-registered applicants,
declined, suspended, revoked, student or unrelated accounts are never
approved. Existing registrations, profiles, signatures, assignments,
invitations and academic decisions are left untouched.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from users.models import UserAccount
from users.services import is_admin
from users.workflow_services import (
    WorkflowError,
    reconcile_admin_created_panel_registrations,
)


class Command(BaseCommand):
    help = 'Provision approved ADMIN_CREATED PanelRegistrations for verified legacy Admin-created panel accounts.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply', action='store_true',
            help='Create the missing registrations. Without it this is a dry run.',
        )
        parser.add_argument(
            '--user-id', action='append', type=int, default=None,
            help='Limit reconciliation to specific account IDs (repeatable).',
        )
        parser.add_argument(
            '--actor', default='',
            help='Email of the Admin recorded as reviewer. Defaults to the creating Admin evidence or the first active Admin.',
        )

    def _resolve_actor(self, email):
        if email:
            actor = UserAccount.objects.filter(email__iexact=email).first()
            if not actor:
                raise CommandError(f'No account exists with email {email}.')
            if not is_admin(actor):
                raise CommandError('The actor must be an active Admin account.')
            return actor
        return (
            UserAccount.objects.filter(is_active=True)
            .filter(Q(account_type='admin') | Q(is_staff=True) | Q(is_superuser=True))
            .order_by('userID').first()
        )

    def handle(self, *args, **options):
        apply = bool(options['apply'])
        actor = self._resolve_actor((options.get('actor') or '').strip())
        if apply and actor is None:
            raise CommandError('An active Admin actor is required to apply reconciliation (use --actor).')
        try:
            report = reconcile_admin_created_panel_registrations(
                actor=actor, apply=apply, user_ids=options.get('user_id'),
            )
        except WorkflowError as exc:
            raise CommandError(exc.message)
        summary = report['summary']
        mode = 'APPLIED' if apply else 'DRY RUN'
        self.stdout.write(f'[{mode}] panel registration reconciliation')
        for key in ('would_create', 'created', 'already_registered', 'skipped', 'ambiguous'):
            self.stdout.write(f'  {key}: {summary[key]}')
        for entry in report['candidates']:
            suffix = f" -> registration {entry['registration_id']}" if entry.get('registration_id') else ''
            self.stdout.write(
                self.style.SUCCESS(
                    f"  candidate user {entry['user_id']} {entry['email']} "
                    f"(evidence audit {entry['evidence_log_id']}){suffix}"
                )
            )
        for entry in report['skipped']:
            self.stdout.write(self.style.WARNING(
                f"  skipped user {entry['user_id']} {entry['email']}: {entry['reason']}"
            ))
        for entry in report['ambiguous']:
            self.stdout.write(self.style.WARNING(
                f"  ambiguous user {entry['user_id']} {entry['email']}: {entry['reason']}"
            ))
        if not apply:
            self.stdout.write(self.style.WARNING('\nDry run only. Re-run with --apply to create verified registrations.'))
