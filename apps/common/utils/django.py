# -*- coding: utf-8 -*-
#
import re
from collections.abc import Callable as _Callable, Iterable as _Iterable, Sequence as _Sequence
from datetime import datetime as _datetime, timedelta as _timedelta
from types import ModuleType as _ModuleType
from typing import Any as _Any, cast as _cast

from django.conf import settings
from django.db import models
from django.db.models.signals import post_save, pre_save
from django.http import HttpRequest as _HttpRequest, HttpResponseBase as _HttpResponseBase
from django.urls import reverse as dj_reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from rest_framework.request import Request as _Request

UUID_PATTERN = re.compile(r'[0-9a-zA-Z\-]{36}')


def reverse(
        view_name: str | _Callable[..., _HttpResponseBase],
        urlconf: str | _ModuleType | None = None,
        args: _Sequence[object] | None = None,
        kwargs: dict[str, _Any] | None = None,
        current_app: str | None = None, external: bool = False, api_to_ui: bool = False,
        is_console: bool = False, is_audit: bool = False, is_workbench: bool = False,
) -> str:
    # Django also accepts a URLconf module object.
    url = dj_reverse(view_name, urlconf=_cast(str | None, urlconf), args=args,
                     kwargs=kwargs, current_app=current_app)

    if external:
        site_url = settings.SITE_URL
        url = site_url.strip('/') + url
    if api_to_ui:
        replace_str = 'ui/#'
        if is_console:
            replace_str += '/console'
        elif is_audit:
            replace_str += '/audit'
        elif is_workbench:
            replace_str += '/workbench'

        url = url.replace('api/v1', replace_str).rstrip('/')
    return url


def get_object_or_none[ModelT: models.Model](model: type[ModelT], **kwargs: object) -> ModelT | None:
    try:
        obj = model.objects.get(**kwargs)
    except model.DoesNotExist:
        return None
    return obj


def date_expired_default() -> _datetime:
    try:
        years = int(settings.DEFAULT_EXPIRED_YEARS)
    except TypeError:
        years = 70
    return timezone.now() + _timedelta(days=365 * years)


def user_date_expired_default() -> _datetime:
    try:
        days = int(settings.USER_DEFAULT_EXPIRED_DAYS)
    except TypeError:
        days = 25550
    return timezone.now() + _timedelta(days=days)


def asset_permission_date_expired_default() -> _datetime:
    try:
        days = int(settings.ASSET_PERMISSION_DEFAULT_EXPIRED_DAYS)
    except TypeError:
        days = 25550
    return timezone.now() + _timedelta(days=days)


def union_queryset[ModelT: models.Model](
        *args: models.QuerySet[ModelT],
        base_queryset: models.QuerySet[ModelT] | models.Manager[ModelT] | None = None,
) -> models.QuerySet[ModelT]:
    if len(args) == 1:
        return args[0]
    elif len(args) == 0:
        raise ValueError("args is empty")
    querysets = [q.order_by() for q in args]
    sub_query = querysets[0].union(*querysets[1:])
    queryset_id = list(sub_query.values_list('id', flat=True))
    if base_queryset is None:
        base_queryset = querysets[0].model.objects
    queryset = base_queryset.filter(id__in=queryset_id)
    return queryset


def get_log_keep_day(s: str, defaults: int = 200) -> int:
    try:
        days = int(getattr(settings, s))
    except ValueError:
        days = defaults
    return days


def bulk_create_with_signal[ModelT: models.Model](
        cls: type[ModelT], items: _Iterable[ModelT], **kwargs: _Any,
) -> list[ModelT]:
    for i in items:
        pre_save.send(sender=cls, instance=i)
    result = cls.objects.bulk_create(items, **kwargs)
    for i in items:
        post_save.send(sender=cls, instance=i, created=True)
    return result


def get_request_os(request: _HttpRequest | _Request) -> str:
    """获取请求的操作系统"""
    agent = request.META.get('HTTP_USER_AGENT', '').lower()

    if 'windows' in agent:
        return 'windows'
    elif 'mac' in agent:
        return 'mac'
    elif 'linux' in agent:
        return 'linux'
    else:
        return 'unknown'


def safe_next_url(next_url: str | None, request: _HttpRequest | _Request | None = None) -> str:
    safe_hosts = [*settings.ALLOWED_HOSTS]
    if request:
        safe_hosts.append(request.get_host())
    if not next_url or not url_has_allowed_host_and_scheme(next_url, safe_hosts):
        next_url = '/'
    return next_url


def format_email_subject(subject: object, prefix: object = None) -> str:
    if prefix is None:
        prefix = settings.EMAIL_SUBJECT_PREFIX
    prefix = str(prefix or '').rstrip()
    subject = str(subject or '')
    if not prefix:
        return subject
    return prefix + (' ' + subject.lstrip() if subject.strip() else '')


def send_mail(
        subject: str, message: str, recipient: str | _Sequence[str] | None = None, **kwargs: _Any,
) -> None:
    from django.core.mail import send_mail as django_send_mail

    subject = format_email_subject(subject)
    from_email = settings.EMAIL_FROM or settings.EMAIL_HOST_USER
    recipient_list = [recipient] if isinstance(recipient, str) else (recipient or ())

    django_send_mail(subject, message, from_email, recipient_list, **kwargs)
