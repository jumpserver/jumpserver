# -*- coding: utf-8 -*-
#
import json
from importlib import import_module
from os.path import basename
from datetime import datetime, timezone as datetime_timezone

from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.db.models.signals import post_save
from django.db.models import F, Value, CharField, Q, BooleanField, Case, DateTimeField, When
from django.db.models.functions import Cast
from django.http import HttpResponse, FileResponse, Http404, JsonResponse
from django.utils.translation import gettext
from django.utils.encoding import escape_uri_path
from django_celery_beat.models import PeriodicTask
from drf_spectacular.utils import extend_schema
from rest_framework.request import Request
from rest_framework import generics
from rest_framework import status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.exceptions import ValidationError
from jumpserver.rewriting.pagination import MaxLimitOffsetPagination

from common.api import CommonApiMixin, ReportExportMixin
from common.const.http import GET, POST
from common.drf.filters import DatetimeRangeFilterBackend
from common.drf.throttling import FileTransferThrottle
from common.permissions import IsServiceAccount
from common.sessions import session_login_policies
from common.sessions.cache import user_session_manager
from common.storage.ftp_file import FTPFileStorageHandler
from common.utils import is_uuid, get_logger, lazyproperty
from ops.const import Types
from ops.models import Job
from orgs.mixins.api import OrgReadonlyModelViewSet, OrgModelViewSet
from orgs.models import Organization
from orgs.utils import current_org, tmp_to_root_org
from rbac.permissions import RBACPermission
from terminal.models import default_storage
from tickets.filters import TicketFilter
from tickets.reporting import TicketReportExporter
from tickets.serializers.ticket import TicketSerializer
from users.models import User
from .backends import TYPE_ENGINE_MAPPING
from .const import ActivityChoices, ActionChoices
from .filters import (
    FTPLogFilterSet, JobLogFilterSet, OperateLogFilterSet,
    JobsAuditFilterSet,
    PasswordChangeLogFilterSet,
    UserLoginLogFilterSet, UserSessionFilterSet, ClientUserSessionFilterSet,
)
from .models import (
    FTPLog, UserLoginLog, OperateLog, PasswordChangeLog,
    ActivityLog, JobLog, TicketAudit, UserSession, IntegrationApplicationLog
)
from .reporting import (
    FTPLogReportExporter, UserLoginLogReportExporter, PasswordChangeLogReportExporter,
    OperateLogReportExporter, JobsAuditReportExporter,
    JobLogAuditReportExporter,
)
from .serializers import (
    FTPLogSerializer, FTPLogBatchSerializer, UserLoginLogSerializer, JobLogSerializer,
    OperateLogSerializer, OperateLogActionDetailSerializer,
    PasswordChangeLogSerializer, ActivityUnionLogSerializer,
    FileSerializer, UserSessionSerializer, JobsAuditSerializer,
    OperateLogFullSerializer, ServiceAccessLogSerializer
)
from .utils import construct_userlogin_usernames, record_operate_log_and_activity_log
from .ftp import ftp_log_sources

logger = get_logger(__name__)


class ServiceAccessLogViewSet(OrgReadonlyModelViewSet):
    model = IntegrationApplicationLog
    serializer_class = ServiceAccessLogSerializer
    extra_filter_backends = [DatetimeRangeFilterBackend]
    date_range_filter_fields = [('datetime', ('date_from', 'date_to'))]
    filterset_fields = [
        'id', 'service', 'service_id', 'asset', 'asset_id', 'account', 'account_id',
        'remote_addr', 'instance_id', 'source', 'result', 'credential_id',
        'credential_key', 'revision', 'summary',
    ]
    search_fields = ['id', 'service', 'service_id', 'asset', 'account', 'instance_id',
                     'remote_addr', 'credential_key', 'summary']
    ordering_fields = ['datetime']
    ordering = ['-datetime', '-id']

    def get_queryset(self):
        from accounts.models import IntegrationApplication
        queryset = super().get_queryset()
        if not current_org.is_root():
            application_ids = IntegrationApplication.objects.filter(org_id=str(current_org.id)).values('id')
            queryset = queryset.filter(
                Q(org_id=str(current_org.id)) | Q(org_id='', service_id__in=application_ids)
            )
        return queryset


