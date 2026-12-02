# -*- coding: utf-8 -*-
#
import hmac
import time
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.http import HttpRequest
from rest_framework import permissions
from rest_framework.request import Request

if TYPE_CHECKING:
    from rest_framework.views import APIView
    from users.models import User


class IsValidUser(permissions.IsAuthenticated):
    """Allows access to valid user, is active and not expired"""

    def has_permission(self, request: Request, view: APIView) -> bool:
        return super().has_permission(request, view) \
            and cast('User', request.user).is_valid


class OnlySuperUser(IsValidUser):
    def has_permission(self, request: Request, view: APIView) -> bool:
        return super().has_permission(request, view) \
            and cast('User', request.user).is_superuser


class OnlyAdminSuperUser(IsValidUser):
    def has_permission(self, request: Request, view: APIView) -> bool:
        if not super().has_permission(request, view):
            return False
        user = cast('User', request.user)
        return user.is_superuser and user.username == 'admin'


class IsServiceAccount(IsValidUser):
    def has_permission(self, request: Request, view: APIView) -> bool:
        return super().has_permission(request, view) \
            and cast('User', request.user).is_service_account


class WithBootstrapToken(permissions.BasePermission):
    def check_can_register(self) -> bool:
        enabled = settings.SECURITY_SERVICE_ACCOUNT_REGISTRATION
        if enabled == 'auto':
            return time.time() - settings.JUMPSERVER_UPTIME < 300
        elif enabled:
            return True
        else:
            return False

    def has_permission(self, request: Request, view: APIView) -> bool:
        authorization = request.META.get('HTTP_AUTHORIZATION', '')
        if not authorization:
            return False

        if not self.check_can_register():
            return False

        request_bootstrap_token = authorization.split()[-1]
        return hmac.compare_digest(
            settings.BOOTSTRAP_TOKEN.encode(),
            request_bootstrap_token.encode()
        )


class ServiceAccountSignaturePermission(permissions.BasePermission):
    def has_permission(self, request: HttpRequest | Request, view: object) -> bool:
        from authentication.models import AccessKey
        from common.utils.crypto import get_aes_crypto
        signature = request.META.get('HTTP_X_JMS_SVC', '')
        if not signature or not signature.startswith('Sign'):
            return False
        data = signature[4:].strip()
        if not data or ':' not in data:
            return False
        ak_id, time_sign = data.split(':', 1)
        if not ak_id or not time_sign:
            return False
        ak = AccessKey.objects.filter(id=ak_id).first()
        if not ak or not ak.is_active:
            return False
        if not ak.user or not ak.user.is_active or not ak.user.is_service_account:
            return False
        aes = get_aes_crypto(str(ak.secret).replace('-', ''), mode='ECB')
        try:
            timestamp = aes.decrypt(time_sign)
            if not timestamp or not timestamp.isdigit():
                return False
            timestamp = int(timestamp)
            interval = abs(int(time.time()) - timestamp)
            if interval > 30:
                return False
            return True
        except Exception:
            return False

    def has_object_permission(self, request: Request, view: APIView, obj: object) -> bool:
        return False


class IsValidLicense(permissions.BasePermission):
    code = 'license_required'

    def has_permission(self, request: Request, view: APIView) -> bool:
        return settings.XPACK_LICENSE_IS_VALID


class IsValidLicenseForWriteAction(permissions.BasePermission):
    """Allow read for all, require valid license for write operations"""

    def has_permission(self, request: Request, view: APIView) -> bool:
        if request.method in permissions.SAFE_METHODS:
            return True
        return settings.XPACK_LICENSE_IS_VALID


class IsOwnerOrAdminWritable(IsValidUser):
    def has_object_permission(self, request, view, obj):
        if cast('User', request.user).is_superuser:
            return super().has_permission(request, view)
        if request.method != 'GET' and obj.creator != request.user:
            return False
        return super().has_permission(request, view)
