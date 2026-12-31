"""Djoser account operations, including password reset before academic approval."""
import logging
from smtplib import SMTPException

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.mail import send_mail
from django.db import transaction
from djoser import utils
from djoser.conf import settings as djoser_settings
from djoser.serializers import UsernameResetConfirmSerializer
from djoser.views import UserViewSet
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from .applicant_access import AuthThrottle, CredentialThrottle, clear_application
from .models import PendingRegistration, UserAccount
from .workflow_services import WorkflowError, _validate_pending_credentials


class PendingResetGenerator(PasswordResetTokenGenerator):
    key_salt = 'rkive.pending.password.reset'

    def _make_hash_value(self, row, timestamp):
        return f'{row.pk}:{row.email}:{row.password_hash}:{timestamp}'


pending_reset = PendingResetGenerator()


class RegistrationSafeEmailReset(UsernameResetConfirmSerializer):
    def validate(self, attrs):
        attrs = super().validate(attrs)
        if PendingRegistration.open_applications().filter(email__iexact=attrs['email']).exists():
            raise ValidationError({'new_email': 'This email address is unavailable.'})
        return attrs


class AccountAccessViewSet(UserViewSet):
    def get_serializer_class(self):
        if self.action == 'reset_username_confirm':
            return RegistrationSafeEmailReset
        return super().get_serializer_class()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Cover the Djoser account-creation and email-change routes as well
        # as the dashboard's manual creation and CSV upload checks.
        if self.action in ('create', 'set_username'):
            field = 'email' if self.action == 'create' else 'new_email'
            email = str(request.data.get(field, '')).strip()
            if (PendingRegistration.open_applications().filter(email__iexact=email).exists()
                    or (self.action == 'set_username'
                        and UserAccount.objects.filter(email__iexact=email).exclude(pk=request.user.pk).exists())):
                raise ValidationError({field: 'This email address is unavailable.'})

    def get_throttles(self):
        if self.action in ('reset_password', 'resend_activation', 'reset_username'):
            return [AuthThrottle(), CredentialThrottle()]
        if self.action in ('activation', 'reset_password_confirm', 'reset_username_confirm'):
            return [AuthThrottle()]
        return super().get_throttles()

    @action(['post'], detail=False)
    def reset_password(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email'].lower()
        try:
            account = UserAccount.objects.filter(email__iexact=email).first()
            if account:
                if account.is_active and account.has_usable_password():
                    djoser_settings.EMAIL.password_reset(request, {'user': account}).send([account.email])
                return Response(status=204)
            row = PendingRegistration.for_sign_in(email)
            if row:
                path = settings.DJOSER['PASSWORD_RESET_CONFIRM_URL'].format(
                    uid='p-' + utils.encode_uid(row.pk), token=pending_reset.make_token(row),
                )
                protocol = djoser_settings.EMAIL_FRONTEND_PROTOCOL or request.scheme
                url = f'{protocol}://{settings.DOMAIN}/{path}'
                send_mail('Reset your RKIVE password',
                          f'Use this link to change your registration password:\n{url}\n\n'
                          'Your application will still require academic approval. '
                          'If you did not request a reset, ignore this email.',
                          settings.DEFAULT_FROM_EMAIL, [row.email])
        except (SMTPException, OSError):
            # Do not disclose a matching account through SMTP errors.
            logging.getLogger(__name__).error('RKIVE password reset delivery failed.')
        return Response(status=204)

    @action(['post'], detail=False)
    def reset_password_confirm(self, request, *args, **kwargs):
        invalid = ValidationError({'token': 'This link is invalid or has expired.'})
        if not isinstance(request.data, dict):
            raise invalid
        uid = str(request.data.get('uid', ''))
        if not uid.startswith('p-'):
            try:
                return super().reset_password_confirm(request, *args, **kwargs)
            except ValidationError as exc:
                if 'uid' in exc.detail or 'token' in exc.detail:
                    raise invalid
                raise
        try:
            pk = int(utils.decode_uid(uid[2:]))
            if not 0 < pk <= 2**31 - 1:
                raise invalid
        except (TypeError, ValueError, OverflowError):
            raise invalid
        with transaction.atomic():
            row = PendingRegistration.objects.select_for_update().filter(pk=pk).first()
            if (not row or row.status == 'approved'
                    or not pending_reset.check_token(row, str(request.data.get('token', '')))
                    or UserAccount.objects.filter(email__iexact=row.email).exists()
                    or PendingRegistration.for_sign_in(row.email) != row):
                raise invalid
            try:
                password = _validate_pending_credentials({
                    'password': request.data.get('new_password'),
                    're_password': request.data.get('re_new_password'),
                })
            except WorkflowError as exc:
                raise ValidationError({'new_password': [exc.message]})
            row.password_hash = make_password(password)
            row.save(update_fields=['password_hash'])
        return clear_application(request, Response(status=204))


router = DefaultRouter()
router.register('users', AccountAccessViewSet)
urlpatterns = router.urls
