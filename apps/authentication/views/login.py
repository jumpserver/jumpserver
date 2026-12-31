# ~*~ coding: utf-8 ~*~
#

from __future__ import unicode_literals

import os
from typing import Any, Callable
from urllib.parse import urlparse, urlsplit, urlunsplit, urlencode

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY
from django.contrib.auth import login as auth_login, logout as auth_logout
from django.db import IntegrityError
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import reverse, redirect
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.utils.functional import Promise
from django.utils.html import format_html
from django.utils.translation import gettext as _, get_language_from_request
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic.base import TemplateView, RedirectView
from django.views.generic.edit import FormView

from common.utils import FlashMessageUtil, safe_next_url, get_logger
from tickets.workflow.errors import WorkflowConfigurationError
from users.models import User
from users.utils import (
    redirect_user_first_login_or_index
)
from .. import mixins, errors
from ..const import LoginRedirectBackend, RSA_PRIVATE_KEY, RSA_PUBLIC_KEY, USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD
from ..forms import get_user_login_form_cls, LoginConfirmReasonForm
from ..utils import AuthMethod, get_auth_methods

__all__ = [
    'UserLoginView', 'UserLogoutView',
    'UserLoginGuardView', 'UserLoginWaitConfirmView',
]

logger = get_logger(__name__)


class UserLoginContextMixin:
    get_user_mfa_context: Callable
    request: HttpRequest
    error_origin: str

    def get_support_auth_methods(self) -> list[AuthMethod]:
        query_params = self.request.GET.copy()
        query_params.pop('admin', None)
        query_string = query_params.urlencode()
        all_methods = get_auth_methods()
        methods = []
        for method in all_methods:
            method = method.copy()
            if not method.get('enabled', False):
                continue
            url = method.get('url', '')
            if query_string and url:
                method['url'] = '{}?{}'.format(url, query_string)
            methods.append(method)
        return methods

    @staticmethod
    def get_forgot_password_url():
        forgot_password_url = reverse('authentication:forgot-previewing')
        forgot_password_url = settings.FORGOT_PASSWORD_URL or forgot_password_url
        return forgot_password_url

    def get_extra_fields_count(self, context):
        count = 0
        if self.get_support_auth_methods():
            count += 1
        form = context.get('form')
        if not form:
            return count
        if set(form.fields.keys()) & {'captcha', 'challenge', 'mfa_type'}:
            count += 1
        if form.errors or form.non_field_errors():
            count += 1
        return count

    def set_csrf_error_if_need(self, context: dict[str, Any]) -> dict[str, Any]:
        if not self.request.GET.get('csrf_failure'):
            return context

        reason = self.request.GET.get('csrf_reason')
        if reason == 'cookie':
            context['csrf_cookie_error'] = True
            context['session_cookie_domain'] = settings.SESSION_COOKIE_DOMAIN
            return context
        if reason == 'token':
            context['csrf_token_error'] = True
            return context

        http_origin = self.request.META.get('HTTP_ORIGIN')
        http_referer = self.request.META.get('HTTP_REFERER')
        http_origin = http_origin or http_referer

        if not http_origin:
            return context

        try:
            origin = urlparse(http_origin)
            context['error_origin'] = str(origin.netloc)
        except ValueError:
            pass
        return context

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        self.set_csrf_error_if_need(context)
        context.update({
            'demo_mode': os.environ.get("DEMO_MODE"),
            'auth_methods': self.get_support_auth_methods(),
            'forgot_password_url': self.get_forgot_password_url(),
            'extra_fields_count': self.get_extra_fields_count(context),
            **self.get_user_mfa_context(self.request.user)
        })
        return context


