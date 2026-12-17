"""DRF permission classes for RKIVE."""
from rest_framework.permissions import BasePermission

from .services import is_admin


class IsAdminAccount(BasePermission):
    """Canonical Admin accounts only (system administration).

    Used to close Djoser's open self-registration endpoint: new student and
    panel applicants must go through the pending-registration approval
    workflow, which creates the account only after Adviser / Department
    Head approval. Admin account creation remains available to Admins.
    """

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        return bool(user and user.is_authenticated and is_admin(user))
