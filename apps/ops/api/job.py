import json
import logging
import os
import shutil
import tempfile
import unicodedata
import uuid
from collections import Counter
from functools import partial
from typing import Any, cast
from zoneinfo import ZoneInfo

from celery.result import AsyncResult
from django.conf import settings
from django.db import transaction
from django.db.models import Case, Count, Exists, OuterRef, Q, QuerySet, Subquery, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils._os import safe_join
from django.utils.translation import gettext, gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import mixins, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer
from rest_framework.views import APIView

from assets.const import Protocol
from assets.models import Asset, Node
from common.api.generic import JMSGenericViewSet
from common.const.http import POST
from common.drf.throttling import FileTransferThrottle
from common.permissions import IsValidUser
from common.utils import get_request_ip_or_data
from ops.celery import app
from ops.const import JobRetryScope, JobRunAs, JobStatus, Types
from ops.filters import JobExecutionFilterSet, JobExecutionHostFilterSet, JobTemplateFilterSet
from ops.job_hooks import JobEvent, dispatch_job_event
from ops.job_presence import JobEditPresenceResultSerializer, JobEditPresenceSerializer, update_edit_presence
from ops.models import JobTemplate, JobExecution, JobExecutionHost, JMSPermedInventory
from ops.models.job import check_upload_permission, match_rejected_login_asset_acl
from ops.serializers.revision import JobHistorySerializer
from ops.serializers.job import (
    JobTemplateSerializer, JobExecutionSerializer, JobExecutionResultSerializer, FileSerializer, JobTaskStopSerializer,
    FileUploadCancelSerializer, JobExecutionHostSerializer, JobExecutionHostDetailSerializer,
    ExecutionQueueSerializer, RunPreviewSerializer,
    JobExecutionRetrySerializer, JobSchedulePreviewSerializer, JobSchedulePreviewResultSerializer,
    JobPublishSerializer, JobRevertDraftSerializer, JobScheduleActionSerializer, JobDraftConflict,
)
from ops.parameters import SECRET_MASK, ParameterError, prefixed, resolve_run_parameters
from ops.run_options import merge_run_options
from ops.api.revision import RevisionViewSetMixin, revision_rbac_perms
from ops.api.inventory import PREVIEW_PARAMETERS, preview_in_request_workspace
from ops.serializers.inventory import QuickAccountMatchSerializer, QuickTargetSerializer, TemplateTargetPreviewSerializer
from ops.targets import (
    TargetError, TargetPlan, match_account_order, quick_account_options,
    preview_targets as preview_target_hosts,
)
from ops.workspace_feature import check_quick_run_perm
from ops.run_preview import build_run_preview, check_run_preview, has_new_targets
from ops.revisions import has_unpublished_changes, job_edit_hash, pin_schedule_code, revisions_of
from ops.job_schedule import schedule_hash
from ops.revisions import UnavailableRevision, publish, resolve_run_revisions, revision_job, run_parameter_definitions
from ops.utils import merge_nodes_and_assets
from ops.workspace_inventory import WorkspaceInventory, check_workspace_upload_protocols, expand_job_targets
from ops.workspace_scope import (
    WorkspaceResourcePermission, can_stop_execution, can_view_execution, execution_scope_q, joined_scope_q, workspace_scope_q,
)
from rbac.permissions import RBACPermission
from workspaces.asset_pool import get_workspace_account_usernames
from workspaces.const import WorkspaceAction, WorkspaceAssetAction
from workspaces.utils import check_workspace_perm, get_request_team_workspace, get_request_workspace
from users.models import User