@method_decorator(sensitive_post_parameters(), name='dispatch')
@method_decorator(csrf_protect, name='dispatch')
@method_decorator(never_cache, name='dispatch')
class UserLoginView(mixins.AuthMixin, UserLoginContextMixin, FormView):
    redirect_field_name = 'next'
    template_name = 'authentication/login.html'

    def redirect_third_party_auth_if_need(self, request: HttpRequest) -> str | None:
        # show jumpserver login page if request http://{JUMP-SERVER}/?admin=1
        if self.request.GET.get("admin", 0):
            return None

        login_to = LoginRedirectBackend.from_setting(settings.LOGIN_REDIRECT_TO_BACKEND)
        if login_to == LoginRedirectBackend.DIRECT:
            return None

        auth_types = [m for m in self.get_support_auth_methods() if m.get('redirect_backend')]
        if not auth_types:
            return None

        auth_method = next((m for m in auth_types if m.get('redirect_backend') == login_to), auth_types[0])
        auth_name, redirect_url = auth_method['name'], auth_method['url']
        next_url = request.GET.get('next') or '/'
        next_url = safe_next_url(next_url, request=request)

        merged_qs_items = dict(request.GET.lists())
        merged_qs_items.pop('next', None)

        merged = {}
        for k, v_list in merged_qs_items.items():
            merged[k] = v_list if len(v_list) > 1 else (v_list[0] if v_list else '')

        merged['next'] = next_url
        query = urlencode(merged, doseq=True)
        u = urlsplit(redirect_url)
        redirect_url = urlunsplit((u.scheme, u.netloc, u.path, query, u.fragment))
        if settings.LOGIN_REDIRECT_MSG_ENABLED:
            message_data = {
                'title': _('Redirecting'),
                'message': _("Redirecting to {} authentication").format(auth_name),
                'redirect_url': redirect_url,
                'interval': 3,
                'has_cancel': True,
                'cancel_url': reverse('authentication:login') + f'?admin=1&{query}'
            }
            redirect_url = FlashMessageUtil.gen_message_url(message_data)
        return redirect_url

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if request.user.is_staff:
            request.session.pop(self.redirect_field_name, None)
            first_login_url = redirect_user_first_login_or_index(
                request, self.redirect_field_name
            )
            return redirect(first_login_url)

        # Here is_staff means authenticated and valid. Django can still identify
        # an expired or disabled account, so end that session before a new login.
        if request.user.is_authenticated:
            auth_logout(request)

        next_page = request.GET.get(self.redirect_field_name)
        if next_page:
            request.session[self.redirect_field_name] = next_page
        else:
            request.session.pop(self.redirect_field_name, None)

        redirect_url = self.redirect_third_party_auth_if_need(request)
        if redirect_url:
            return redirect(redirect_url)
        request.session.set_test_cookie()
        return super().get(request, *args, **kwargs)

    def _check_auth_user_is_valid(self, username: str, password: str, public_key: str) -> User:
        user = super()._check_auth_user_is_valid(username, password, public_key)
        request = self.request
        # A different tab may have signed in since the form was opened. Discard
        # the previous identity before writing this user's approval and MFA state.
        pending_id = request.session.get('user_id')
        if (request.user.is_authenticated and request.user.pk != user.pk) or (
            pending_id and str(pending_id) != str(user.pk)
        ):
            next_page = request.session.get(self.redirect_field_name)
            auth_logout(request)
            if next_page:
                request.session[self.redirect_field_name] = next_page
            request.session['auth_backend'] = getattr(user, 'backend', settings.AUTH_BACKEND_MODEL)
        return user

    def form_valid(self, form):
        if not self.request.session.test_cookie_worked():
            form.add_error(None, _("Login timeout, please try again."))
            # 当 session 过期后，刷新浏览器重新提交依旧会报错，所以需要重新设置 test_cookie
            self.request.session.set_test_cookie()
            return self.form_invalid(form)

        # https://docs.djangoproject.com/en/3.1/topics/http/sessions/#setting-test-cookies
        self.request.session.delete_test_cookie()

        try:
            self.check_user_auth(form.cleaned_data)
        except errors.AuthFailedError as e:
            form.add_error(None, e.msg)
            self.set_login_failed_mark()
            form_cls = get_user_login_form_cls(captcha=True)
            new_form = form_cls(data=form.data)
            new_form._errors = form.errors
            context = self.get_context_data(form=new_form)
            self.request.session.set_test_cookie()
            return self.render_to_response(context)
        except errors.NeedRedirectError as e:
            return redirect(e.url)
        except (
                errors.MFAFailedError,
                errors.BlockMFAError,
                errors.MFACodeRequiredError,
                errors.SMSCodeRequiredError,
                errors.UserPhoneNotSet,
                errors.BlockGlobalIpLoginError
        ) as e:
            form.add_error('code', e.msg)
            return super().form_invalid(form)
        except (IntegrityError,) as e:
            # (1062, "Duplicate entry 'youtester001@example.com' for key 'users_user.email'")
            error = str(e)
            if len(e.args) < 2:
                form.add_error(None, error)
                return super().form_invalid(form)

            msg_list = e.args[1].split("'")
            if len(msg_list) < 4:
                form.add_error(None, error)
                return super().form_invalid(form)

            email, field = msg_list[1], msg_list[3]
            if field == 'users_user.email':
                error = _('User email already exists ({})').format(email)
            form.add_error(None, error)
            return super().form_invalid(form)
        self.clear_rsa_key()
        return self.redirect_to_guard_view()

    def get_form_class(self):
        if self.check_is_need_captcha():
            return get_user_login_form_cls(captcha=True)
        else:
            return get_user_login_form_cls()

    def clear_rsa_key(self):
        self.request.session[RSA_PRIVATE_KEY] = None
        self.request.session[RSA_PUBLIC_KEY] = None