class JobLogAuditViewSet(ReportExportMixin, OrgReadonlyModelViewSet):
    model = JobLog
    filterset_class = JobLogFilterSet
    report_exporter_class = JobLogAuditReportExporter
    extra_filter_backends = [DatetimeRangeFilterBackend]
    date_range_filter_fields = [
        ('date_start', ('date_from', 'date_to'))
    ]
    search_fields = ['creator_display', 'creator__name', 'creator__username', 'material']
    serializer_class = JobLogSerializer
    ordering_fields = [
        'material', 'job_type', 'date_start', 'date_finished',
    ]
    ordering = ['-date_start']


class JobsAuditViewSet(ReportExportMixin, OrgModelViewSet):
    model = Job
    search_fields = ['creator__name', 'args', 'name']
    filterset_class = JobsAuditFilterSet
    serializer_class = JobsAuditSerializer
    report_exporter_class = JobsAuditReportExporter
    ordering_fields = [
        'name', 'args', 'type', 'crontab', 'interval', 'created_by',
        'is_periodic',
    ]
    ordering = ['-is_periodic', '-date_updated']
    http_method_names = ['get', 'options', 'patch']

    def get_queryset(self):
        queryset = super().get_queryset()
        queryset = queryset.exclude(type=Types.upload_file).filter(instant=False)
        return queryset

    def perform_update(self, serializer):
        job = self.get_object()
        is_periodic = serializer.validated_data.get('is_periodic')
        if job.is_periodic != is_periodic:
            job.is_periodic = is_periodic
            job.save()
        name, task, args, kwargs = job.get_register_task()
        task_obj = PeriodicTask.objects.filter(name=name).first()
        if task_obj:
            is_periodic = job.is_periodic
            if task_obj.enabled != is_periodic:
                task_obj.enabled = is_periodic
                task_obj.save()
        return super().perform_update(serializer)


