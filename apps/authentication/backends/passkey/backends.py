from django.conf import settings

from ..base import JMSModelBackend


class PasskeyAuthBackend(JMSModelBackend):
    @staticmethod
    def is_enabled():
        return settings.AUTH_PASSKEY

    def user_can_authenticate(self, user):
        if getattr(user, 'is_service_account', False) is True:
            return False
        return user.source == 'local'
