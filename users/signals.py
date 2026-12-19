from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import UserAccount


@receiver(post_save, sender=UserAccount)
def sync_panel_faculty_profile(sender, instance, **kwargs):
    try:
        from .services import ensure_faculty_profile
        from . import rbac
        if 'panel' in rbac.get_assigned_roles(instance):
            ensure_faculty_profile(instance)
    except Exception:
        # Profile sync should not block account saves.
        return
