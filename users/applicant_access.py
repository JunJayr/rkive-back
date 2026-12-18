"""Short-lived registration access, completely separate from JWT authentication."""
from hashlib import sha256

from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.utils.crypto import constant_time_compare, salted_hmac
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission
from rest_framework.throttling import SimpleRateThrottle

from .models import PendingRegistration, UserAccount

COOKIE = 'rkive_application'
LIFETIME = 15 * 60


class TrustedOrigin(BasePermission):
    """Prevent cross-origin form posts from switching or modifying a session."""
    def has_permission(self, request, view):
        origin = request.headers.get('Origin')
        return (not origin or origin in settings.CORS_ALLOWED_ORIGINS
                or origin == request.build_absolute_uri('/').rstrip('/'))


class AuthThrottle(SimpleRateThrottle):
    scope = 'authentication'
    rate = '30/min'

    def get_cache_key(self, request, view):
        # Only trust the address established by the server, not client XFF.
        return f'throttle:{self.scope}:{request.META.get("REMOTE_ADDR")}'


class CredentialThrottle(AuthThrottle):
    scope = 'credentials'
    rate = '8/min'

    def get_cache_key(self, request, view):
        email = request.data.get('email', '') if isinstance(request.data, dict) else ''
        if not isinstance(email, str) or not email:
            return None
        return f'throttle:{self.scope}:{sha256(email.strip().lower().encode()).hexdigest()}'


class StatusThrottle(AuthThrottle):
    scope = 'registration_status'
    rate = '60/min'


def _binding(row):
    return salted_hmac('registration-session', f'{row.pk}:{row.email}:{row.password_hash}').hexdigest()


def clear_application(request, response):
    key = request.COOKIES.get(COOKIE)
    if key:
        session = SessionStore(key)
        if session.get('application'):
            session.delete()
        response.delete_cookie(COOKIE, samesite=settings.AUTH_COOKIE_SAMESITE)
    response['Cache-Control'] = 'private, no-store'
    return response


def clear_login(response):
    for key in (settings.AUTH_COOKIE, 'refresh'):
        response.delete_cookie(key, path=settings.AUTH_COOKIE_PATH, samesite=settings.AUTH_COOKIE_SAMESITE)
    return response


def start_application(response, row):
    clear_login(response)
    response['Cache-Control'] = 'private, no-store'
    session = SessionStore()
    session['application'] = row.pk
    session['binding'] = _binding(row)
    session.set_expiry(LIFETIME)
    session.create()
    response.set_cookie(COOKIE, session.session_key, max_age=LIFETIME, httponly=True,
                        secure=settings.AUTH_COOKIE_SECURE, samesite=settings.AUTH_COOKIE_SAMESITE)
    return response


def current_application(request, *, lock=False):
    session = SessionStore(request.COOKIES.get(COOKIE))
    rows = PendingRegistration.objects
    if lock:
        rows = rows.select_for_update()
    row = rows.filter(pk=session.get('application')).first()
    expired = PermissionDenied('Your registration session has expired. Sign in again.')
    if not row or not constant_time_compare(session.get('binding', ''), _binding(row)):
        raise expired
    if row.status == 'approved':
        # Only a session established *before* approval can see this transition.
        if not row.created_user_id or row.created_user.password != row.password_hash:
            raise expired
    elif (UserAccount.objects.filter(email__iexact=row.email).exists()
          or PendingRegistration.for_sign_in(row.email) != row):
        raise expired
    return row
