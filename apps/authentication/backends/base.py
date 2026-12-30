from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend

from common.utils import get_logger
from users.models import User
from authentication.signals import backend_auth_failed
from authentication.errors import reason_choices, reason_user_invalid

UserModel = get_user_model()
logger = get_logger(__file__)


class JMSBaseAuthBackend:

    @staticmethod
    def is_enabled():
        return True

    def has_perm(self, user_obj, perm, obj=None):
        return False

    def user_can_authenticate(self, user):
        """
        Reject service accounts and users with is_valid=False. Custom user models
        that don't have those attributes are allowed.
        """
        if getattr(user, 'is_service_account', False) is True:
            logger.info("Service account %s is not allowed to log in", getattr(user, "username", "<unknown>"))
            return False
        # 三方用户认证完成后，在后续的 get_user 获取逻辑中，也应该需要检查用户是否有效
        is_valid = getattr(user, 'is_valid', None)
        if not is_valid:
            logger.info("User %s is not valid", getattr(user, "username", "<unknown>"))
            return False
        return True

    # allow user to authenticate
    def username_allow_authenticate(self, username):
        if settings.ONLY_ALLOW_EXIST_USER_AUTH and username:
            try:
                User.objects.get_by_natural_key(username)
            except User.DoesNotExist:
                return False
        return self.allow_authenticate(username=username)

    def user_allow_authenticate(self, user):
        return self.allow_authenticate(user=user)

    def allow_authenticate(self, user=None, username=None):
        if user:
            allowed_backend_paths = user.get_allowed_auth_backend_paths()
        else:
            allowed_backend_paths = User.get_user_allowed_auth_backend_paths(username)
        if allowed_backend_paths is None:
            # 特殊值 None 表示没有限制
            return True
        backend_name = self.__class__.__name__
        allowed_backend_names = [path.split('.')[-1] for path in allowed_backend_paths]
        allow = backend_name in allowed_backend_names
        if not allow:
            info = 'User {} skip authentication backend {}, because it not in {}'
            info = info.format(username, backend_name, ','.join(allowed_backend_names))
            logger.info(info)
        return allow

    def get_user(self, user_id):
        """ 三方用户认证成功后 request.user 赋值时会调用 backend 的当前方法获取用户 """
        try:
            user = UserModel._default_manager.get(pk=user_id)
        except UserModel.DoesNotExist:
            return None
        if getattr(user, 'is_service_account', False) is True:
            logger.info("Service account %s is not allowed to restore session", getattr(user, "username", "<unknown>"))
            return None
        return user if self.user_can_authenticate(user) else None


class JMSModelBackend(JMSBaseAuthBackend, ModelBackend):
     def user_can_authenticate(self, user):
        return True


class RedirectAuthBackend(JMSBaseAuthBackend):
    backend = None

    def send_backend_auth_failed_signal(self, request, username=None, reason=None):
        default_reason = reason_choices.get(reason_user_invalid, reason)
        reason_code = reason_user_invalid if reason is None else ''
        if reason in reason_choices:
            reason_code = reason
        backend_auth_failed.send(
            sender=self.__class__, username=username, request=request,
            reason=default_reason, backend=self.backend, reason_code=reason_code
        )
