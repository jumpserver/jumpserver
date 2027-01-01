# -*- coding: utf-8 -*-
#
import io
import os
import tarfile
import tempfile
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import F, QuerySet
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, reverse
from django.utils import translation
from django.utils.encoding import escape_uri_path
from django.utils.translation import gettext, gettext as _, gettext_lazy, gettext_noop
from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema
from rest_framework import generics
from rest_framework import viewsets, views
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.status import HTTP_201_CREATED, HTTP_400_BAD_REQUEST, HTTP_409_CONFLICT, HTTP_503_SERVICE_UNAVAILABLE

from audits.const import ActionChoices
from audits.handler import create_or_update_operate_log
from audits.utils import record_operate_log_and_activity_log
from common.api import AsyncApiMixin, ReportExportMixin
from common.const.http import GET, POST
from common.db.utils import close_idle_db_connections
from common.drf.filters import BaseFilterSet, ResourceFilter
from common.drf.filters import DatetimeRangeFilterBackend
from common.drf.renders import PassthroughRenderer
from common.drf.throttling import FileTransferThrottle
from common.permissions import IsServiceAccount
from common.storage.replay import ReplayStorageHandler, SessionPartReplayStorageHandler
from common.utils import data_to_json, is_uuid, i18n_fmt
from common.utils import get_logger, get_object_or_none
from orgs.mixins.api import OrgBulkModelViewSet
from orgs.utils import tmp_to_root_org, tmp_to_org
from rbac.permissions import RBACPermission
from terminal import serializers
from terminal.backends.command.multi import count_session_commands
from terminal.const import TerminalType, LoginFrom
from terminal.models import Session
from terminal.permissions import IsSessionAssignee
from terminal.reporting import SessionReportExporter
from terminal.session_lifecycle import lifecycle_events_map, reasons_map
from terminal.utils import is_session_approver
from users.models import User

if TYPE_CHECKING:
    from rest_framework.decorators import ViewSetAction

__all__ = [
    'SessionViewSet', 'SessionReplayViewSet',
    'SessionJoinValidateAPI', 'MySessionAPIView'
]

logger = get_logger(__name__)

REPLAY_OP = gettext_noop('User %s %s session %s replay')


