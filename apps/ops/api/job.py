import json
import logging
import os
import shutil
import tempfile
import unicodedata
import uuid
from collections import Counter
from functools import partial
from typing import cast

from celery.result import AsyncResult
from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils._os import safe_join
from django.utils.translation import gettext_lazy as _
from rest_framework import mixins
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from assets.const import Protocol
from assets.models import Asset
from common.api.generic import JMSGenericViewSet
from common.const.http import POST
from common.drf.throttling import FileTransferThrottle
from common.permissions import IsValidUser
from common.utils import get_request_ip_or_data
from ops.celery import app
from ops.const import Types
from ops.filters import JobExecutionFilterSet, JobFilterSet
from ops.models import Job, JobExecution, JMSPermedInventory
from ops.models.job import check_upload_permission, match_rejected_login_asset_acl
from ops.serializers.job import (
    JobSerializer, JobExecutionSerializer, JobExecutionResultSerializer, FileSerializer, JobTaskStopSerializer,
    FileUploadCancelSerializer,
)
from ops.utils import merge_nodes_and_assets
from users.models import User

__all__ = [
    'JobViewSet', 'JobExecutionViewSet', 'JobRunVariableHelpAPIView', 'JobExecutionTaskDetail', 'UsernameHintsAPI',
    'ClassifiedHostsAPI', 'JobExecutionResultViewSet'
]

from ops.tasks import run_ops_job_execution
from ops.variables import JMS_JOB_VARIABLE_HELP
from ops.const import COMMAND_EXECUTION_DISABLED, LOGIN_ASSET_ACL_DENIED
from orgs.mixins.api import OrgBulkModelViewSet
from orgs.utils import tmp_to_org, get_current_org
from perms.const import ActionChoices
from perms.utils.asset_perm import PermAssetAccountsBatchUtil
from jumpserver.settings import get_file_md5

logger = logging.getLogger(__name__)


def set_task_to_serializer_data(serializer, task_id):
    data = getattr(serializer, "_data", {})
    data["task_id"] = task_id
    setattr(serializer, "_data", data)


class LoginAssetACLCheckMixin:

    def check_login_asset_acls(self, user, assets, account, ip):
        asset, _acl = match_rejected_login_asset_acl(user, assets, account, ip)
        if not asset:
            return
        raise PermissionDenied(LOGIN_ASSET_ACL_DENIED.format(
            asset=asset.name, address=asset.address
        ))


