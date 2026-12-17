# -*- coding: utf-8 -*-
#

from __future__ import unicode_literals

from typing import Any

from django.http import HttpRequest, HttpResponse
from django.http.response import HttpResponseBase
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic.edit import FormView

from common.utils import get_logger
from users.views import UserFaceCaptureView
from .utils import redirect_to_guard_view
from .. import forms, errors, mixins
from ..const import MFAType, OTP_BIND_AFTER_MFA_SESSION_KEY
from ..mfa.radius_push import MFARadiusPush
from ..services.radius_push import ACTIVE_STATUSES

logger = get_logger(__name__)
__all__ = ['UserLoginMFAView', 'UserLoginMFAFaceView']


def _otp_enable_url(request):
    url = reverse('authentication:user-otp-enable-start')
    query = request.GET.urlencode()
    return f'{url}?{query}' if query else url


def _mfa_success_redirect(request):
    if request.session.pop(OTP_BIND_AFTER_MFA_SESSION_KEY, None):
        return redirect(_otp_enable_url(request))
    return redirect_to_guard_view('mfa_ok', request.GET.urlencode())


class UserLoginMFAView(mixins.AuthMixin, FormView):
    template_name = 'authentication/login_mfa.html'
    form_class = forms.UserCheckOtpCodeForm
    redirect_field_name = 'next'

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        try:
            user = self.get_user_from_session()
        except errors.SessionEmptyError:
            return redirect_to_guard_view('session_empty')

        self.push_attempt = MFARadiusPush.login_attempt(request, user)
        backends = self.get_user_mfa_context(user)['mfa_backends']
        self.mfa_backends = [b for b in backends if not b.web_login_only or self.push_attempt is not None]
        self.active_methods = {b.name for b in backends if b.is_active()}
        if any(b.name in self.active_methods for b in self.mfa_backends):
            return super().dispatch(request, *args, **kwargs)

        # Enrollment requires verification of any existing factor, even if this session cannot use it.
        if not self.active_methods and any(b.name == MFAType.OTP for b in backends):
            return redirect(_otp_enable_url(request))

        # Pending SSO sessions are redirected back here from both the flash page and the login page.
        context = self._mfa_unavailable_context()
        if request.user.is_authenticated and request.session.get('auth_mfa_required'):
            context.update(redirect_url=reverse('authentication:logout'), confirm_button=_('Logout'))
        return render(request, 'flash_message_standalone.html', context)

    def form_valid(self, form: forms.UserCheckOtpCodeForm) -> HttpResponse:
        code = form.cleaned_data.get('code')
        mfa_type = form.cleaned_data.get('mfa_type')
        if mfa_type == MFAType.RadiusPush:
            form.add_error('code', _('Use Send push to verify your sign-in.'))
            return super().form_invalid(form)

        if mfa_type == MFAType.OTP and mfa_type not in self.active_methods:
            # A stale sign-in form must not start enrollment after another method succeeds.
            form.add_error('code', _('The MFA type ({}) is not enabled').format(MFAType.OTP.label))
            return super().form_invalid(form)

        if self.push_attempt:
            self.push_attempt.cancel()

        if mfa_type == MFAType.Face:
            return redirect(reverse('authentication:login-face-capture'))
        elif mfa_type == MFAType.Passkey:
            return redirect('/api/v1/authentication/passkeys/login/')
        return self.do_mfa_check(form, code, mfa_type)

    def do_mfa_check(self, form, code, mfa_type):
        from users.utils import MFABlockUtils

        try:
            self._do_check_user_mfa(code, mfa_type)
            user, ip = self.get_user_from_session(), self.get_request_ip()
            MFABlockUtils(user.username, ip).clean_failed_count()
            return _mfa_success_redirect(self.request)
        except (errors.MFAFailedError, errors.BlockMFAError) as e:
            form.add_error('code', e.msg)
            return super().form_invalid(form)
        except errors.SessionEmptyError:
            return redirect_to_guard_view('session_empty')
        except Exception as e:
            logger.error(e)
            import traceback
            traceback.print_exc()
            return redirect_to_guard_view('unexpect')

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        kwargs['mfa_backends'] = self.mfa_backends
        attempt = self.push_attempt
        kwargs['radius_push_available'] = attempt is not None
        current = attempt.get() if attempt else None
        if current and current['status'] in ACTIVE_STATUSES:
            kwargs['radius_push_attempt_id'] = current['id']
        return kwargs


class UserLoginMFAFaceView(UserFaceCaptureView, UserLoginMFAView):
    def form_valid(self, form):
        return self.do_mfa_check(form, self.code, self.mfa_type)