__all__ = [
    'JobTemplateViewSet', 'JobExecutionViewSet', 'JobRunVariableHelpAPIView', 'JobExecutionTaskDetail', 'UsernameHintsAPI',
    'QuickAccountsAPI', 'QuickTargetsAPI', 'ClassifiedHostsAPI', 'JobExecutionResultViewSet', 'JobExecutionHostViewSet',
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


def enqueue_execution(execution: JobExecution) -> None:
    # Only after request validation and authorization, including save-and-run.
    dispatch_job_event(execution, JobEvent.accepted)
    transaction.on_commit(
        lambda: run_ops_job_execution.apply_async((str(execution.id),), task_id=str(execution.id))
    )


def sync_preview_project(job: JobTemplate, revisions: dict, view: JobTemplate, user: User) -> JobTemplate:
    project = view.project
    if not (project and project.is_git and project.sync_before_run and not view.project_revision):
        return view
    from ops.git_sync import GitError, sync_project
    try:
        synced = sync_project(project, user, wait=False)
    except GitError as exc:
        raise ValidationError({'detail': str(exc)}) from exc
    revisions['project_revision'] = synced.revision
    return revision_job(job, revisions)


def set_task_to_serializer_data(serializer, task_id):
    data = getattr(serializer, "_data", {})
    data["task_id"] = task_id
    setattr(serializer, "_data", data)


class LoginAssetACLCheckMixin:

    def check_login_asset_acls(self, user: User, assets: list, account: str, ip: str,
                               accounts: dict | None = None) -> None:
        asset, _acl = match_rejected_login_asset_acl(user, assets, account, ip, accounts=accounts)
        if not asset:
            return
        raise PermissionDenied(LOGIN_ASSET_ACL_DENIED.format(
            asset=asset.name, address=asset.address
        ))

    @staticmethod
    def check_draft_run_perms(user: User, job: JobTemplate) -> None:
        team = job.team_workspace
        if team is not None:
            check_workspace_perm(team, user, WorkspaceAction.edit)
        elif job.creator_id != user.id:
            raise PermissionDenied(_('Only editors of the job may run its draft'))

    def check_job_run_perms(self, user: User, job: JobTemplate, ip: str) -> None:
        workspace = job.team_workspace
        if workspace:
            # The asset pool authorizes team workspace jobs: members with the run
            # role may run them, and user-matched login ACLs do not apply.
            check_workspace_perm(workspace, user, WorkspaceAction.run)
            return
        try:
            plan = job.get_target_plan()
            assets = plan.assets
        except ValidationError:
            return  # The run fails on the same error when it builds the inventory.
        self.check_login_asset_acls(user, assets, job.runas, ip, plan.accounts)


@extend_schema_view(
    publish=extend_schema(request=JobPublishSerializer),
    revert_draft=extend_schema(request=JobRevertDraftSerializer),
)
class JobTemplateViewSet(RevisionViewSetMixin, LoginAssetACLCheckMixin, OrgBulkModelViewSet):
    perm_model = JobTemplate
    draft_actions = ('update', 'partial_update', 'publish', 'revert_draft')
    rbac_perms = {
        **revision_rbac_perms('jobtemplate'), 'favorite': 'ops.view_jobtemplate',
        'edit_presence': 'ops.change_jobtemplate',
        'pause_schedule': 'ops.change_jobtemplate', 'resume_schedule': 'ops.change_jobtemplate',
        'preview_schedule': 'ops.view_jobtemplate', 'preview_run': 'ops.add_jobexecution',
        'preview_targets': 'ops.view_jobtemplate', 'preview_saved_targets': 'ops.view_jobtemplate',
    }
    workspace_actions = {
        **RevisionViewSetMixin.workspace_actions, 'favorite': WorkspaceAction.view, 'preview_run': WorkspaceAction.run,
        'edit_presence': WorkspaceAction.edit,
    }
    permission_classes = (RBACPermission, WorkspaceResourcePermission)
    serializer_class = JobTemplateSerializer
    filterset_class = JobTemplateFilterSet
    search_fields = ('name', 'comment')
    ordering_fields = (
        'name', 'type', 'module', 'is_periodic', 'comment',
        'date_updated', 'date_created',
    )
    model = JobTemplate
    allow_legacy_quick_parameters = False
    _parameters = None

    def allow_bulk_destroy(self, qs, filtered):
        # Bulk destroy skips object permissions; team workspace jobs need the edit role.
        for obj in filtered:
            self.check_object_permissions(self.request, obj)
        return super().allow_bulk_destroy(qs, filtered)

    def check_permissions(self, request):
        # job: upload_file
        if self.action in ('upload', 'cancel_upload') or request.data.get('type') == Types.upload_file:
            return super().check_permissions(request)
        # job: adhoc, playbook
        if not settings.SECURITY_COMMAND_EXECUTION:
            return self.permission_denied(request, COMMAND_EXECUTION_DISABLED)
        return super().check_permissions(request)

    def get_queryset(self) -> QuerySet[JobTemplate]:
        queryset = super().get_queryset()
        if getattr(self, 'swagger_fake_view', False):
            return queryset.none()
        user = cast(User, self.request.user)
        params = self.request.query_params
        if self.action == 'list' and params.get('workspace_scope') == 'joined':
            scope = joined_scope_q(user)
        else:
            scope = workspace_scope_q(get_request_workspace(self.request), user)
        queryset = queryset.filter(scope).exclude(type=Types.upload_file)
        if self.action != 'edit_presence':
            queryset = queryset.prefetch_related('variable_set_links__variable_set', 'credential_links__credential')
        if self.action == 'retrieve':
            queryset = queryset.prefetch_related('variable', 'assets', 'nodes')
        if self.action == 'retrieve' or self.action in self.draft_actions:
            # ATOMIC_REQUESTS keeps the detail and its hash in sync, and the check and write atomic.
            queryset = queryset.select_for_update()
        if self.action != 'retrieve':
            queryset = queryset.filter(instant=False)
        if self.action == 'list':
            queryset = queryset.select_related('latest_revision', 'script', 'project', 'inventory')
            favorites = JobTemplate.objects.filter(pk=OuterRef('pk'), favorited_by=user)
            queryset = queryset.annotate(is_favorite=Exists(favorites))
            if params.get('favorites') == '1':
                queryset = queryset.filter(is_favorite=True)
            latest = JobExecution.objects.filter(job_template_id=OuterRef('pk')).order_by('-date_created', '-pk')
            if params.get('recent') == '1':
                latest = latest.filter(creator=user)
                queryset = queryset.annotate(
                    last_used=Subquery(latest.values('date_created')[:1]),
                ).filter(last_used__isnull=False)
                self.ordering = ('-last_used', 'pk')
            latest = latest.annotate(phase=Case(
                When(status=JobStatus.running, date_start__isnull=True, then=Value('queued')),
                When(status=JobStatus.failed, summary__cancelled=True, then=Value('cancelled')),
                When(Q(status=JobStatus.success, summary__excludes__isnull=False) & ~Q(summary__excludes={}),
                     then=Value('partial')),
                default='status',
            ))
            # Normal runs usually omit the check key. A missing JSON key does not match check=False.
            normal = latest.filter(Q(run_options__check__isnull=True) | Q(run_options__check=False))
            check = latest.filter(run_options__check=True)
            queryset = queryset.annotate(
                last_status=Subquery(latest.values('phase')[:1]),
                last_normal_status=Subquery(normal.values('phase')[:1]),
                last_check_status=Subquery(check.values('phase')[:1]),
            )
        return queryset

    def get_object(self) -> JobTemplate:
        job = super().get_object()
        # Existing API clients can still make unconditional writes by omitting edit_hash.
        if self.action in self.draft_actions and 'edit_hash' in self.request.data:
            if self.request.data['edit_hash'] != job_edit_hash(job):
                raise JobDraftConflict()
        return job

    def paginate_queryset(self, queryset: Any) -> list | None:
        if self.action == 'list':
            # Reloading the page by IDs loses the per-user favorite, last use and execution status.
            queryset.custom = True
        return super().paginate_queryset(queryset)

    @extend_schema(responses=JobHistorySerializer(many=True))
    @action(methods=['get'], detail=True, url_path='revisions')
    def revisions(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Saved job settings, newest first. Include the previous page boundary for comparison."""
        records = revisions_of(self.get_object()).select_related('creator').order_by('-version')
        page = self.paginate_queryset(records)
        rows = list(records) if page is None else page
        previous = {row.version: row.content for row in rows}
        if rows and rows[-1].version > 1:
            version = rows[-1].version - 1
            previous[version] = records.filter(version=version).values_list('content', flat=True).first()
        data = JobHistorySerializer(rows, many=True, context={'previous': previous}).data
        return self.get_paginated_response(data) if page is not None else Response(data)

    @extend_schema(request=JobEditPresenceSerializer, responses={200: JobEditPresenceResultSerializer})
    @action(methods=[POST], detail=True, url_path='edit-presence')
    def edit_presence(self, request: Request, pk: str | None = None) -> Response:
        """Refresh or leave this editing session and list editors in other tabs."""
        job = self.get_object()
        self.check_revisioned(job)
        serializer = JobEditPresenceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        editors = update_edit_presence(job, cast(User, request.user), **serializer.validated_data)
        return Response({'editors': editors})

    @action(methods=[POST], detail=True)
    def favorite(self, request: Request, pk: str | None = None) -> Response:
        """Change only the caller's preference, even for read-only team members."""
        job = cast(JobTemplate, self.get_object())
        value = request.data.get('favorite')
        if not isinstance(value, bool):
            raise ValidationError({'favorite': _('Must be a valid boolean.')})
        user = cast(User, request.user)
        if value:
            job.favorited_by.add(user)
        else:
            job.favorited_by.remove(user)
        return Response({'is_favorite': value})

    def perform_create(self, serializer: JobTemplateSerializer) -> None:
        run_after_save = serializer.validated_data.pop('run_after_save', False)
        self._parameters = serializer.validated_data.pop('parameters', None)
        instance = serializer.save()
        if instance.is_revisioned:
            # Save a complete execution snapshot once all nested inputs have been written.
            publish(instance, cast(User, self.request.user), gettext('Initial revision'))

        if instance.instant or run_after_save:
            self.run_job(instance, serializer)

    @transaction.atomic
    def perform_update(self, serializer: JobTemplateSerializer) -> None:
        run_after_save = serializer.validated_data.pop('run_after_save', False)
        self._parameters = serializer.validated_data.pop('parameters', None)
        instance = serializer.save()
        if run_after_save:
            self.run_job(instance, serializer)

    def run_job(self, job: JobTemplate, serializer: BaseSerializer) -> None:
        revisions = resolve_run_revisions(job)
        execution = job.create_execution(creator=cast(User, self.request.user), revisions=revisions)
        remote_addr = get_request_ip_or_data(self.request)
        if job.type != Types.upload_file:
            # Same checks as runs started from the execution API, with the defaults.
            try:
                parameters, secrets = resolve_run_parameters(
                    run_parameter_definitions(job, revisions), self._parameters or {},
                    extra_allowed=not job.is_quick_command or self.allow_legacy_quick_parameters,
                )
            except ParameterError as e:
                raise ValidationError({'parameters': e.args[0]})
            execution.parameters = parameters
            execution.secret_parameters = secrets or None
        elif self._parameters:
            execution.parameters = JobExecutionSerializer().validate_parameters(self._parameters)
        if job.type == Types.upload_file:
            execution.parameters['upload_remote_addr'] = remote_addr
        execution.save()
        self.check_job_run_perms(cast(User, self.request.user), revision_job(job, revisions), remote_addr)

        set_task_to_serializer_data(serializer, execution.id)
        enqueue_execution(execution)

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
            JobTemplate.objects.select_for_update(), pk=job_id, creator=request.user, type=Types.upload_file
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
            JobTemplate.objects.select_for_update(), pk=serializer.validated_data['job_id'],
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

    @extend_schema(request=JobSchedulePreviewSerializer, responses=JobSchedulePreviewResultSerializer)
    @action(methods=[POST], detail=False, url_path='preview-schedule')
    def preview_schedule(self, request: Request) -> Response:
        """Use the saved Cron timezone, or the request timezone for a new plan."""
        check_workspace_perm(get_request_workspace(request), cast(User, request.user), WorkspaceAction.edit)
        serializer = JobSchedulePreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        now = timezone.localtime()
        after = now
        zone = timezone.get_current_timezone_name()
        if data.get('job'):
            job = get_object_or_404(self.get_queryset(), pk=data['job'])
            self.check_object_permissions(request, job)
            if data.get('crontab') and job.schedule_timezone:
                zone = job.schedule_timezone
            # Beat keeps its cursor when an active interval is saved without changing it.
            if job.is_periodic and not job.crontab and job.interval == data.get('interval'):
                task = job.schedule
                if task and task.enabled and task.last_run_at:
                    after = task.last_run_at
        preview = JobTemplate(is_periodic=True, crontab=data.get('crontab', ''), interval=data.get('interval'))
        if preview.crontab:
            after = now.astimezone(ZoneInfo(zone))
        try:
            due = preview.get_next_run_time(after=after)
        except (ValueError, RuntimeError, OverflowError) as exc:
            raise ValidationError({'crontab': _('* Please enter a valid crontab expression')}) from exc
        if due is None:
            raise ValidationError(_('Require interval or crontab setting'))
        return Response({'next_run': max(due, now).isoformat(), 'timezone': zone})

    def get_schedule_job(self, request: Request) -> JobTemplate:
        job = JobTemplate.objects.select_for_update().get(pk=self.get_object().pk)
        serializer = JobScheduleActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        expected = serializer.validated_data.get('schedule_hash')
        if expected is not None and expected != schedule_hash(job):
            raise JobDraftConflict({'code': 'schedule_conflict'})
        return job

    @extend_schema(request=JobScheduleActionSerializer, responses={204: None})
    @action(methods=[POST], detail=True, url_path='pause-schedule')
    @transaction.atomic
    def pause_schedule(self, request: Request, **kwargs: Any) -> Response:
        job = self.get_schedule_job(request)
        if job.is_periodic:
            job.is_periodic = False
            job.schedule_paused_reason = gettext('Paused by {user}').format(user=request.user)[:512]
            job.save(update_fields=['is_periodic', 'schedule_paused_reason'])
        return Response(status=204)

    @extend_schema(request=JobScheduleActionSerializer, responses={204: None})
    @action(methods=[POST], detail=True, url_path='resume-schedule')
    @transaction.atomic
    def resume_schedule(self, request: Request, **kwargs: Any) -> Response:
        from ops.job_schedule import validate_schedule

        job = self.get_schedule_job(request)
        if not job.schedule_paused_reason or job.is_periodic:
            return Response(status=204)
        if not job.owner_id and job.run_as == JobRunAs.owner:
            raise ValidationError({'owner': _('The job has no owner')})
        pin_schedule_code(job, cast(User, request.user))
        validate_schedule(job)
        serializer = JobSchedulePreviewSerializer(data={'crontab': job.crontab or '', 'interval': job.interval})
        serializer.is_valid(raise_exception=True)
        job.is_periodic = True
        job.schedule_paused_reason = ''
        job.save(update_fields=['is_periodic', 'schedule_paused_reason'])
        return Response(status=204)

    @extend_schema(request=RunPreviewSerializer, responses=OpenApiTypes.OBJECT)
    @action(methods=[POST], detail=True, url_path='preview-run')
    def preview_run(self, request: Request, **kwargs: Any) -> Response:
        job = cast(JobTemplate, self.get_object())
        user = cast(User, request.user)
        serializer = RunPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if data['draft']:
            self.check_draft_run_perms(user, job)
        revisions = resolve_run_revisions(job, draft=data['draft'], version=data.get('revision'))
        view = sync_preview_project(job, revisions, revision_job(job, revisions), user)
        options = merge_run_options(view.run_options, data.get('run_options'), view.type)
        preview = build_run_preview(view, revisions, options, user)
        preview['changed'] = has_unpublished_changes(job)
        return preview_response(preview, job, revisions)

    @extend_schema(request=TemplateTargetPreviewSerializer, responses=OpenApiTypes.OBJECT)
    @action(methods=[POST], detail=False, url_path='preview-targets')
    def preview_targets(self, request, *args, **kwargs):
        """Preview unsaved targets (editors, while editing): inline targets, or an
        inventory of the workspace at a revision (`draft`, `latest` or a number)."""
        serializer = TemplateTargetPreviewSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return Response(preview_in_request_workspace(request, serializer.definition(), data))

    @extend_schema(parameters=PREVIEW_PARAMETERS, responses=OpenApiTypes.OBJECT)
    @action(methods=['get'], detail=True, url_path='preview-targets')
    def preview_saved_targets(self, request: Request, *args: object, **kwargs: object) -> Response:
        """The hosts a run of this template would target, by group, and the excluded ones
        with the reason. `revision`: `draft` (the default), `latest` or a version number."""
        job = cast(JobTemplate, self.get_object())
        version = request.query_params.get('revision') or 'draft'
        revisions = {} if version == 'draft' else resolve_run_revisions(job, version=version)
        run_job = revision_job(job, revisions)
        try:
            definition = run_job.get_target_definition()
        except TargetError as e:
            raise ValidationError(e.detail)
        return Response(preview_target_hosts(
            definition, workspace=job.team_workspace, user=job.creator or cast(User, request.user),
            account_policy=run_job.runas_policy, account_prefer=run_job.runas, module=run_job.execution_module,
            account_mode=run_job.account_mode, account_overrides=run_job.account_overrides,
            target_group=run_job.target_group,
        ))


def preview_response(preview: dict, job: JobTemplate, revisions: dict, base: dict | None = None) -> Response:
    # Build the form from the exact revisions under review, including historical retries.
    from common.drf.metadata import SimpleMetadataWithFilters
    from ops.serializers.variable import VariableFormDataSerializer

    preview.pop('confirmed_targets')
    for host in preview['hosts']:
        host.pop('account_id', None)
    try:
        form = VariableFormDataSerializer()
        form.set_variables(run_parameter_definitions(job, revisions))
    except ParameterError as exc:
        raise ValidationError({'detail': str(exc)}) from exc
    for field in form.parameter_definitions:
        key = prefixed(field['var_name'])
        if base and key in base and not field['write_only'] and base[key] != SECRET_MASK:
            field['default'] = base[key]
            form.fields[field['var_name']].default = base[key]
    preview['parameters'] = form.parameter_definitions
    preview['fields'] = SimpleMetadataWithFilters().get_serializer_info(form)
    return Response(preview)


class JobExecutionViewSet(LoginAssetACLCheckMixin, OrgBulkModelViewSet):
    serializer_class = JobExecutionSerializer
    schema_included_actions = ('list', 'retrieve')
    http_method_names = ('get', 'post', 'head', 'options',)
    model = JobExecution
    rbac_perms = {
        'retry': 'ops.add_jobexecution', 'preview_retry': 'ops.add_jobexecution', 'queue': 'ops.view_jobexecution',
    }
    search_fields = ('material', 'job_template__name')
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
        job = serializer.validated_data['job_template']
        creator = cast(User, self.request.user)
        run_job = getattr(serializer, 'run_job', None) or job
        self.check_job_run_perms(creator, run_job, get_request_ip_or_data(self.request))
        instance = serializer.save(
            job_version=job.version, material=run_job.material, job_type=Types[run_job.type].value,
            creator=creator, creator_display=str(creator),
        )

        set_task_to_serializer_data(serializer, instance.id)
        enqueue_execution(instance)

    def get_queryset(self) -> QuerySet[JobExecution]:
        queryset = super().get_queryset()
        if getattr(self, 'swagger_fake_view', False):
            return queryset.none()
        queryset = queryset.defer('confirmed_targets')
        user = cast(User, self.request.user)
        if self.action in ('list', 'queue') and self.request.query_params.get('workspace_scope') == 'joined':
            return queryset.filter(joined_scope_q(user))
        return queryset.filter(execution_scope_q(get_request_workspace(self.request), user))

    @extend_schema(responses=ExecutionQueueSerializer)
    @action(methods=['get'], detail=False)
    def queue(self, request: Request) -> Response:
        active = self.get_queryset().filter(status=JobStatus.running)
        counts = active.aggregate(
            queued=Count('pk', filter=Q(date_start__isnull=True)),
            running=Count('pk', filter=Q(date_start__isnull=False)),
        )
        # Avoid reading command bodies, results, or encrypted parameters on each poll.
        rows = active.select_related('job_template').only(
            'task_id', 'workspace_id', 'creator_id', 'status', 'date_created', 'date_start',
            'date_finished', 'job_template__name',
        )
        groups = {}
        for phase, order in [('queued', 'date_created'), ('running', 'date_start')]:
            items = rows.filter(date_start__isnull=phase == 'queued').order_by(order, 'pk')[:3]
            groups[phase] = {
                'count': counts[phase],
                'items': items if counts[phase] else [],
            }
        return Response(ExecutionQueueSerializer(groups, context=self.get_serializer_context()).data)

    @extend_schema(responses=OpenApiTypes.OBJECT)
    @action(methods=[POST], detail=True, serializer_class=JobExecutionRetrySerializer, url_path='preview-retry')
    def preview_retry(self, request: Request, **kwargs: Any) -> Response:
        return self._retry(request, preview_only=True)

    @action(methods=[POST], detail=True, serializer_class=JobExecutionRetrySerializer, url_path='retry')
    def retry(self, request: Request, *args: object, **kwargs: object) -> Response:
        """Reuse the original run or start from the latest published job defaults."""
        return self._retry(request, preview_only=False)

    def _retry(self, request: Request, *, preview_only: bool) -> Response:
        source = cast(JobExecution, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        scope = serializer.validated_data['scope']
        use_latest = serializer.validated_data['revision'] == 'latest'
        job = source.job_template
        if job is None:
            return Response({'error': _('The job of this execution no longer exists')}, status=400)
        if job.type not in (Types.adhoc, Types.playbook):
            return Response({'error': _('Only command and playbook executions can be retried')}, status=400)
        creator = cast(User, request.user)
        if job.team_workspace is None and job.creator_id != creator.id:
            raise PermissionDenied(_("You do not have permission for the current job."))

        # Secrets given at run time are not kept: they come from the job's defaults or
        # from this request.
        if use_latest:
            revisions = resolve_run_revisions(job)
        else:
            if source.is_draft_run:
                self.check_draft_run_perms(creator, job)
            revisions = {k: v for k, v in source.revisions.items() if v}
            if not source.template_revision_id and not source.draft_snapshot and (
                source.is_draft_run or (source.job_version and source.job_version != job.version)
            ):
                raise UnavailableRevision()
        run_job = revision_job(job, revisions)
        self.check_job_run_perms(creator, run_job, get_request_ip_or_data(request))
        expected = serializer.validated_data.get('preview_hash')
        if use_latest and (preview_only or expected is None):
            # Retries never sync in the worker. Keep an already reviewed commit unchanged.
            run_job = sync_preview_project(job, revisions, run_job, creator)
        defaults = run_job.run_options if use_latest else source.run_options
        base = None if use_latest else source.parameters
        run_options = merge_run_options(defaults, serializer.validated_data.get('run_options'), run_job.type)
        run_job.run_target_group(run_options)
        retry_targets = None if use_latest else source.retry_targets
        if scope == JobRetryScope.failed:
            retry_targets = source.failed_targets()
            if not retry_targets:
                return Response({'error': _('No host failed in this execution')}, status=400)
        confirmed = None
        if preview_only or expected is not None:
            preview = build_run_preview(run_job, revisions, run_options, creator, retry_targets)
            if preview_only:
                preview['expanded_targets'] = has_new_targets(source, preview['confirmed_targets'])
                return preview_response(preview, job, revisions, base)
            if expected is not None:
                confirmed = check_run_preview(preview, expected)
        try:
            parameters, secrets = resolve_run_parameters(
                run_parameter_definitions(job, revisions), serializer.validated_data.get('parameters'),
                base=base,
                secrets=serializer.validated_data.get('secrets') or {}, extra_allowed=False,
            )
        except ParameterError as e:
            return Response({'error': _('Check the parameters of the job'), 'parameters': e.args[0]}, status=400)
        # Saved jobs retain historical inputs. Quick commands may contain stale values from another script.
        if not job.is_quick_command and not use_latest:
            for key, value in (source.parameters or {}).items():
                if value != SECRET_MASK:
                    parameters.setdefault(key, value)
        execution = JobExecution.objects.create(
            job_template=job, job_version=job.version if use_latest or source.template_revision_id else source.job_version,
            material=run_job.material, job_type=Types[run_job.type].value,
            parameters=parameters, secret_parameters=secrets or None,
            run_options=run_options, **revisions,
            creator=creator, creator_display=str(creator), retry_of=source, retry_scope=scope,
            org_id=job.org_id, retry_targets=retry_targets, confirmed_targets=confirmed,
        )
        enqueue_execution(execution)
        data = JobExecutionSerializer(execution, context=self.get_serializer_context()).data
        data['task_id'] = str(execution.id)
        return Response(data, status=201)

    @action(methods=[POST], detail=False, serializer_class=JobTaskStopSerializer, permission_classes=[IsValidUser, ],
            url_path='stop')
    @transaction.atomic
    def stop(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response({'error': serializer.errors}, status=400)
        task_id = str(serializer.validated_data['task_id'])
        instance = JobExecution.objects.select_for_update().filter(task_id=task_id).first()
        if instance is None or not can_stop_execution(instance, cast(User, request.user)):
            return Response(
                {'error': _("The task is being created and cannot be interrupted. Please try again later.")},
                status=400
            )
        if not instance.is_finished:
            if serializer.validated_data['queued_only'] and instance.date_start:
                return Response({'error': _('The task has already started.')}, status=409)
            instance.stop()
            if not instance.date_start:
                # Best effort only. The database claim also rejects queued deliveries.
                transaction.on_commit(lambda: AsyncResult(task_id, app=app).revoke(), robust=True)
        return Response({'task_id': task_id}, status=200)


def get_visible_execution(user: User, execution_id: str) -> JobExecution:
    execution = get_object_or_404(JobExecution, pk=execution_id)
    if not can_view_execution(execution, user):
        raise Http404
    return execution


class JobExecutionTaskDetail(APIView):
    rbac_perms = {
        'GET': ['ops.view_jobexecution'],
    }

    def get(self, request: Request, **kwargs: str) -> Response:
        org = get_current_org()
        task_id = str(kwargs.get('task_id'))

        with tmp_to_org(org):
            execution = get_visible_execution(cast(User, request.user), task_id)

        return Response(data={
            'status': {
                'value': execution.status,
                'label': execution.get_status_display()
            },
            'is_finished': execution.is_finished,
            'is_success': execution.is_success,
            'time_cost': execution.time_cost,
            'job_id': execution.job_template_id,
            'summary': execution.summary
        })


class JobExecutionHostViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, JMSGenericViewSet):
    """Per-host results of the executions the user may see (`?execution=` to pick one)."""
    serializer_class = JobExecutionHostSerializer
    filterset_class = JobExecutionHostFilterSet
    search_fields = ('host', 'address')
    http_method_names = ['get', 'head', 'options']
    rbac_perms = {
        'list': 'ops.view_jobexecution',
        'retrieve': 'ops.view_jobexecution',
    }

    def check_permissions(self, request):
        if not settings.SECURITY_COMMAND_EXECUTION:
            return self.permission_denied(request, str(COMMAND_EXECUTION_DISABLED))
        return super().check_permissions(request)

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return JobExecutionHostDetailSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return JobExecutionHost.objects.none()
        workspace = get_request_workspace(self.request)
        executions = JobExecution.objects.filter(execution_scope_q(workspace, cast(User, self.request.user)))
        return JobExecutionHost.objects.filter(execution__in=executions).select_related('asset')


class JobExecutionResultViewSet(mixins.RetrieveModelMixin, JMSGenericViewSet):
    serializer_class = JobExecutionResultSerializer
    perm_model = JobExecution
    http_method_names = ['get', 'head', 'options']
    rbac_perms = {'retrieve': 'ops.view_jobexecution'}

    def get_object(self):
        with tmp_to_org(get_current_org()):
            execution = get_visible_execution(cast(User, self.request.user), str(self.kwargs['task_id']))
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

        is_upload = request.data.get('action') == 'upload'
        workspace = get_request_team_workspace(request)
        if workspace is not None:
            action = WorkspaceAssetAction.upload if is_upload else WorkspaceAssetAction.execute
            targets = expand_job_targets(assets, Node.objects.filter(id__in=node_ids))
            usernames = get_workspace_account_usernames(workspace, targets, action, query=query)
            return Response(data=self.top_usernames(usernames))

        assets = merge_nodes_and_assets(node_ids, assets, request.user)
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

        return Response(data=self.top_usernames(usernames))

    @staticmethod
    def top_usernames(usernames: list[str]) -> list[dict]:
        counts = Counter(usernames)
        return [
            {'username': username, 'total': total}
            for username, total in sorted(
                counts.items(),
                key=lambda item: (item[1], item[0]),
                reverse=True,
            )[:10]
        ]


def quick_inventory(
        request: Request, plan: TargetPlan, action: str, module: str = 'shell',
) -> tuple[JMSPermedInventory, dict[uuid.UUID, list[str]]]:
    workspace = get_request_workspace(request)
    user = cast(User, request.user)
    check_quick_run_perm(workspace, user)
    upload = action == 'upload'
    if settings.SAFE_MODE or not user.has_perm('ops.add_jobtemplate'):
        raise PermissionDenied()
    if upload:
        module = 'shell'
    elif not settings.SECURITY_COMMAND_EXECUTION:
        raise PermissionDenied(COMMAND_EXECUTION_DISABLED)
    inventory: JMSPermedInventory
    if workspace.is_team:
        inventory = WorkspaceInventory(
            workspace, plan.assets, [], module=module, account_policy='skip',
            host_callback=check_workspace_upload_protocols if upload else None,
            action=WorkspaceAssetAction.upload if upload else WorkspaceAssetAction.execute,
        )
    else:
        inventory = JMSPermedInventory(
            plan.assets, [], user=user, module=module, account_policy='skip',
            host_callback=partial(check_upload_permission, user=user) if upload else None,
        )
    choices = quick_account_options(
        inventory, plan, workspace=workspace if workspace.is_team else None, user=user, upload=upload,
    )
    return inventory, choices


class QuickAccountsAPI(APIView):
    permission_classes = [IsValidUser]

    @extend_schema(request=QuickAccountMatchSerializer, responses=OpenApiTypes.OBJECT)
    def post(self, request: Request) -> Response:
        serializer = QuickAccountMatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        plan = TargetPlan(asset_ids=data['assets'], default_accounts=data['accounts'])
        inventory, choices = quick_inventory(request, plan, data['action'])
        accounts = match_account_order(inventory, plan, data['fallback'], choices)
        refs = {
            str(asset.pk): {'name': asset.name, 'address': asset.address}
            for asset in inventory.assets if choices.get(asset.pk)
        }
        return Response({
            'accounts': accounts,
            'options': {str(pk): names for pk, names in choices.items() if names},
            'refs': refs,
        })


class QuickTargetsAPI(APIView):
    permission_classes = [IsValidUser]

    @extend_schema(request=QuickTargetSerializer, responses=OpenApiTypes.OBJECT)
    def post(self, request: Request) -> Response:
        serializer = QuickTargetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        assignments = {row['id']: row['account'] for row in data['targets']}
        if len(assignments) != len(data['targets']):
            raise ValidationError(_('Invalid targets'))
        plan = TargetPlan(asset_ids=list(assignments), accounts={str(pk): name for pk, name in assignments.items()})
        inventory, choices = quick_inventory(request, plan, data['action'], data['module'])
        inventory.bind_target_plan(plan)
        # Never return the identity of an inaccessible asset or substitute a different username.
        allowed = [pk for pk, name in assignments.items() if name in choices.get(pk, ())]
        inventory.assets = inventory.assets.filter(pk__in=allowed)
        with tempfile.TemporaryDirectory(prefix='jms-quick-') as tmp:
            classified = inventory.get_classified_hosts(tmp)
        for host in classified['runnable']:
            host['account'] = plan.accounts[str(host['id'])]
        for pk in set(assignments).difference(allowed):
            classified['error'].append({'id': str(pk), 'name': str(pk), 'error': _('No account available')})
        return Response(classified)


class ClassifiedHostsAPI(APIView):
    permission_classes = [IsValidUser]

    def post(self, request: Request, **kwargs: object) -> Response:
        asset_ids = request.data.get('assets', [])
        node_ids = request.data.get('nodes', [])
        runas_policy = request.data.get('runas_policy', 'privileged_first')
        account_prefer = request.data.get('runas', 'root,Administrator')
        module = request.data.get('module', 'shell')
        job_type = request.data.get('type')
        assets = list(Asset.objects.filter(id__in=asset_ids).all())
        workspace = get_request_team_workspace(request)
        if workspace is not None:
            is_upload = job_type == Types.upload_file
            inventory = WorkspaceInventory(
                workspace, assets, Node.objects.filter(id__in=node_ids),
                account_policy=runas_policy, account_prefer=account_prefer, module=module,
                host_callback=check_workspace_upload_protocols if is_upload else None,
                action=WorkspaceAssetAction.upload if is_upload else WorkspaceAssetAction.execute,
            )
        else:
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
        with tempfile.TemporaryDirectory() as tmp_dir:
            classified_hosts = inventory.get_classified_hosts(tmp_dir)

        return Response(data=classified_hosts)