class UserLoginGuardView(mixins.AuthMixin, RedirectView):
    redirect_field_name = USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD
    login_url = reverse_lazy('authentication:login')
    login_mfa_url = reverse_lazy('authentication:login-mfa')
    login_confirm_url = reverse_lazy('authentication:login-wait-confirm')
    query_string = True

    def format_redirect_url(self, url: str | Promise) -> str:
        args = self.request.META.get('QUERY_STRING', '')
        if args and self.query_string:
            return f'{url}?{args}'
        return str(url)

    def login_it(self, user):
        auth_login(self.request, user)

    def get_redirect_url(self, *args: Any, **kwargs: Any) -> str:
        try:
            user = self.get_user_from_session()
            self.check_user_mfa_if_need(user)
            review_required = self.request.session.get('auth_confirm_required')
            self.check_user_login_confirm_if_need(user, create_ticket=False)
        except (errors.CredentialError, errors.SessionEmptyError) as e:
            return self.format_redirect_url(self.login_url)
        except errors.MFARequiredError:
            return self.format_redirect_url(self.login_mfa_url)
        except errors.LoginConfirmBaseError:
            return self.format_redirect_url(self.login_confirm_url)
        except WorkflowConfigurationError as exc:
            logger.warning('Unable to start login approval for user %s: %s', user.pk, exc)
            message = _('The login approval workflow is misconfigured. Unable to log in. Please contact your administrator.')
            auth_logout(self.request)
            self.send_auth_signal(success=False, username=user.username, reason=message)
            return FlashMessageUtil.gen_message_url({
                'title': _('Login confirm'), 'error': message,
                'redirect_url': reverse('authentication:login') + '?admin=1',
                'confirm_button': _('Return'), 'auto_redirect': False,
            })
        except errors.MFAUnsetError as e:
            return e.url
        except errors.PasswordTooSimple as e:
            return e.url
        else:
            auth_backend = getattr(user, 'backend', None) or self.request.session.get('auth_backend')
            pending_third_party = bool(self.request.session.get('auth_third_party_required'))
            mark_third_party_done = (
                (bool(review_required) and pending_third_party)
                or (
                    not pending_third_party
                    and auth_backend in settings.AUTHENTICATION_BACKENDS_THIRD_PARTY
                )
            )
            self.login_it(user)
            if mark_third_party_done:
                # Login guard completes third-party flows whose ACL/review checks already ran
                # (e.g. QR/OAuth callbacks via check_oauth2_auth, or reviewer-exempt SSO).
                self.request.session['auth_third_party_done'] = 1
                self.request.session.pop('auth_third_party_required', None)
            self.send_auth_signal(success=True, user=user)
            self.clear_auth_mark()
            url = redirect_user_first_login_or_index(
                self.request, self.redirect_field_name
            )
            return url

    def get(self, request, *args, **kwargs):
        from django.utils import timezone
        response = super().get(request, *args, **kwargs)
        try:
            request_lang = get_language_from_request(request, check_path=False)
            lang = request.user.lang if request.user.lang else request_lang
            response.set_cookie(
                settings.LANGUAGE_COOKIE_NAME,
                lang,
                expires=timezone.now() + timezone.timedelta(days=365)
            )
        except Exception:
            pass
        return response


