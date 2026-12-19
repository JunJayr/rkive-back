from django.core.management.base import BaseCommand

from users import rbac


class Command(BaseCommand):
    help = 'Expire temporary faculty role assignments and audit each expiration.'

    def handle(self, *args, **options):
        count = rbac.expire_due_assignments()
        self.stdout.write(f'Expired {count} role assignment(s).')
