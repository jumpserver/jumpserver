# -*- coding: utf-8 -*-
#
import os
import re
from urllib.parse import urlparse

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.http import HttpResponseBadRequest
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.generic import View, TemplateView
from rest_framework.views import APIView

from common.utils import lazyproperty

__all__ = [
    'LunaView', 'I18NView', 'KokoView', 'WsView', 'UIView',
    'ResourceDownload', 'RedirectConfirm'
]


class LunaView(View):
    def get(self, request):
        msg = _(
            "<div>Luna is a separately deployed program, you need to deploy Luna, koko, configure nginx for url distribution,</div> "
            "</div>If you see this page, prove that you are not accessing the nginx listening port. Good luck.</div>")
        return HttpResponse(msg)


class I18NView(View):
    def get(self, request, lang):
        referer_url = request.META.get('HTTP_REFERER', '/')
        if not url_has_allowed_host_and_scheme(
            referer_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            referer_url = '/'
        response = HttpResponseRedirect(referer_url)
        expires = timezone.now() + timezone.timedelta(days=365)
        response.set_cookie(settings.LANGUAGE_COOKIE_NAME, lang, expires=expires)

        if request.user.is_authenticated:
            request.user.lang = lang
        return response


api_url_pattern = re.compile(r'^/api/(?P<app>\w+)/(?P<version>v\d)/(?P<extra>.*)$')


class WsView(APIView):
    ws_port = settings.HTTP_LISTEN_PORT + 1

    def get(self, request):
        msg = _("Websocket server run on port: {}, you should proxy it on nginx"
                .format(self.ws_port))
        return JsonResponse({"msg": msg})


class UIView(View):
    def get(self, request):
        msg = "如果你能看到这个页面，证明你的配置是有问题的，请参考文档设置好nginx, UI由Lina项目提供"
        return HttpResponse(msg)


class KokoView(View):
    def get(self, request):
        msg = _(
            "<div>Koko is a separately deployed program, you need to deploy Koko, configure nginx for url distribution,</div> "
            "</div>If you see this page, prove that you are not accessing the nginx listening port. Good luck.</div>")
        return HttpResponse(msg)


class ResourceDownload(TemplateView):
    template_name = 'resource_download.html'

    @lazyproperty
    def versions_content(self):
        more_downloads = os.environ.get('MORE_DOWNLOADS_URL', '')
        from terminal.const import TINKER_TARGET_VERSION
        default_versions = f"""
        MRD_VERSION=10.6.7
        OPENSSH_VERSION=v9.4.0.0
        TINKER_VERSION={TINKER_TARGET_VERSION}
        VIDEO_PLAYER_VERSION=0.5.2
        """
        version_file = os.path.join(settings.DATA_DIR, 'version.txt')
        try:
            with open(version_file) as f:
                versions = f.read()
        except OSError:
            versions = default_versions

        return f"""
        {versions}
        VENDOR={settings.VENDOR}
        MORE_DOWNLOADS_URL={more_downloads}
        """

    def get_meta_json(self):
        content = self.versions_content
        lines = content.splitlines()
        meta = {}
        for line in lines:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            meta[key] = value

        client_version = ''
        core_version = settings.VERSION.strip().removeprefix('v')
        if core_version != 'dev':
            for version in (meta.get('CLIENT_VERSION', ''), settings.VERSION):
                version = version.strip().removeprefix('v')
                if re.fullmatch(
                    r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
                    r'(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?', version
                ):
                    client_version = version
                    break
        meta['CLIENT_VERSION'] = client_version
        return meta

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        meta = self.get_meta_json()
        context.update(meta)
        return context


def csrf_failure_reason(reason: str) -> str:
    # A stale or missing form token still starts with "CSRF", but the cookie was sent.
    if reason.startswith('CSRF cookie'):
        return 'cookie'
    if reason.startswith('CSRF token'):
        return 'token'
    return 'origin'


def csrf_failure(request: HttpRequest, reason: str = '') -> HttpResponseRedirect:
    from django.shortcuts import reverse
    reason_type = csrf_failure_reason(reason)
    login_url = reverse('authentication:login') + f'?csrf_failure=1&admin=1&csrf_reason={reason_type}'
    return redirect(login_url)


class RedirectConfirm(TemplateView):
    template_name = 'redirect_confirm.html'

    def get(self, request, *args, **kwargs):
        next_url = self.request.GET.get("next")
        if not self.is_valid_url(next_url):
            return HttpResponseBadRequest("Invalid next url")
        return self.render_to_response({"target_url": next_url})

    @staticmethod
    def is_valid_url(url):
        if not url:
            return False
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        if not parsed.scheme or not parsed.netloc:
            return False
        if parsed.scheme not in ['http', 'https', 'jms2']:
            return False
        return True