class FTPLogViewSet(ReportExportMixin, OrgModelViewSet):
    model = FTPLog
    serializer_class = FTPLogSerializer
    report_exporter_class = FTPLogReportExporter
    extra_filter_backends = [DatetimeRangeFilterBackend]
    date_range_filter_fields = [
        ('date_start', ('date_from', 'date_to'))
    ]
    filterset_class = FTPLogFilterSet
    search_fields = [
        'id', 'user', 'asset', 'account', 'filename', 'remote_addr',
        'session',
    ]
    ordering = ['-date_start']
    http_method_names = ['post', 'get', 'head', 'options', 'patch']
    rbac_perms = {
        'download': 'audits.view_ftplog',
        'batch': 'audits.add_ftplog',
    }

    @classmethod
    def as_view(cls, actions=None, **initkwargs):
        view = super().as_view(actions, **initkwargs)
        # 下载文件可能要从外部存储拉取, 耗时取决于文件大小, 放在请求事务 (ATOMIC_REQUESTS)
        # 里会产生长事务。只对下载路由关闭请求事务, 其他路由不受影响
        if actions and set(actions.values()) == {'download'}:
            view = transaction.non_atomic_requests(view)
        return view

    def get_serializer(self, *args, **kwargs):
        context = kwargs.setdefault('context', self.get_serializer_context())
        if args and args[0] is not None:
            if kwargs.get('many'):
                rows = list(args[0])
                args = (rows, *args[1:])
            else:
                rows = [args[0]]
            context['ftp_sources'] = ftp_log_sources(rows)
        return super().get_serializer(*args, **kwargs)

    @extend_schema(responses={204: None})
    @action(methods=[POST], detail=False, permission_classes=[IsServiceAccount, RBACPermission],
            serializer_class=FTPLogBatchSerializer)
    @transaction.atomic
    def batch(self, request: Request) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rows = serializer.validated_data['logs']
        ids = [row['id'] for row in rows]
        if len(set(ids)) != len(ids):
            raise ValidationError({'logs': 'Duplicate FTP log ID'})
        existing = FTPLog.objects.in_bulk(ids)
        pending = []
        for row in rows:
            if not current_org.is_root():
                row['org_id'] = current_org.id
            elif not row.get('org_id'):
                raise ValidationError({'logs': 'FTP log organization is required'})
            previous = existing.get(row['id'])
            if previous is not None:
                if any(getattr(previous, key) != value for key, value in row.items()):
                    raise ValidationError({'logs': 'Conflicting FTP log ID'})
                continue
            pending.append(FTPLog(**row))
        if pending:
            try:
                FTPLog.objects.bulk_create(pending)
            except IntegrityError as exc:
                # A concurrent insert or another organization's ID is not visible in the initial lookup.
                raise ValidationError({'logs': 'Conflicting FTP log ID'}) from exc
            for log in pending:
                post_save.send(sender=FTPLog, instance=log, created=True)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_queryset(self) -> models.QuerySet[FTPLog]:
        queryset = super().get_queryset()
        if self.action == 'upload':
            # Serialize retries for the same log, including a lost upload response.
            return queryset.select_for_update()
        return queryset

    def get_storage(self):
        return FTPFileStorageHandler(self.get_object())

    @action(
        methods=[GET], detail=True, permission_classes=[RBACPermission, ],
        throttle_classes=[FileTransferThrottle],
        url_path='file/download'
    )
    def download(self, request, *args, **kwargs):
        ftp_log = self.get_object()
        ftp_storage = self.get_storage()
        local_path, url = ftp_storage.get_file_path_url()
        if local_path is None:
            logger.warning('FTP file unavailable for log %s: %s', ftp_log.id, url)
            return JsonResponse({
                'detail': gettext('File not found'),
                'code': 'file_not_found',
            }, status=status.HTTP_404_NOT_FOUND)

        file = open(default_storage.path(local_path), 'rb')
        response = FileResponse(file)
        response['Content-Type'] = 'application/octet-stream'
        filename = escape_uri_path(basename(ftp_log.filename))
        response["Content-Disposition"] = "attachment; filename*=UTF-8''{}".format(filename)

        record_operate_log_and_activity_log(
            [ftp_log.id], ActionChoices.download, '', self.model,
            resource_display=f'{ftp_log.asset}: {ftp_log.filename}',
        )
        return response

    @action(methods=[POST], detail=True, permission_classes=[IsServiceAccount, ],
            throttle_classes=[FileTransferThrottle],
            serializer_class=FileSerializer)
    @transaction.atomic(savepoint=False)
    def upload(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            msg = 'Upload data invalid: {}'.format(serializer.errors)
            logger.error(msg)
            return Response({'msg': serializer.errors}, status=401)

        ftp_log = self.get_object()
        name = ftp_log.filepath
        if not ftp_log.has_file:
            file = serializer.validated_data['file']
            name, err = ftp_log.save_file_to_storage(file)
            if not name:
                msg = "Failed save file `{}`: {}".format(ftp_log.id, err)
                logger.error(msg)
                return Response({'msg': str(err)}, status=400)
            ftp_log.has_file = True
            ftp_log.save(update_fields=['has_file'])
        return Response({'url': default_storage.url(name), 'has_file': True}, status=201)


class UserLoginCommonMixin(ReportExportMixin):
    model = UserLoginLog
    serializer_class = UserLoginLogSerializer
    report_exporter_class = UserLoginLogReportExporter
    extra_filter_backends = [DatetimeRangeFilterBackend]
    date_range_filter_fields = [
        ('datetime', ('date_from', 'date_to'))
    ]
    filterset_class = UserLoginLogFilterSet
    search_fields = [
        'id', 'username', 'ip', 'city', 'user_agent',
    ]


class UserLoginLogViewSet(UserLoginCommonMixin, OrgReadonlyModelViewSet):
    @staticmethod
    def get_org_member_usernames():
        user_queryset = current_org.get_members()
        users = construct_userlogin_usernames(user_queryset)
        return users

    def get_queryset(self) -> models.QuerySet[UserLoginLog]:
        queryset = super().get_queryset()
        queryset = queryset.model.filter_queryset_by_org(queryset)
        return queryset.annotate(_show_audit_reason=Value(True))


class MyLoginLogViewSet(UserLoginCommonMixin, OrgReadonlyModelViewSet):
    chat_ai_required_permissions = ()
    permission_classes = [IsAuthenticated]

    def get_queryset(self) -> models.QuerySet[UserLoginLog]:
        username = self.request.user.username
        # Login logs store either the bare username or "display name(username)".
        return super().get_queryset().filter(Q(username=username) | Q(username__endswith=f'({username})'))


class ResourceActivityAPIView(generics.ListAPIView):
    serializer_class = ActivityUnionLogSerializer
    ordering_fields = ['datetime']
    rbac_perms = {
        'GET': 'audits.view_activitylog',
    }

    @property
    def org_filter(self) -> Q:
        if current_org.is_root():
            return Q()
        scope = Q(org_id=Organization.SYSTEM_ID) | Q(org_id=current_org.id)
        if self.request.query_params.get('resource_id'):
            scope |= Q(org_id='') | Q(org_id=Organization.ROOT_ID)
        return scope

    def get_queryset(self) -> models.QuerySet[ActivityLog]:
        scope = self.org_filter
        resource_id = self.request.query_params.get('resource_id')
        with tmp_to_root_org():
            return ActivityLog.objects.filter(scope, resource_id=resource_id)

    def get_operate_log_queryset(self) -> models.QuerySet[OperateLog]:
        scope = self.org_filter
        resource_id = self.request.query_params.get('resource_id')
        target = Q(resource_id=resource_id)
        with tmp_to_root_org():
            if is_uuid(resource_id):
                user = User.objects.filter(id=resource_id).first()
                if user is not None:
                    target |= Q(user=str(user))
            return OperateLog.objects.filter(scope, target)

    def filter_queryset(self, queryset: models.QuerySet) -> models.QuerySet:
        # Apply ID filters and ordering to both sources before slicing. Django
        # cannot filter the combined result, and earlier records may match.
        limit = 30
        fields = ('id', 'datetime', 'r_detail', 'r_detail_id', 'r_user', 'r_action', 'r_type')
        activities = super().filter_queryset(queryset).annotate(
            r_type=F('type'), r_detail_id=Cast(F('detail_id'), CharField()),
            r_detail=F('detail'), r_user=Value(None, CharField()),
            r_action=Value(None, CharField()),
        ).values(*fields)
        operations = super().filter_queryset(self.get_operate_log_queryset()).annotate(
            r_type=Value(ActivityChoices.operate_log, CharField()),
            r_detail_id=Cast(F('id'), CharField()), r_detail=Value(None, CharField()),
            r_user=F('user'), r_action=F('action'),
        ).values(*fields)
        ordering = activities.query.order_by or ('-datetime',)
        # union() returns a sliced operand unchanged when its left side is none().
        if activities.query.is_empty():
            return operations.order_by(*ordering)[:limit]
        return activities[:limit].union(operations[:limit]).order_by(*ordering)[:limit]


class OperateLogViewSet(ReportExportMixin, OrgReadonlyModelViewSet):
    model = OperateLog
    serializer_class = OperateLogSerializer
    report_exporter_class = OperateLogReportExporter
    extra_filter_backends = [DatetimeRangeFilterBackend]
    date_range_filter_fields = [
        ('datetime', ('date_from', 'date_to'))
    ]
    filterset_class = OperateLogFilterSet
    search_fields = ['resource', 'user']
    ordering = ['-datetime']

    @property
    def uses_database_filters(self) -> bool:
        # The store may fall back to SQL per request. OPTIONS must not probe it.
        return not settings.OPERATE_LOG_ELASTICSEARCH_CONFIG

    @lazyproperty
    def is_action_detail(self):
        return self.detail and self.request.query_params.get('type') == 'action_detail'

    def get_serializer_class(self):
        if self.is_action_detail:
            return OperateLogActionDetailSerializer
        elif self.request.query_params.get('format'):
            return OperateLogFullSerializer
        return OperateLogSerializer

    def get_queryset(self) -> models.QuerySet[OperateLog]:
        current_org_id = str(current_org.id)

        with tmp_to_root_org():
            qs = OperateLog.objects.all()
            if current_org_id != Organization.ROOT_ID:
                filtered_org_ids = {current_org_id}
                if current_org_id == Organization.DEFAULT_ID:
                    filtered_org_ids.update(Organization.INTERNAL_IDS)
                if self.is_action_detail:
                    filtered_org_ids.add(Organization.SYSTEM_ID)
                qs = OperateLog.objects.filter(org_id__in=filtered_org_ids)

        es_config = settings.OPERATE_LOG_ELASTICSEARCH_CONFIG
        if es_config:
            engine_mod = import_module(TYPE_ENGINE_MAPPING['es'])
            store = engine_mod.OperateLogStore(es_config)
            if store.ping(timeout=2):
                from common.plugins.es import QuerySet as ESQuerySet

                qs = ESQuerySet(store)
                qs.model = OperateLog
        return qs


class PasswordChangeLogViewSet(ReportExportMixin, OrgReadonlyModelViewSet):
    chat_ai_safe_sensitive_actions = ('list', 'retrieve')
    model = PasswordChangeLog
    serializer_class = PasswordChangeLogSerializer
    report_exporter_class = PasswordChangeLogReportExporter
    extra_filter_backends = [DatetimeRangeFilterBackend]
    date_range_filter_fields = [
        ('datetime', ('date_from', 'date_to'))
    ]
    filterset_class = PasswordChangeLogFilterSet
    search_fields = ['id', 'user', 'change_by', 'remote_addr']
    ordering = ['-datetime']

    def get_queryset(self):
        queryset = super().get_queryset()
        return self.model.filter_queryset_by_org(queryset)


class TicketAuditViewSet(ReportExportMixin, OrgReadonlyModelViewSet):
    model = TicketAudit
    reload_page = False
    report_exporter_class = TicketReportExporter
    serializer_class = TicketSerializer
    filterset_class = TicketFilter
    extra_filter_backends = [DatetimeRangeFilterBackend]
    date_range_filter_fields = [
        ('date_created', ('date_from', 'date_to'))
    ]
    search_fields = ['title', 'type', 'status']
    ordering_fields = [
        'title', 'serial_num', 'type', 'state', 'status', 'applicant',
        'date_created',
    ]
    ordering = ('-date_created',)
    permission_classes = [RBACPermission]

    def get_queryset(self):
        queryset = self.model.objects.all()
        if not current_org.is_root():
            queryset = queryset.filter(org_id=str(current_org.id))
        return queryset


class UserDevicePagination(MaxLimitOffsetPagination):
    def get_count(self, queryset):
        # Preserve both projections when counting the SQL union.
        return queryset.count()


class UserSessionViewSet(CommonApiMixin, viewsets.ModelViewSet):
    # Union rows must not be reloaded as Web-only UserSession objects.
    reload_page = False
    http_method_names = ('get', 'post', 'head', 'options', 'trace')
    serializer_class = UserSessionSerializer
    pagination_class = UserDevicePagination
    page_no_limit = True  # Apply the unpaged cap after merging both sources.
    ordering_fields = ('id', 'date_created', 'ip', 'type', 'backend', 'is_active')
    device_fields = (
        'id', 'user_id', 'ip', 'city', 'user_agent', 'type', 'backend',
        'date_created', 'is_active', 'date_expired', 'is_locked', 'key',
        'policy_expires_at',
    )
    filterset_class = UserSessionFilterSet
    search_fields = [
        'id', 'user__name', 'user__username', 'ip', 'city',
        'backend', 'user_agent',
    ]
    rbac_perms = {
        'offline': ['audits.offline_usersession']
    }

    @property
    def org_user_ids(self):
        user_ids = current_org.get_members().values_list('id', flat=True)
        return user_ids

    @lazyproperty
    def needs_web_activity(self) -> bool:
        params = self.request.query_params
        if any(name.split('__', 1)[0] == 'is_active' for name in params):
            return True
        if 'filter_or' in params:
            # Inspect decoded keys so JSON escapes and unrelated OR groups
            # work as expected. The filter backend validates the full query.
            try:
                groups = json.loads(params['filter_or'])
                if any('is_active' in term for group in groups for term in group):
                    return True
            except (TypeError, ValueError, RecursionError):
                pass
        order = params.get(api_settings.ORDERING_PARAM, '').split(',')
        return any(field.strip().lstrip('-') == 'is_active' for field in order)

    @lazyproperty
    def web_session_keys(self) -> list[str] | models.QuerySet:
        # Keep DB sessions in a subquery unless filtering/sorting requires a
        # snapshot of the actual keys. Redis must enumerate the keys once.
        return user_session_manager.get_keys(as_subquery=not self.needs_web_activity)

    def get_queryset(self) -> models.QuerySet[UserSession]:
        queryset = UserSession.objects.filter(key__in=self.web_session_keys)
        if current_org.is_root():
            return queryset
        user_ids = self.org_user_ids
        queryset = queryset.filter(user_id__in=user_ids)
        return queryset

    def get_client_queryset(self):
        from authentication.services.client_login_session import online_device_client_sessions

        queryset = online_device_client_sessions().annotate(
            date_created=F('authenticated_at'), city=Value('', CharField()), type=Value('C', CharField()),
            backend=Value('OAuth2', CharField()), key=Value('', CharField()),
        )
        if not current_org.is_root():
            queryset = queryset.filter(user_id__in=self.org_user_ids)
        return queryset

    def device_rows(self, rows: list[dict], web_policies: dict[str, dict] | None = None) -> list[dict]:
        if not rows:
            return rows
        from authentication.services.client_login_session import client_login_policy
        from authentication.services.idle_lock import (
            IDLE_LOCK_CATEGORY, PERSONAL_SETTINGS, effective_idle_lock_time,
            idle_lock_limits, personal_client_login_policy,
        )
        from common.sessions import policy_locked, policy_expiry
        from users.models import Preference
        from .models import _get_city_display

        users = User.objects.in_bulk({row['user_id'] for row in rows})
        preferences = {user_id: {} for user_id in users}
        for user_id, name, value in Preference.objects.filter(
            user_id__in=users, category=IDLE_LOCK_CATEGORY, name__in=PERSONAL_SETTINGS,
        ).values_list('user_id', 'name', 'value'):
            preferences[user_id][name] = value
        if web_policies is None:
            web_policies = session_login_policies(row['key'] for row in rows if row['type'] != 'C')
        web_idle_limit = idle_lock_limits(use_cache=True)['web_idle_lock_time']
        client_policy = client_login_policy() if any(row['type'] == 'C' for row in rows) else None
        for row in rows:
            row['user'] = users[row['user_id']]
            row['city_display'] = _get_city_display(row['ip'], row['city'])
            row['backend_display'] = gettext(row['backend'])
            personal = preferences[row['user_id']]
            if row['type'] == 'C':
                policy = personal_client_login_policy(row['user_id'], client_policy, preferences=personal)
                grace = row['policy_expires_at']
                row['session_policy'] = {
                    'duration': policy['max_session_time'] * 60, 'renew': False,
                    'reauth_on_exit': policy['reauth_on_exit'], 'idle_lock_time': policy['idle_lock_time'],
                    'grace_expires_at': grace.isoformat() if grace else None,
                }
            else:
                policy = web_policies.get(row['key'])
                row['is_active'] = bool(policy)
                row['is_locked'] = policy_locked(policy)
                row['date_expired'] = (
                    datetime.fromtimestamp(policy_expiry(policy),
                                           tz=datetime_timezone.utc) if policy
                    else None
                )
                row['session_policy'] = {
                    'duration': policy['duration'], 'renew': policy['renew'],
                    'reauth_on_exit': policy['browser_close'],
                    'idle_lock_time': effective_idle_lock_time(
                        web_idle_limit, int(personal['web_idle_lock_time']) if 'web_idle_lock_time' in personal else None,
                    ), 'grace_expires_at': None,
                } if policy else None
        return rows

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        policies = None
        active = Value(False, BooleanField())
        if self.needs_web_activity:
            policies = session_login_policies(self.web_session_keys)
            # The queryset is already limited to live keys. Test the smaller
            # set so a mostly active population needs only a short IN clause.
            use_active = len(policies) <= len(self.web_session_keys) // 2
            keys = list(policies) if use_active else set(self.web_session_keys).difference(policies)
            active = Case(When(key__in=keys, then=use_active), default=not use_active, output_field=BooleanField())
        web = self.filter_queryset(self.get_queryset().annotate(
            is_active=active,
            # Keep the union projection aligned; Web lock state comes from Session below.
            is_locked=Value(False, BooleanField()),
            date_expired=Value(None, DateTimeField()),
            policy_expires_at=Value(None, DateTimeField()),
        ))
        original_filterset = self.filterset_class
        self.filterset_class = ClientUserSessionFilterSet
        try:
            client = self.filter_queryset(self.get_client_queryset())
        finally:
            self.filterset_class = original_filterset
        ordering = web.query.order_by or ('-date_created',)
        queryset = web.order_by().values(*self.device_fields).union(
            client.order_by().values(*self.device_fields), all=True,
        ).order_by(*ordering, 'id')
        page = self.paginate_queryset(queryset)
        if page is None and settings.DEFAULT_PAGE_SIZE:
            queryset = queryset[:settings.DEFAULT_PAGE_SIZE]
        rows = self.device_rows(list(page if page is not None else queryset), policies)
        data = self.get_serializer(rows, many=True).data
        return self.get_paginated_response(data) if page is not None else Response(data)

    def retrieve(self, request, *args, **kwargs):
        pk = kwargs.get(self.lookup_field)
        if not is_uuid(pk):
            raise Http404
        instance = self.get_queryset().filter(pk=pk).first()
        if instance is not None:
            self.check_object_permissions(request, instance)
            row = {field: getattr(instance, field, None) for field in self.device_fields}
            return Response(self.get_serializer(self.device_rows([row])[0]).data)
        row = self.get_client_queryset().filter(pk=pk).values(*self.device_fields).first()
        if row is None:
            raise Http404
        self.check_object_permissions(request, row)
        return Response(self.get_serializer(self.device_rows([row])[0]).data)

    @action(['POST'], detail=False, url_path='offline')
    def offline(self, request, *args, **kwargs):
        ids = request.data.get('ids', [])
        if not isinstance(ids, list) or not all(isinstance(pk, str) and is_uuid(pk) for pk in ids):
            raise ValidationError({'ids': 'Expected a list of session UUIDs.'})
        queryset = self.get_queryset()
        session_key = request.session.session_key
        queryset = queryset.exclude(key=session_key).filter(id__in=ids)
        keys = queryset.values_list('key', flat=True)
        for key in keys:
            user_session_manager.remove(key)
        queryset.delete()

        from authentication.services.client_login_session import revoke_session
        clients = self.get_client_queryset().filter(pk__in=ids)
        current_client = getattr(request, 'client_login_session', None)
        if current_client is not None:
            clients = clients.exclude(pk=current_client.pk)
        for client in clients:
            revoke_session(client, 'security_revoke')
        return Response(status=status.HTTP_200_OK)