class MySessionAPIView(generics.ListAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = serializers.SessionSerializer

    def get_queryset(self) -> QuerySet[Session]:
        return Session.objects.filter(user_id=self.request.user.pk).select_related('terminal')


class SessionFilterSet(BaseFilterSet):
    category = filters.ChoiceFilter(
        choices=[('agent', gettext_lazy('Agent')), ('user', gettext_lazy('User operation'))],
        method='filter_category', label=gettext_lazy('Operation type'),
    )
    user = filters.CharFilter(
        lookup_expr='iexact', label=gettext_lazy('User name')
    )
    asset = filters.CharFilter(
        lookup_expr='iexact', label=gettext_lazy('Asset name')
    )
    account = filters.CharFilter(
        lookup_expr='iexact', label=gettext_lazy('Account name')
    )
    terminal = ResourceFilter(
        method='filter_terminal', label=gettext_lazy('Terminal name or ID'),
        display_labels={
            'name': gettext_lazy('Terminal name'),
            'id': gettext_lazy('Terminal ID'),
        },
    )

    class Meta:
        model = Session
        fields = [
            "user", "user_id", "asset", "asset_id", "account", "remote_addr",
            "protocol", "is_finished", 'login_from', 'terminal', 'category'
        ]

    @staticmethod
    def filter_category(queryset, name, value):
        return (
            queryset.filter(login_from=LoginFrom.AG)
            if value == 'agent'
            else queryset.exclude(login_from=LoginFrom.AG)
        )

    @staticmethod
    def filter_terminal(queryset, name, value):
        if is_uuid(value):
            return queryset.filter(terminal__id=value)
        else:
            return queryset.filter(terminal__name=value)


class SessionViewSet(ReportExportMixin, OrgBulkModelViewSet):
    model = Session
    reload_page = False
    report_exporter_class = SessionReportExporter
    serializer_classes = {
        'default': serializers.SessionSerializer,
        'display': serializers.SessionDisplaySerializer,
        'lifecycle_log': serializers.SessionLifecycleLogSerializer,
    }
    search_fields = [
        "user", "asset", "account", "remote_addr",
        "protocol", "is_finished", 'login_from',
    ]
    filterset_class = SessionFilterSet
    date_range_filter_fields = [
        ('date_start', ('date_from', 'date_to'))
    ]
    extra_filter_backends = [DatetimeRangeFilterBackend]
    rbac_perms = {
        'download': ['terminal.download_sessionreplay'],
        'recalculate_command_amount': ['terminal.view_session', 'terminal.view_command', 'terminal.change_session'],
    }
    permission_classes = [RBACPermission]

    @classmethod
    def as_view(
            cls, actions: 'dict[str, str | ViewSetAction] | None' = None, **initkwargs: object,
    ) -> Callable[..., HttpResponse]:
        view = super().as_view(actions, **initkwargs)
        # Keep remote storage reads outside the request transaction.
        if actions and set(actions.values()) <= {'download', 'recalculate_command_amount'}:
            view = transaction.non_atomic_requests(view)
        return view

    def get_permissions(self):
        if self.action == 'retrieve':
            self.permission_classes = [RBACPermission | IsSessionAssignee]
        return super().get_permissions()

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        with translation.override('en'):
            create_or_update_operate_log(
                ActionChoices.view, self.model._meta.verbose_name,
                force=True, resource=instance,
            )
        return Response(serializer.data)

    @extend_schema(request=None, responses={200: serializers.SessionCommandAmountSerializer})
    @action(methods=[POST], detail=True, url_path='recalculate-command-amount')
    def recalculate_command_amount(self, request: Request, pk: str) -> Response:
        session = self.get_object()
        if not session.is_finished:
            return Response({
                'code': 'session_not_finished', 'detail': _('The session is still active.'),
            }, status=HTTP_409_CONFLICT)

        try:
            amount = count_session_commands(str(session.pk), session.org_id)
        except Exception as exc:
            logger.warning('Command count unavailable for session %s (%s)', session.pk, type(exc).__name__)
            return Response({
                'code': 'command_storage_unavailable', 'detail': _('Could not verify all command storages.'),
            }, status=HTTP_503_SERVICE_UNAVAILABLE)

        # Retention or a delayed index refresh can make a valid historical count look too large.
        if amount < session.cmd_amount:
            return Response({
                'code': 'command_amount_lower', 'detail': _('Fewer records were found. The count was kept.'),
            }, status=HTTP_409_CONFLICT)
        result = {
            'previous_command_amount': session.command_amount,
            'command_amount': amount, 'has_command': amount > 0,
        }
        # A component can still report after orphan cleanup. Check its snapshot
        # at write time without locking a session during the storage lookup.
        current = Session.objects.filter(
            pk=session.pk, org_id=session.org_id, is_finished=True, cmd_amount=session.cmd_amount,
        )
        changed = (session.cmd_amount, session.has_command) != (amount, amount > 0)
        with transaction.atomic():
            matched = current.update(cmd_amount=amount, has_command=amount > 0) if changed else current.exists()
            if not matched:
                return Response({
                    'code': 'command_amount_changed', 'detail': _('Session data changed. Refresh and try again.'),
                }, status=HTTP_409_CONFLICT)
            if changed:
                with translation.override('en'):
                    create_or_update_operate_log(
                        ActionChoices.update, self.model._meta.verbose_name, resource=session, org_id=session.org_id,
                        before={'Command amount': {'value': session.command_amount}},
                        after={'Command amount': {'value': amount}},
                    )
        return Response(result)

    @staticmethod
    def prepare_offline_file(session, local_path):
        replay_path = default_storage.path(local_path)
        dir_path = os.path.dirname(replay_path)
        replay_filename = os.path.basename(replay_path)
        meta_filename = '{}.json'.format(session.id)
        offline_filename = '{}.tar'.format(session.id)
        offline_path = os.path.join(dir_path, offline_filename)

        serializer = serializers.SessionDisplaySerializer(session)
        meta_bytes = data_to_json(serializer.data).encode('utf-8')

        # 打包大文件比较耗时, 先释放数据库连接
        close_idle_db_connections()
        temporary_fd, temporary_path = tempfile.mkstemp(
            prefix='{}.temporary-'.format(offline_filename), dir=dir_path
        )
        os.close(temporary_fd)
        try:
            with tarfile.open(temporary_path, 'w') as f:
                f.add(replay_path, arcname=replay_filename)
                meta_info = tarfile.TarInfo(name=meta_filename)
                meta_info.size = len(meta_bytes)
                meta_info.mode = 0o644
                meta_info.mtime = int(time.time())
                f.addfile(meta_info, io.BytesIO(meta_bytes))
            os.chmod(temporary_path, 0o644)
            os.replace(temporary_path, offline_path)
        finally:
            if os.path.exists(temporary_path):
                os.remove(temporary_path)
        return offline_path

    @action(methods=[GET], detail=True, renderer_classes=(PassthroughRenderer,), url_path='replay/download',
            throttle_classes=[FileTransferThrottle],
            url_name='replay-download')
    def download(self, request: Request, *args: object, **kwargs: object) -> HttpResponse | FileResponse:
        session = self.get_object()
        try:
            return self.build_replay_download_response(session, request)
        except ValueError:
            return JsonResponse({'error': gettext('Invalid replay metadata.')}, status=422)
        except OSError:
            return JsonResponse({'error': gettext('Replay files are unavailable.')}, status=503)

    @classmethod
    def build_replay_download_response(
            cls, session: Session, request: Request, before_send: Callable[[], None] | None = None,
    ) -> HttpResponse | FileResponse:
        storage = ReplayStorageHandler(session)
        local_path, url = storage.get_file_path_url()
        if local_path is None:
            # url => error message
            return Response({'error': url}, status=404)

        # 如果获取的录像文件类型是 .replay.json 则使用 part 的方式下载
        if url.endswith('.replay.json'):
            # part 的方式录像存储, 通过 part_storage 的方式下载
            part_storage = SessionPartReplayStorageHandler(session, storage.manifest_storage)
            offline_abs_path = part_storage.prepare_offline_tar_file(local_path)
        else:
            offline_abs_path = cls.prepare_offline_file(session, local_path)
        if before_send:
            before_send()
        if settings.DEBUG_DEV:
            response = FileResponse(open(offline_abs_path, 'rb'), as_attachment=True, filename=f'{session.id}.tar')
        else:
            media_root = default_storage.base_location
            relative_path = os.path.relpath(offline_abs_path, media_root)
            internal_url = os.path.join(settings.PRIVATE_STORAGE_INTERNAL_URL, relative_path)
            internal_url = escape_uri_path(internal_url)
            response = HttpResponse()
            response['X-Accel-Redirect'] = internal_url
        response['Content-Type'] = 'application/octet-stream'
        filename = escape_uri_path('{}.tar'.format(session.id))
        disposition = "attachment; filename*=UTF-8''{}".format(filename)
        response["Content-Disposition"] = disposition
        response['Cache-Control'] = 'no-store'
        detail = i18n_fmt(
            REPLAY_OP, request.user, _('Download'), str(session)
        )
        record_operate_log_and_activity_log(
            [session.asset_id], ActionChoices.download, detail, Session,
            resource=session, resource_type=_('Session replay')
        )
        return response

    @action(methods=[GET], detail=False, permission_classes=[IsAuthenticated], url_path='online-info', )
    def online_info(self, request, *args, **kwargs):
        if not settings.VIEW_ASSET_ONLINE_SESSION_INFO:
            return self.permission_denied(request, "view asset online session info disabled")
        asset = self.request.query_params.get('asset_id')
        account = self.request.query_params.get('account')
        if asset is None or account is None:
            return Response({'count': None})

        queryset = Session.objects.filter(is_finished=False) \
            .filter(asset_id=asset) \
            .filter(protocol='rdp')  # 当前只统计 rdp 协议的会话
        if '(' in account and ')' in account:
            queryset = queryset.filter(account=account)
        else:
            queryset = queryset.filter(account__endswith='({})'.format(account))
        count = queryset.count()
        return Response({'count': count})

    @action(methods=[POST], detail=True, permission_classes=[IsServiceAccount], url_path='lifecycle_log',
            url_name='lifecycle_log')
    def lifecycle_log(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data
        event = validated_data.pop('event', None)
        event_class = lifecycle_events_map.get(event, None)
        if not event_class:
            return Response({'msg': f'event_name {event} invalid'}, status=400)
        session = self.get_object()
        reason = validated_data.pop('reason', None)
        reason = reasons_map.get(reason, reason)
        event_obj = event_class(session, reason, **validated_data)
        activity_log = event_obj.create_activity_log()
        return Response({'msg': 'ok', 'id': activity_log.id})

    def get_queryset(self) -> QuerySet[Session]:
        queryset = super().get_queryset()
        if self.request.method in ('GET',):
            queryset = queryset.select_related('terminal').annotate(terminal_display=F('terminal__name'))
        elif self.request.method in ('PATCH', 'PUT'):
            # postgres reports an error for statements that use select_for_update for out join
            # so we need to use select_for_update only for have not prefetch_related and annotate
            queryset = queryset.select_for_update()
        return queryset

    def perform_create(self, serializer):
        if hasattr(self.request.user, 'terminal'):
            serializer.validated_data["terminal"] = self.request.user.terminal
        return super().perform_create(serializer)


class SessionReplayViewSet(AsyncApiMixin, viewsets.ViewSet):
    _stale_part = False
    _metadata_revision = ''
    serializer_class = serializers.ReplaySerializer
    view_replay_cache_key = "SESSION_REPLAY_VIEW_{}_{}"
    session = None
    rbac_perms = {
        'create': 'terminal.upload_sessionreplay',
        'retrieve': 'terminal.view_sessionreplay',
        'index': 'terminal.view_sessionreplay',
    }

    @classmethod
    def as_view(cls, actions=None, **initkwargs):
        view = super().as_view(actions, **initkwargs)
        # 读取录像索引可能要从外部存储拉取录像清单和索引文件, 放在请求事务 (ATOMIC_REQUESTS)
        # 里会产生长事务。只对索引路由关闭请求事务, 其他路由不受影响
        if actions and set(actions.values()) == {'index'}:
            view = transaction.non_atomic_requests(view)
        return view

    def create(self, request, *args, **kwargs):
        session_id = kwargs.get('pk')
        session = get_object_or_404(Session, id=session_id)
        serializer = self.serializer_class(data=request.data)

        serializer.is_valid(raise_exception=True)
        file = serializer.validated_data['file']
        # 兼容旧版本 API 未指定 version 为 2 的情况
        version = serializer.validated_data.get('version', 2)
        name, err = session.save_replay_to_storage_with_version(file, version)
        if not name:
            msg = "Failed save replay `{}`: {}".format(session_id, err)
            logger.error(msg)
            code = HTTP_503_SERVICE_UNAVAILABLE if isinstance(err, BlockingIOError) else HTTP_400_BAD_REQUEST
            return Response({'msg': str(err)}, status=code)
        url = default_storage.url(name)
        return Response({'url': url}, status=HTTP_201_CREATED)

    @staticmethod
    def get_replay_data(session, url):
        all_guacamole_types = (
            TerminalType.lion, TerminalType.guacamole,
            TerminalType.razor, TerminalType.xrdp
        )

        if url.endswith('.cast.gz'):
            tp = 'asciicast'
        elif url.endswith('.mp4'):
            ## .replay.mp4 .part.mp4
            tp = 'mp4'
        elif url.endswith('replay.json'):
            # 新版本将返回元数据信息
            tp = 'parts'
        elif (getattr(session.terminal, 'type', None) in all_guacamole_types) or \
                (session.protocol in ('rdp', 'vnc', 'svnc')):
            tp = 'guacamole'
        else:
            tp = 'json'

        download_url = reverse('api-terminal:session-replay-download', kwargs={'pk': session.id})
        data = {
            'type': tp, 'src': url,
            'user': session.user, 'asset': session.asset,
            'account': session.account,
            'date_start': session.date_start,
            'date_end': session.date_end,
            'download_url': download_url,
        }
        return data

    def is_need_async(self):
        if self.action != 'retrieve':
            return False
        return True

    def is_need_refresh(self) -> bool:
        return self._stale_part or super().is_need_refresh()

    def get_request_md5(self) -> str:
        key = super().get_request_md5()
        return f'{key}_{self._metadata_revision}' if self._metadata_revision else key

    def _refresh_part(self, handler: Callable[..., Response], *args: object, **kwargs: object) -> Response:
        # Let the existing async task owner download and hash the part once.
        self._stale_part = True
        try:
            return super().do_async(handler, *args, **kwargs)
        finally:
            self._stale_part = False

    def do_async(self, handler: Callable[..., Response], *args: object, **kwargs: object) -> Response:
        part_filename = self.request.query_params.get('part_filename')
        if not part_filename:
            # Bind the worker and its result to the revision at task creation.
            try:
                self._metadata_revision = Session.replay_metadata_revision(str(kwargs['pk']))
            except OSError:
                error = gettext('Replay files are unavailable.')
                return Response({'error': error}, status=HTTP_503_SERVICE_UNAVAILABLE)
        response = super().do_async(handler, *args, **kwargs)
        if not 200 <= response.status_code < 300 or not response.data.get('type'):
            return response

        session = get_object_or_404(Session, id=kwargs.get('pk'))
        self._record_replay_view(session)
        if part_filename:
            # Reuse the URL and the background digest only for the same file revision.
            storage = SessionPartReplayStorageHandler(session)
            data = dict(response.data)
            digest = data.pop('_part_digest', None)
            check_digest = self.request.query_params.get('verify_sha256') == '1'
            if check_digest:
                data['part_sha256'] = None
            try:
                path = default_storage.path(storage.get_local_part_path(part_filename))
                info = os.lstat(path)
                data['part_size'] = storage.get_part_size(
                    path, info,
                    legacy_gzip=self.request.query_params.get('size_basis') == 'uncompressed',
                )
                if check_digest and isinstance(digest, dict):
                    if digest.get('revision') != storage.part_revision(info):
                        return self._refresh_part(handler, *args, **kwargs)
                    data['part_sha256'] = digest.get('sha256')
            except FileNotFoundError:
                # Offloading a part removes the local copy but not its cached URL.
                return self._refresh_part(handler, *args, **kwargs)
            except (ValueError, OSError):
                data.setdefault('part_size', None)
            response.data = data
        return response

    def _record_replay_view(self, session):
        detail = i18n_fmt(
            REPLAY_OP, self.request.user, _('View'), str(session)
        )
        key = self.view_replay_cache_key.format(self.request.user.id, session.id)
        if cache.get(key):
            return
        record_operate_log_and_activity_log(
            [session.asset_id], ActionChoices.view, detail, Session,
            resource=session, resource_type=_('Session replay')
        )
        cache.set(key, 1, 10)

    def retrieve(self, request: Request, *args: object, **kwargs: object) -> Response:
        session_id = kwargs.get('pk')
        session = get_object_or_404(Session, id=session_id)
        part_filename = request.query_params.get('part_filename')
        if part_filename:
            storage = SessionPartReplayStorageHandler(session)
            local_path, url = storage.get_part_file_path_url(part_filename)
        else:
            storage = ReplayStorageHandler(session)
            local_path, url = storage.get_file_path_url()

        if local_path is None:
            # url => error message
            return Response({"error": url}, status=404)
        data = self.get_replay_data(session, url)
        if part_filename:
            # The first pass runs in the existing asynchronous preparation task.
            if request.query_params.get('verify_sha256') == '1':
                try:
                    path = default_storage.path(local_path)
                    data['_part_digest'] = SessionPartReplayStorageHandler.get_part_digest(path)
                except (OSError, ValueError):
                    data['_part_digest'] = None
            return Response(data)
        if data['type'] == 'parts':
            parts = SessionPartReplayStorageHandler(session, storage.manifest_storage)
            data.update(parts.get_playback_manifest(local_path))
        else:
            data['signature'] = {'status': 'unsigned'}
        return Response(data)

    def index(self, request, *args, **kwargs):
        session = get_object_or_404(Session, id=kwargs.get('pk'))
        storage = SessionPartReplayStorageHandler(session)
        try:
            content = storage.get_verified_index_bytes()
        except FileNotFoundError:
            return Response({'error': gettext('Replay index not found.')}, status=404)
        except ValueError as exc:
            logger.warning('Invalid replay index for session %s: %s', session.id, exc)
            return Response({'error': gettext('Replay index is invalid.')}, status=422)
        except OSError as exc:
            logger.warning('Could not read replay index for session %s: %s', session.id, exc)
            return Response({'error': gettext('Replay index is unavailable.')}, status=503)
        self._record_replay_view(session)
        response = HttpResponse(
            content, content_type=storage.INDEX_MEDIA_TYPE
        )
        response['Cache-Control'] = 'private, no-store'
        return response


class SessionJoinValidateAPI(views.APIView):
    """
    监控用
    """
    serializer_class = serializers.SessionJoinValidateSerializer
    rbac_perms = {
        'POST': 'terminal.validate_sessionactionperm'
    }

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(data=request.data)
        if not serializer.is_valid():
            msg = str(serializer.errors)
            return Response({'ok': False, 'msg': msg}, status=401)
        user_id = serializer.validated_data['user_id']
        session_id = serializer.validated_data['session_id']

        with tmp_to_root_org():
            session = get_object_or_none(Session, pk=session_id)
        if not session:
            msg = _('Session does not exist: {}'.format(session_id))
            return Response({'ok': False, 'msg': msg}, status=401)
        if not session.can_join:
            msg = _('Session is finished or the protocol not supported')
            return Response({'ok': False, 'msg': msg}, status=401)

        user = get_object_or_none(User, pk=user_id)
        if not user:
            msg = _('User does not exist: {}'.format(user_id))
            return Response({'ok': False, 'msg': msg}, status=401)

        with tmp_to_org(session.org):
            if is_session_approver(session_id, user_id):
                return Response({'ok': True, 'msg': ''}, status=200)

            if not user.has_perm('terminal.monitor_session'):
                msg = _('User does not have permission')
                return Response({'ok': False, 'msg': msg}, status=401)

        return Response({'ok': True, 'msg': ''}, status=200)