@method_decorator(never_cache, name='dispatch')
@method_decorator(csrf_protect, name='dispatch')
class UserLoginWaitConfirmView(mixins.AuthMixin, FormView):
    template_name = 'authentication/login_wait_confirm.html'
    form_class = LoginConfirmReasonForm

    def get_success_url(self):
        query = self.request.GET.urlencode()
        url = reverse('authentication:login-guard')
        return '{}?{}'.format(url, query) if query else url

    def dispatch(self, request, *args, **kwargs):
        try:
            self.user = self.get_user_from_session()
            self.check_user_mfa_if_need(self.user)
            self.check_user_login_confirm_if_need(self.user, create_ticket=False)
        except (errors.CredentialError, errors.SessionEmptyError):
            return redirect('authentication:login')
        except errors.MFARequiredError:
            return redirect('authentication:login-mfa')
        except errors.MFAUnsetError as exc:
            return redirect(exc.url)
        except errors.LoginConfirmBaseError:
            return super().dispatch(request, *args, **kwargs)
        return redirect(self.get_success_url())

    def form_valid(self, form: LoginConfirmReasonForm) -> HttpResponseRedirect:
        try:
            self.check_user_login_confirm_if_need(self.user, reason=form.cleaned_data['reason'])
        except errors.LoginConfirmBaseError:
            pass
        except WorkflowConfigurationError as exc:
            logger.warning('Unable to start login approval for user %s: %s', self.user.pk, exc)
            message = _('The login approval workflow is misconfigured. Unable to log in. Please contact your administrator.')
            auth_logout(self.request)
            self.send_auth_signal(success=False, username=self.user.username, reason=message)
            return redirect(FlashMessageUtil.gen_message_url({
                'title': _('Login confirm'), 'error': message,
                'redirect_url': reverse('authentication:login') + '?admin=1',
                'confirm_button': _('Return'), 'auto_redirect': False,
            }))
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        from tickets.const import TICKET_DETAIL_URL
        ticket = self.get_ticket()
        context = super().get_context_data(**kwargs)
        if ticket:
            ticket_detail_url = TICKET_DETAIL_URL.format(id=ticket.id, type=ticket.type)
            assignees_display = ', '.join([str(assignee) for assignee in ticket.current_assignees])
            msg = format_html(
                _("""Wait for <b>{}</b> confirm, You also can copy link to her/him <br/>
                  Don't close this page"""), assignees_display
            )
        else:
            ticket_detail_url = ''
            msg = _('Login approval is required. You can provide a reason before submitting.')
        context.update({
            "title": _('Login confirm'),
            "msg": msg,
            "ticket_detail_url": ticket_detail_url,
            "ticket": ticket,
        })
        return context


@method_decorator(never_cache, name='dispatch')
class UserLogoutView(TemplateView):
    template_name = 'authentication/logout_success.html'

    def get_backend_logout_url(self):
        backend = self.request.session.get(BACKEND_SESSION_KEY, '')
        if 'OIDC' in backend:
            return settings.AUTH_OPENID_AUTH_LOGOUT_URL_NAME
        elif 'CAS' in backend:
            return settings.CAS_LOGOUT_URL_NAME
        elif 'saml2' in backend:
            return settings.SAML2_LOGOUT_URL_NAME
        elif 'oauth2' in backend:
            return settings.AUTH_OAUTH2_LOGOUT_URL_NAME
        return None

    def get(self, request, *args, **kwargs):
        backend_logout_url = self.get_backend_logout_url()
        if backend_logout_url:
            # Preserve provider logout data until its handler completes, while clearing local caches now.
            from authentication.services.web_session_lock import clear_web_session_cache
            clear_web_session_cache(request.session.session_key)
            return redirect(backend_logout_url)

        auth_logout(request)
        response = super().get(request, *args, **kwargs)
        return response
