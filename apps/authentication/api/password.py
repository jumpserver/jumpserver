import time
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.shortcuts import reverse
from django.template.loader import render_to_string
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.generics import CreateAPIView
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response

from authentication import errors
from authentication.const import FORGOT_PASSWORD_ERROR_SESSION_KEY
from authentication.errors import IntervalTooShort
from authentication.mixins import AuthMixin
from authentication.mixins import authenticate
from authentication.serializers import (
    PasswordVerifySerializer, ResetPasswordCodeSerializer
)
from authentication.utils import check_user_property_is_correct
from common.auth.cache import PASSWORD_PREVIEW_SEND_AT_KEY, get_password_preview
from common.permissions import IsValidUser
from common.utils.random import random_string
from common.utils.verify_code import SendAndVerifyCodeUtil
from settings.utils import get_login_title
from users.utils import LoginBlockUtil, LoginIpBlockUtil


class UserResetPasswordSendCodeApi(CreateAPIView):
    permission_classes = (AllowAny,)
    serializer_class = ResetPasswordCodeSerializer

    @staticmethod
    def is_valid_user(username, **properties):
        user = check_user_property_is_correct(username, **properties)
        if not user:
            err_msg = _('User does not exist: {}').format(_("No user matched"))
            return None, err_msg
        if not user.is_local:
            err_msg = _(
                'The user is from {}, please go to the corresponding system to change the password'
            ).format(user.get_source_display())
            return None, err_msg
        return user, None

    @staticmethod
    def safe_send_code(token, code, target, form_type, content, user_info):
        token_sent_key = PASSWORD_PREVIEW_SEND_AT_KEY.format(token=token)
        token_send_at = cache.get(token_sent_key, 0)
        if token_send_at:
            raise IntervalTooShort(60)
        tooler = SendAndVerifyCodeUtil(
            target, code, backend=form_type, user_info=user_info, **content
        )
        tooler.gen_and_send_async()
        cache.set(token_sent_key, int(time.time()), 60)

    def prepare_code_data(self, user_info, serializer):
        username = user_info.get('username')
        form_type = serializer.validated_data['form_type']

        target = serializer.validated_data[form_type]
        if form_type == 'sms':
            query_key = 'phone'
        else:
            query_key = form_type
        user, err = self.is_valid_user(username=username, **{query_key: target})
        if not user:
            raise ValueError(err)

        code = random_string(settings.SMS_CODE_LENGTH, lower=False, upper=False)
        subject = '%s: %s' % (get_login_title(), _('Forgot password'))
        tip = _('The validity period of the verification code is {} minute').format(settings.VERIFY_CODE_TTL // 60)
        context = {
            'user': user, 'title': subject, 'code': code, 'tip': tip,
        }
        message = render_to_string('authentication/_msg_reset_password_code.html', context)
        content = {'subject': subject, 'message': message}
        return code, target, form_type, content

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        token = request.GET.get('token')
        user_info = get_password_preview(token)
        if not user_info:
            error = _('Token invalid or expired')
            # Do not create a session from this public API. A cross-site POST
            # without the session cookie must not replace the visitor's cookie.
            if request.session.session_key:
                request.session[FORGOT_PASSWORD_ERROR_SESSION_KEY] = error
            return Response(
                {
                    'error': error,
                    'code': 'token_invalid',
                    'redirect_url': reverse('authentication:forgot-previewing'),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            code, target, form_type, content = self.prepare_code_data(user_info, serializer)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        self.safe_send_code(token, code, target, form_type, content, user_info)
        return Response({'data': 'ok'}, status=200)


class UserPasswordVerifyApi(AuthMixin, CreateAPIView):
    permission_classes = (IsValidUser,)
    serializer_class = PasswordVerifySerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        password = serializer.validated_data['password']
        user = self.request.user
        request_username = serializer.validated_data.get('username') or user.username
        username = request_username
        ip = self.get_request_ip()
        self._set_partial_credential_error(username=username, ip=ip, request=request)

        try:
            self._check_is_block(username)
            user = authenticate(request=request, username=username, password=password)
            if not user:
                self.raise_credential_error(errors.reason_password_failed)
            if user.is_expired:
                self.raise_credential_error(errors.reason_user_expired)
            if not user.is_active:
                self.raise_credential_error(errors.reason_user_inactive)

            LoginBlockUtil(username, ip).clean_failed_count()
            LoginIpBlockUtil(ip).clean_block_if_need()
            return Response(status=status.HTTP_200_OK)
        except errors.AuthFailedError as e:
            data = e.as_data()
            if e.error in {'block_login', 'block_global_ip_login'}:
                return Response(data, status=status.HTTP_429_TOO_MANY_REQUESTS)
            return Response(data, status=status.HTTP_400_BAD_REQUEST)