class JobViewSet(LoginAssetACLCheckMixin, OrgBulkModelViewSet):
    perm_model = Job
    serializer_class = JobSerializer
    filterset_class = JobFilterSet
    search_fields = ('name', 'comment')
    ordering_fields = (
        'name', 'type', 'module', 'is_periodic', 'comment',
        'date_updated', 'date_created',
    )
    model = Job
    _parameters = None

    def check_permissions(self, request):
        # job: upload_file
        if self.action in ('upload', 'cancel_upload') or request.data.get('type') == Types.upload_file:
            return super().check_permissions(request)
        # job: adhoc, playbook
        if not settings.SECURITY_COMMAND_EXECUTION:
            return self.permission_denied(request, COMMAND_EXECUTION_DISABLED)
        return super().check_permissions(request)

    def get_queryset(self):
        queryset = super().get_queryset()
        queryset = queryset \
            .filter(creator=self.request.user) \
            .exclude(type=Types.upload_file)

        # Job 列表不显示 adhoc, retrieve 要取状态
        if self.action != 'retrieve':
            return queryset.filter(instant=False)
        return queryset

    def perform_create(self, serializer):
        run_after_save = serializer.validated_data.pop('run_after_save', False)
        self._parameters = serializer.validated_data.pop('parameters', None)
        instance = serializer.save()

        if instance.instant or run_after_save:
            self.run_job(instance, serializer)

    def perform_update(self, serializer):
        run_after_save = serializer.validated_data.pop('run_after_save', False)
        self._parameters = serializer.validated_data.pop('parameters', None)
        instance = serializer.save()
        if run_after_save:
            self.run_job(instance, serializer)

    def run_job(self, job: Job, serializer: JobSerializer) -> None:
        execution = job.create_execution(creator=cast(User, self.request.user))
        remote_addr = get_request_ip_or_data(self.request)
        if self._parameters:
            execution.parameters = JobExecutionSerializer().validate_parameters(self._parameters)
        if job.type == Types.upload_file:
            execution.parameters['upload_remote_addr'] = remote_addr
        execution.save()
        assets = merge_nodes_and_assets(job.nodes.all(), list(job.assets.all()), self.request.user)
        self.check_login_asset_acls(
            self.request.user,
            assets,
            job.runas,
            remote_addr
        )

        set_task_to_serializer_data(serializer, execution.id)
        transaction.on_commit(
            lambda: run_ops_job_execution.apply_async(
                (str(execution.id),), task_id=str(execution.id)
            )
        )

    @staticmethod
    def has_invalid_filename(filename) -> bool:
        if not isinstance(filename, str):
            return True
        stripped = filename.strip()
        if not stripped or len(filename) > 128 or len(filename.encode('utf-8')) > 255:
            return True
        if stripped in {'.', '..'} or any(
            char in ('/', '\\') or ord(char) < 32 or ord(char) == 127
            for char in filename
        ):
            return True
        return False

    @staticmethod
    def get_duplicates_files(files):
        seen = set()
        duplicates = []
        for file in files:
            name = getattr(file, 'name', file)
            if isinstance(name, str) and name:
                key = unicodedata.normalize('NFC', os.path.normpath(name))
            else:
                key = name
            if key in seen:
                duplicates.append(file)
            else:
                seen.add(key)
        return duplicates

    @staticmethod
    def get_exceeds_limit_files(files):
        exceeds_limit_files = []
        for file in files:
            if file.size > settings.FILE_UPLOAD_SIZE_LIMIT_MB * 1024 * 1024:
                exceeds_limit_files.append(file)
        return exceeds_limit_files

    @action(methods=[POST], detail=False, serializer_class=FileSerializer,
            permission_classes=[IsValidUser, ],
            throttle_classes=[FileTransferThrottle],
            url_path='upload')
    @transaction.atomic
    def upload(self, request: Request, *args: object, **kwargs: object) -> Response:
        uploaded_files = request.FILES.getlist('files')
        if uploaded_files:
            invalid_files = [file for file in uploaded_files if self.has_invalid_filename(getattr(file, 'name', None))]
            if invalid_files:
                return Response({'error': _("Invalid file path")}, status=400)

        serializer = self.get_serializer(data=request.data)

        if not serializer.is_valid():
            msg = 'Upload data invalid: {}'.format(serializer.errors)
            return Response({'error': msg}, status=400)

        if not uploaded_files:
            return Response({'error': _("Invalid file path")}, status=400)

        same_files = self.get_duplicates_files(uploaded_files)
        if same_files:
            return Response({'error': _("Duplicate file exists")}, status=400)

        exceeds_limit_files = self.get_exceeds_limit_files(uploaded_files)
        if exceeds_limit_files:
            return Response(
                {'error': _("File size exceeds maximum limit. Please select a file smaller than {limit}MB").format(
                    limit=settings.FILE_UPLOAD_SIZE_LIMIT_MB)},
                status=400)

        job_id = request.data.get('job_id', '')
        # Serialize upload finalization with cancellation, including after the client disconnects.
        job = get_object_or_404(
            Job.objects.select_for_update(), pk=job_id, creator=request.user, type=Types.upload_file
        )
        job_args = json.loads(job.args)
        if job_args.get('upload_cancelled'):
            return Response({'error': _("Task canceled by user")}, status=409)
        src_path_info = []
        job_args['upload_id'] = str(uuid.uuid4())
        upload_file_dir = safe_join(settings.SHARE_DIR, 'job_upload_file', f"{job.id}_{job_args['upload_id']}")
        os.makedirs(upload_file_dir)
        try:
            for uploaded_file in uploaded_files:
                filename = uploaded_file.name
                saved_path = safe_join(upload_file_dir, f'{filename}')
                with open(saved_path, 'wb+') as destination:
                    for chunk in uploaded_file.chunks():
                        destination.write(chunk)
                src_path_info.append({'filename': filename, 'md5': get_file_md5(saved_path)})
            job_args['src_path_info'] = src_path_info
            job.args = json.dumps(job_args)
            job.save()
            self.run_job(job, serializer)
            return Response({'task_id': serializer.data.get('task_id')}, status=201)
        except Exception:
            try:
                shutil.rmtree(upload_file_dir)
            except OSError:
                logger.exception('Unable to clean upload directory %s', upload_file_dir)
            raise

    @action(methods=[POST], detail=False, serializer_class=FileUploadCancelSerializer,
            permission_classes=[IsValidUser], url_path='cancel-upload')
    @transaction.atomic
    def cancel_upload(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        job = get_object_or_404(
            Job.objects.select_for_update(), pk=serializer.validated_data['job_id'],
            creator=request.user, type=Types.upload_file,
        )
        executions = list(job.executions.all())
        if executions and all(execution.is_finished for execution in executions):
            return Response({'cancelled': False, 'task_id': str(executions[0].id)})
        job_args = json.loads(job.args)
        job_args['upload_cancelled'] = True
        job.args = json.dumps(job_args)
        job.save()
        for execution in executions:
            if execution.is_finished:
                continue
            execution.stop()
            transaction.on_commit(
                lambda task_id=str(execution.id): AsyncResult(task_id, app=app).revoke()
            )
        return Response({'cancelled': True})


class JobExecutionViewSet(LoginAssetACLCheckMixin, OrgBulkModelViewSet):
    serializer_class = JobExecutionSerializer
    schema_included_actions = ('list', 'retrieve')
    http_method_names = ('get', 'post', 'head', 'options',)
    model = JobExecution
    search_fields = ('material',)
    filterset_class = JobExecutionFilterSet
    ordering_fields = (
        'material', 'job_type', 'status', 'date_start', 'date_finished',
        'date_created',
    )

    def check_permissions(self, request):
        if not settings.SECURITY_COMMAND_EXECUTION:
            return self.permission_denied(request, COMMAND_EXECUTION_DISABLED)
        return super().check_permissions(request)

    @staticmethod
    def start_deploy(instance, serializer):
        run_ops_job_execution.apply_async((str(instance.id),), task_id=str(instance.id))

    def perform_create(self, serializer: JobExecutionSerializer) -> None:
        job = serializer.validated_data['job']
        creator = self.request.user
        assets = merge_nodes_and_assets(job.nodes.all(), list(job.assets.all()), creator)
        self.check_login_asset_acls(creator, assets, job.runas, get_request_ip_or_data(self.request))
        instance = serializer.save(
            job_version=job.version, material=job.material, job_type=Types[job.type].value,
            creator=creator, creator_display=str(creator),
        )

        set_task_to_serializer_data(serializer, instance.id)
        transaction.on_commit(
            lambda: run_ops_job_execution.apply_async((str(instance.id),), task_id=str(instance.id))
        )

    def get_queryset(self):
        queryset = super().get_queryset()
        if getattr(self, 'swagger_fake_view', False):
            return queryset.none()
        queryset = queryset.filter(creator=self.request.user)
        return queryset

    @action(methods=[POST], detail=False, serializer_class=JobTaskStopSerializer, permission_classes=[IsValidUser, ],
            url_path='stop')
    def stop(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response({'error': serializer.errors}, status=400)
        task_id = serializer.validated_data['task_id']
        try:
            user = cast(User, request.user)
            if user.has_perm("audits.view_joblog"):
                instance = get_object_or_404(JobExecution, task_id=task_id)
            else:
                instance = get_object_or_404(JobExecution, task_id=task_id, creator=user)
        except Http404:
            return Response(
                {'error': _("The task is being created and cannot be interrupted. Please try again later.")},
                status=400
            )
        try:
            inspect = app.control.inspect()
            workers = {name for name in (inspect.registered() or {}) if name.startswith('ansible')}
            active = (inspect.active() or {}) if workers else {}
            # A worker can join between the two snapshots. Check all active replies.
            running = any(task['id'] == task_id for tasks in active.values() for task in tasks)
            if workers and workers.issubset(active) and not running:
                AsyncResult(task_id, app=app).revoke(terminate=True)
                instance.set_error('Job stop by "revoke task {}"'.format(task_id))
                return Response({'task_id': task_id}, status=200)
        except Exception as e:
            instance.set_error(str(e))
            return Response({'error': f'Error while stopping the task {task_id}: {e}'}, status=400)

        instance.stop()
        return Response({'task_id': task_id}, status=200)


class JobExecutionTaskDetail(APIView):
    rbac_perms = {
        'GET': ['ops.view_jobexecution'],
    }

    def get(self, request, **kwargs):
        org = get_current_org()
        task_id = str(kwargs.get('task_id'))

        with tmp_to_org(org):
            execution = get_object_or_404(JobExecution, pk=task_id, creator=request.user)

        return Response(data={
            'status': {
                'value': execution.status,
                'label': execution.get_status_display()
            },
            'is_finished': execution.is_finished,
            'is_success': execution.is_success,
            'time_cost': execution.time_cost,
            'job_id': execution.job.id,
            'summary': execution.summary
        })


class JobExecutionResultViewSet(mixins.RetrieveModelMixin, JMSGenericViewSet):
    serializer_class = JobExecutionResultSerializer
    perm_model = JobExecution
    http_method_names = ['get', 'head', 'options']
    rbac_perms = {'retrieve': 'ops.view_jobexecution'}

    def get_object(self):
        with tmp_to_org(get_current_org()):
            execution = get_object_or_404(
                JobExecution, pk=str(self.kwargs['task_id']), creator=self.request.user
            )
        self.check_object_permissions(self.request, execution)
        return execution


class JobRunVariableHelpAPIView(APIView):
    permission_classes = [IsValidUser]

    def get(self, request, **kwargs):
        return Response(data=JMS_JOB_VARIABLE_HELP)


class UsernameHintsAPI(APIView):
    permission_classes = [IsValidUser]

    upload_protocols = {Protocol.ssh, Protocol.sftp, Protocol.winrm}

    @staticmethod
    def get_permed_account_usernames(
        user, assets, action_required, protocols_required=None, query=None,
    ):
        return PermAssetAccountsBatchUtil(user).get_permitted_account_usernames(
            assets,
            action_required,
            protocols_required=protocols_required,
            query=query,
        )

    def post(self, request, **kwargs):
        if settings.SAFE_MODE:
            return Response(data=[])
        node_ids = request.data.get('nodes', [])
        asset_ids = request.data.get('assets', [])
        query = request.data.get('query', None)

        assets = list(Asset.objects.filter(id__in=asset_ids).all())

        assets = merge_nodes_and_assets(node_ids, assets, request.user)
        is_upload = request.data.get('action') == 'upload'
        action_required = (
            ActionChoices.upload.value
            if is_upload else ActionChoices.connect.value
        )
        protocols_required = self.upload_protocols if is_upload else None
        usernames = self.get_permed_account_usernames(
            request.user,
            assets,
            action_required,
            protocols_required=protocols_required,
            query=query,
        )

        counts = Counter(usernames)
        top_accounts = [
            {'username': username, 'total': total}
            for username, total in sorted(
                counts.items(),
                key=lambda item: (item[1], item[0]),
                reverse=True,
            )[:10]
        ]
        return Response(data=top_accounts)


class ClassifiedHostsAPI(APIView):
    permission_classes = [IsValidUser]

    def post(self, request, **kwargs):
        asset_ids = request.data.get('assets', [])
        node_ids = request.data.get('nodes', [])
        runas_policy = request.data.get('runas_policy', 'privileged_first')
        account_prefer = request.data.get('runas', 'root,Administrator')
        module = request.data.get('module', 'shell')
        job_type = request.data.get('type')
        assets = list(Asset.objects.filter(id__in=asset_ids).all())
        with tempfile.TemporaryDirectory() as tmp_dir:
            inventory = JMSPermedInventory(
                assets=assets,
                nodes=node_ids,
                module=module,
                account_policy=runas_policy,
                account_prefer=account_prefer,
                user=self.request.user,
                host_callback=(
                    partial(check_upload_permission, user=self.request.user)
                    if job_type == Types.upload_file else None
                )
            )
            classified_hosts = inventory.get_classified_hosts(tmp_dir)

        return Response(data=classified_hosts)
