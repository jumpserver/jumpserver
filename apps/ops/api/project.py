import os
import shutil
import stat
from typing import Any, TextIO, cast

from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.db import transaction
from django.db.models import Q, QuerySet, Value
from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.request import Request
from rest_framework.serializers import BaseSerializer
from rest_framework_bulk.mixins import BulkCreateModelMixin, BulkDestroyModelMixin

from common.api.generic import JMSGenericViewSet, JMSModelViewSet
from common.exceptions import JMSException
from common.serializers import EmptySerializer
from common.utils import is_uuid
from common.utils.http import is_true
from common.utils.yml import atomic_dump_text
from common.utils.zip import safe_extract_zip
from ops.filters import ProjectCatalogFilterSet, ProjectFilterSet
from rbac.permissions import RBACPermission
from users.models import User
from ..exception import PlaybookNoValidEntry
from ..const import ProjectSourceType
from ..models import Project, Script
from ..revisions import get_revision, project_view, publish, restore_parameters
from ..project_manifest import ManifestError, read_manifest
from .revision import RevisionViewSetMixin, revision_rbac_perms
from ..workspace_scope import WorkspaceResourcePermission, has_resource_perm, workspace_scope_q
from workspaces.const import WorkspaceAction
from workspaces.utils import get_request_workspace
from ..playbook_entry import project_entries, project_layout
from ..serializers.project import (
    GitRefsResponseSerializer, GitRefsSerializer, ProjectFileCreateSerializer, ProjectFileDeleteResponseSerializer,
    ProjectFileNodeSerializer, ProjectFileUpdateSerializer, ProjectLayoutSerializer, ProjectSerializer,
    ProjectCatalogSerializer, TaskIdSerializer,
)
from workspaces.utils import check_workspace_perm

__all__ = ["ProjectViewSet", "ProjectFileViewSet"]

from rest_framework.response import Response
from django.utils._os import safe_join
from django.utils.translation import gettext, gettext_lazy as _


def unzip_playbook(src, dest):
    safe_extract_zip(src, dest)


GIT_SOURCE_FIELDS = ('kind', 'git_url', 'git_ref_type', 'git_ref', 'git_credential_id', 'default_entry')


def queue_project_sync(project: Project, user: User | None, *, detect_kind: bool = False) -> str:
    """Sync a Git project in a celery task once the transaction commits; returns the task id."""
    import uuid
    from ..tasks import sync_project_task
    task_id = str(uuid.uuid4())
    args = (str(project.id), str(user.id) if user else None)
    kwargs = {'detect_kind': True} if detect_kind else {}
    transaction.on_commit(lambda: sync_project_task.apply_async(args, kwargs=kwargs, task_id=task_id))
    return task_id


class ProjectViewSet(RevisionViewSetMixin, BulkCreateModelMixin, BulkDestroyModelMixin, JMSModelViewSet):
    serializer_class = ProjectSerializer
    permission_classes = (RBACPermission, WorkspaceResourcePermission)
    queryset = Project.objects.all()
    search_fields = ('name', 'comment')
    filterset_class = ProjectFilterSet
    custom_filter_fields = [
        {'name': 'only_mine', 'type': 'boolean', 'methods': ['GET']},
        {'name': 'clone_from', 'schema': {'type': 'string', 'format': 'uuid'}, 'methods': ['POST']},
    ]
    ordering_fields = (  # pyright: ignore[reportAssignmentType]
        'name', 'source_type', 'created_by', 'date_created',
        'date_updated',
    )

    rbac_perms = {
        'layout': 'ops.view_project',
        'sync': 'ops.change_project',
        'reset_host_key': 'ops.change_project',
        'git_refs': 'ops.change_project',
        **revision_rbac_perms('project'),
    }
    workspace_actions = {
        **RevisionViewSetMixin.workspace_actions,
        'sync': WorkspaceAction.edit, 'reset_host_key': WorkspaceAction.edit,
    }

    @extend_schema(responses=ProjectCatalogSerializer(many=True), parameters=[
        OpenApiParameter(key, str) for key in ('id', 'search', 'name', 'kind', 'comment', 'source_type', 'creator', 'order')
    ])
    @action(methods=['get'], detail=False, permission_classes=[WorkspaceResourcePermission],
            serializer_class=ProjectCatalogSerializer, filterset_class=ProjectCatalogFilterSet, filter_backends=[])
    def catalog(self, request: Request) -> Response:
        """One page of file projects and older scripts, checking each model's read permission."""
        user = cast(User, request.user)
        scope = workspace_scope_q(get_request_workspace(request), user)
        params = request.query_params
        querysets: dict[str, QuerySet] = {}
        if user.has_perm('ops.view_project'):
            querysets['project'] = Project.objects.filter(scope)
        if user.has_perm('ops.view_script'):
            querysets['script'] = Script.objects.filter(scope).annotate(
                kind=Value('script'), source_type=Value('builtin'),
            )
        if not querysets:
            raise PermissionDenied()
        key = params.get('id') or params.get('id__exact', '')
        model, _, pk = key.partition(':') if ':' in key else ('project', '', key)
        if key and (model not in ('script', 'project') or not is_uuid(pk)):
            raise ValidationError({'id': gettext('Invalid ID')})
        creator = params.get('creator') or params.get('creator__exact')
        if creator and not is_uuid(creator):
            raise ValidationError({'creator': gettext('Invalid ID')})
        order = params.get('order') or params.get('ordering') or '-date_updated'
        if order.removeprefix('-') not in self.ordering_fields:
            order = '-date_updated'
        pages = []
        for resource, qs in querysets.items():
            if key and model != resource:
                continue
            if key:
                qs = qs.filter(pk=pk)
            if creator:
                qs = qs.filter(creator_id=creator)
            if is_true(params.get('only_mine')):
                qs = qs.filter(creator=user)
            if search := params.get('search'):
                qs = qs.filter(Q(name__icontains=search) | Q(comment__icontains=search))
            for field in ('name', 'comment', 'kind', 'source_type'):
                if exact := params.get(field + '__exact'):
                    qs = qs.filter(**{field: exact})
                elif value := params.get(field):
                    lookup = field + '__iexact' if field in ('name', 'comment') else field
                    qs = qs.filter(**{lookup: value})
                if field in ('name', 'comment') and (text := params.get(field + '__icontains')):
                    qs = qs.filter(**{field + '__icontains': text})
            # Order and paginate the combined IDs before loading files or revision metadata.
            pages.append(qs.order_by().annotate(resource=Value(resource)).values(
                'id', 'resource', *self.ordering_fields,
            ))
        rows = (pages[0].union(*pages[1:], all=True).order_by(order, 'id', 'resource')
                if pages else Project.objects.none().values('id'))
        pager = LimitOffsetPagination()
        pager.default_limit = settings.DEFAULT_PAGE_SIZE
        pager.max_limit = settings.MAX_PAGE_SIZE
        page = pager.paginate_queryset(rows, request) or []
        objects = {}
        for resource, qs in querysets.items():
            ids = [item['id'] for item in page if item['resource'] == resource]
            for obj in qs.filter(pk__in=ids).select_related('latest_revision'):
                objects[resource, obj.pk] = obj
        items = [objects[k] for row in page if (k := (row['resource'], row['id'])) in objects]
        return pager.get_paginated_response(ProjectCatalogSerializer(items, many=True).data)

    @extend_schema(request=None, responses=TaskIdSerializer)
    @action(methods=['post'], detail=True, url_path='sync')
    def sync(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Sync a Git project in the background; a new commit is published as a revision."""
        project = self.get_object()
        if not project.is_git:
            raise ValidationError({'detail': _('Only Git projects can be synced')})
        return Response({'task_id': queue_project_sync(project, cast(User, request.user))})

    @extend_schema(request=None, responses=ProjectSerializer)
    @action(methods=['post'], detail=True, url_path='reset-host-key')
    def reset_host_key(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Forget the recorded SSH host key; the next sync records the server's key."""
        project = self.get_object()
        if not project.is_git:
            raise ValidationError({'detail': _('Only Git projects can be synced')})
        Project.objects.filter(pk=project.pk).update(git_host_key='')
        project.git_host_key = ''
        return Response(self.get_serializer(project).data)

    @extend_schema(request=GitRefsSerializer, responses=GitRefsResponseSerializer)
    @action(methods=['post'], detail=False, url_path='git-refs')
    def git_refs(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Branches and tags of a repository, for forms; also tests the connection."""
        from ..git_sync import GitError, list_remote_refs
        user = cast(User, request.user)
        workspace = get_request_workspace(request)
        check_workspace_perm(workspace, user, WorkspaceAction.edit)
        serializer = GitRefsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        credential = serializer.validated_data.get('git_credential')
        if credential is not None and credential.workspace_id != workspace.id:
            raise ValidationError({'git_credential': _('The credential is not in this workspace')})
        try:
            data = list_remote_refs(serializer.validated_data['git_url'], credential)
        except GitError as e:
            raise ValidationError({'git_url': str(e)})
        return Response(GitRefsResponseSerializer(data).data)

    @extend_schema(parameters=[OpenApiParameter('revision', str)], responses=ProjectLayoutSerializer)
    @action(methods=['get'], detail=True, url_path='layout')
    def layout(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Entry files and directories of the project, and what runs leave out."""
        from ..ansible.runner import UNSAFE_PLAYBOOK_PATTERNS
        playbook = self.get_object()
        work_dir = playbook.work_dir
        version = request.query_params.get('revision')
        if version and version != 'draft':
            revision = get_revision(playbook, version)
            if revision is None:
                raise ValidationError({'revision': _('This revision does not exist')})
            playbook = project_view(playbook, revision)
            work_dir = playbook.work_dir
        default, entries = project_entries(work_dir, playbook.kind, playbook.default_entry)
        data = {
            'kind': playbook.kind, 'default': default, 'entries': entries,
            **project_layout(work_dir, UNSAFE_PLAYBOOK_PATTERNS),
        }
        return Response(ProjectLayoutSerializer(data).data)

    def allow_bulk_destroy(self, qs, filtered):
        for obj in filtered:
            self.check_object_permissions(self.request, obj)
        return True

    def perform_destroy(self, instance):
        if instance.jobtemplate_set.exists():
            raise JMSException(code='playbook_has_job', detail={"msg": _("Currently playbook is being used in a job")})
        instance_id = instance.id
        super().perform_destroy(instance)
        dest_path = safe_join(settings.DATA_DIR, "ops", "playbook", instance_id.__str__())
        if os.path.exists(dest_path):
            shutil.rmtree(dest_path)
        from ..git_sync import remove_git_cache
        remove_git_cache(instance_id)

    def get_queryset(self):
        queryset = super().get_queryset()
        if getattr(self, 'swagger_fake_view', False):
            return queryset.none()
        user = cast(User, self.request.user)
        workspace = get_request_workspace(self.request)
        queryset = queryset.filter(workspace_scope_q(workspace, user)).select_related('latest_revision')
        if is_true(self.request.query_params.get('only_mine')):
            queryset = queryset.filter(creator=user)
        return queryset

    def perform_create(self, serializer: BaseSerializer) -> None:
        user = cast(User, self.request.user)
        if serializer.validated_data.get('source_type') == ProjectSourceType.git:
            # The first sync publishes the first revision; until then templates cannot use it.
            instance = serializer.save()
            os.makedirs(instance.draft_dir, exist_ok=True)
            queue_project_sync(instance, user, detect_kind='kind' not in self.request.data)
            return
        self.create_project(serializer)
        # New projects start published, so templates can run them right away.
        publish(serializer.instance, user, gettext('Initial revision'))

    def perform_update(self, serializer):
        instance = serializer.instance
        before = [getattr(instance, name) for name in GIT_SOURCE_FIELDS]
        super().perform_update(serializer)
        instance = serializer.instance
        changed = before != [getattr(instance, name) for name in GIT_SOURCE_FIELDS]
        if isinstance(instance, Project) and instance.is_git and changed:
            queue_project_sync(instance, cast(User, self.request.user))

    def create_project(self, serializer: BaseSerializer) -> None:
        content = serializer.validated_data.get('initial_content')
        base_path = safe_join(settings.DATA_DIR, "ops", "playbook")
        clone_id = self.request.query_params.get('clone_from')

        if clone_id:
            # Any playbook the user can read may be cloned into the current workspace.
            clone_from = Project.objects.filter(id=clone_id).first() if is_uuid(clone_id) else None
            if clone_from and not has_resource_perm(clone_from, cast(User, self.request.user), WorkspaceAction.view):
                clone_from = None
            if not clone_from:
                raise JMSException(code='invalid_clone_id', detail={"msg": gettext("Invalid clone_from id")})
            src_path = safe_join(base_path, str(clone_from.id))
            if not os.path.isdir(src_path):
                raise JMSException(code='invalid_playbook_id', detail={"msg": gettext("clone playbook file not found")})

            def reject_symlinks(directory: str, names: list[str]) -> list[str]:
                if os.path.islink(directory) or any(
                    os.path.islink(os.path.join(directory, name)) for name in names
                ):
                    raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})
                return []

            instance = serializer.save(kind=clone_from.kind, default_entry=clone_from.default_entry)
            dest_path = safe_join(base_path, str(instance.id))
            destination_exists = os.path.lexists(dest_path)
            try:
                shutil.copytree(src_path, dest_path, ignore=reject_symlinks)
            except Exception:
                if not destination_exists and os.path.isdir(dest_path) and not os.path.islink(dest_path):
                    shutil.rmtree(dest_path)
                raise
            return

        instance = serializer.save()
        if 'multipart/form-data' in self.request.headers['Content-Type']:
            src_path = safe_join(settings.MEDIA_ROOT, instance.path.name)
            dest_path = safe_join(base_path, str(instance.id))

            try:
                try:
                    unzip_playbook(src_path, dest_path)
                except RuntimeError:
                    raise JMSException(code='invalid_playbook_file', detail={"msg": gettext("Unzip failed")})

                try:
                    manifest = read_manifest(dest_path)
                except ManifestError as exc:
                    raise ValidationError({'path': str(exc)}) from exc
                if manifest:
                    # ZIP imports are editable snapshots, not linked repositories.
                    instance.kind = manifest.kind
                    instance.default_entry = manifest.entry
                    instance.comment = instance.comment or manifest.description
                    instance.save(update_fields=['kind', 'default_entry', 'comment'])
                    restore_parameters(instance, manifest.parameters, cast(User, self.request.user))
                else:
                    if 'kind' not in self.request.data and not project_entries(dest_path, 'playbook')[1]:
                        instance.kind = 'script'
                        instance.save(update_fields=['kind'])
                    _default, entries = project_entries(dest_path, instance.kind, instance.default_entry)
                    if not entries or (instance.default_entry and not any(e['is_default'] for e in entries)):
                        raise PlaybookNoValidEntry
            except Exception:
                # The request transaction rolls back the model, but not files.
                try:
                    if os.path.exists(dest_path):
                        shutil.rmtree(dest_path)
                finally:
                    instance.path.delete(save=False)
                raise

        else:
            dest_path = safe_join(base_path, str(instance.id))
            os.makedirs(dest_path)
            script = instance.kind == 'script'
            name = instance.default_entry or ('main.sh' if script else 'main.yml')
            path = safe_join(dest_path, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                if script:
                    f.write(content or '# Write your script here\n')
                else:
                    f.write('- hosts: all\n  tasks: []\n' if instance.default_entry else '## write your playbook here')


class ProjectFileViewSet(JMSGenericViewSet):
    permission_classes = (RBACPermission,)
    serializer_classes = {
        'default': EmptySerializer,
        'create': ProjectFileCreateSerializer,
        'partial_update': ProjectFileUpdateSerializer,
    }
    custom_filter_fields = [
        {'name': 'key', 'methods': ['GET']},
        {'name': 'expand', 'methods': ['GET']},
        {'name': 'key', 'required': True, 'methods': ['DELETE']},
    ]
    rbac_perms = {
        'retrieve': 'ops.view_project',
        'create': 'ops.change_project',
        'destroy': 'ops.change_project',
        'partial_update': 'ops.change_project',
    }
    protected_files = Project.entry_filenames

    @staticmethod
    def resolve_file_path(work_path, key, allow_root=False):
        if not isinstance(key, str) or '\x00' in key or '\\' in key or os.path.isabs(key):
            raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})
        if key == 'root':
            key = ''
        elif key.startswith('root/'):
            key = key[5:]

        try:
            root_path = os.path.abspath(work_path)
            file_path = safe_join(root_path, key)
        except (SuspiciousFileOperation, ValueError):
            raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})

        relative_path = os.path.relpath(file_path, root_path)
        if relative_path == '.' and not allow_root:
            raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})

        # safe_join checks the lexical path, so reject links in every component too.
        current = root_path
        if os.path.islink(current):
            raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})
        for part in relative_path.split(os.sep):
            current = os.path.join(current, part)
            if os.path.islink(current):
                raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})
        real_root = os.path.realpath(root_path)
        if os.path.commonpath((real_root, os.path.realpath(file_path))) != real_root:
            raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})
        return file_path

    @staticmethod
    def validate_file_name(name):
        if name in {'.', '..', 'root'} or any(char in name for char in ('/', '\\', '\x00')):
            raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})

    def get_response_serializer(self) -> dict[int, BaseSerializer] | BaseSerializer:
        if self.action == 'create':
            return {200: ProjectFileNodeSerializer()}
        if self.action == 'destroy':
            return {200: ProjectFileDeleteResponseSerializer()}
        return self.get_serializer()

    def get_playbook(self, playbook_id):
        playbook = get_object_or_404(Project, id=playbook_id)
        if not has_resource_perm(playbook, cast(User, self.request.user), WorkspaceAction.edit):
            raise Http404
        if playbook.is_git:
            raise ValidationError({'detail': _('The files of a Git project come from its repository; '
                                               'change them there and sync')})
        return playbook

    def retrieve(self, request, **kwargs):
        playbook_id = kwargs.get('pk')
        user = cast(User, self.request.user)
        playbook = get_object_or_404(Project, id=playbook_id)
        if not has_resource_perm(playbook, user, WorkspaceAction.view):
            raise Http404
        work_path = playbook.work_dir
        file_key = request.query_params.get('key', '')
        if file_key:
            try:
                file_path = self.resolve_file_path(work_path, file_key)
                with open(file_path, 'r') as f:
                    content = f.read()
            except UnicodeDecodeError:
                content = _('Unsupported file content')
            except (SuspiciousFileOperation, FileNotFoundError):
                raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})
            return Response({'content': content})
        else:
            self.resolve_file_path(work_path, '', allow_root=True)
            expand_key = request.query_params.get('expand', '')
            nodes = self.generate_tree(playbook, work_path, expand_key)
            return Response(nodes)

    def create(self, request: Request, **kwargs: Any) -> Response:
        playbook_id = kwargs.get('pk')
        playbook = self.get_playbook(playbook_id)
        work_path = playbook.work_dir

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        full_path = self.resolve_file_path(work_path, data.get('key', ''), allow_root=True)

        is_directory = data.get('is_directory', False)
        content = data.get('content', '')
        name = data.get('name', '')
        self.validate_file_name(name)

        def find_new_name(p, is_file=False):
            if not p:
                if is_file:
                    p = 'new_file.sh' if playbook.kind == 'script' else 'new_file.yml'
                else:
                    p = 'new_dir'
            np = safe_join(full_path, p)
            n = 0
            while os.path.lexists(np):
                n += 1
                np = safe_join(full_path, '{}({})'.format(p, n))
            return np

        try:
            new_file_path = find_new_name(name, not is_directory)
            self.resolve_file_path(work_path, os.path.relpath(new_file_path, work_path))
            if is_directory:
                os.makedirs(new_file_path)
            else:
                with open(new_file_path, 'x') as f:
                    f.write(content)
        except FileExistsError:
            raise JMSException(code='file_already_exists', detail={"msg": _("File already exists")})
        except SuspiciousFileOperation:
            raise JMSException(code='invalid_file_path', detail={"msg": _("Invalid file path")})

        relative_path = os.path.relpath(os.path.dirname(new_file_path), work_path)
        new_node = {
            "name": os.path.basename(new_file_path),
            "title": os.path.basename(new_file_path),
            "id": os.path.relpath(new_file_path, work_path),
            "isParent": is_directory,
            "pId": relative_path if relative_path != '.' else 'root',
            "open": True,
        }
        if not is_directory:
            new_node['iconSkin'] = 'file'
        return Response(ProjectFileNodeSerializer(new_node).data)

    @extend_schema(
        description=(
            'Provide the existing file or directory key and exactly one of new_name or content. '
            'An empty content string clears the file. A blank new_name is invalid.'
        ),
        examples=[
            OpenApiExample('Rename', value={'key': 'tasks.yml', 'new_name': 'setup.yml'}, request_only=True),
            OpenApiExample('Save content', value={'key': 'tasks.yml', 'content': '[]\n'}, request_only=True),
        ],
        responses={200: None, 400: dict[str, list[str]]},
    )
    def partial_update(self, request: Request, **kwargs: Any) -> Response:
        playbook_id = kwargs.get('pk')
        playbook = self.get_playbook(playbook_id)
        work_path = playbook.work_dir

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            file_path = self.resolve_file_path(work_path, data['key'])
        except JMSException as exc:
            raise ValidationError({'key': [_('Invalid file path')]}) from exc

        try:
            file_stat = os.stat(file_path, follow_symlinks=False)
            if 'new_name' in data:
                if os.path.relpath(file_path, work_path).casefold() in self.protected_files:
                    raise ValidationError({'new_name': [_('This file can not be rename')]})
                self.validate_file_name(data['new_name'])
                new_file_path = safe_join(os.path.dirname(file_path), data['new_name'])
                if new_file_path == file_path:
                    return Response(status=status.HTTP_200_OK)
                self.resolve_file_path(work_path, os.path.relpath(new_file_path, work_path))
                if os.path.lexists(new_file_path):
                    raise ValidationError({'new_name': [_('File already exists')]})
                os.rename(file_path, new_file_path)
            else:
                if data.get('is_directory') or stat.S_ISDIR(file_stat.st_mode):
                    raise ValidationError({'key': [_('Cannot edit the content of a directory.')]})

                def write_content(stream: TextIO) -> None:
                    stream.write(data['content'])
                    stream.flush()
                    os.fchmod(stream.fileno(), stat.S_IMODE(file_stat.st_mode))

                atomic_dump_text(file_path, write_content)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise ValidationError({'key': [_('File not found')]}) from exc
        except (JMSException, SuspiciousFileOperation) as exc:
            raise ValidationError({'new_name': [_('Invalid file path')]}) from exc
        return Response(status=status.HTTP_200_OK)

    def destroy(self, request: Request, **kwargs: Any) -> Response:
        playbook_id = kwargs.get('pk')
        playbook = self.get_playbook(playbook_id)
        work_path = playbook.work_dir
        file_key = request.query_params.get('key', '')
        if not file_key:
            raise JMSException(code='file_key_is_required', detail={"msg": _("File key is required")})

        file_path = self.resolve_file_path(work_path, file_key)
        file_key = os.path.relpath(file_path, work_path)
        if file_key.casefold() in self.protected_files:
            raise JMSException(code='This file can not be delete', detail={"msg": _("This file can not be delete")})
        try:
            if os.path.isdir(file_path):
                shutil.rmtree(file_path)
            else:
                os.remove(file_path)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise ValidationError({'key': [_('File not found')]}) from exc
        return Response({'msg': 'ok'})

    @staticmethod
    def generate_tree(playbook: Project, root_path: str, expand_key: str | None = None) -> list[dict[str, Any]]:
        nodes = [{
            "name": playbook.name,
            "title": playbook.name,
            "id": 'root',
            "isParent": True,
            "open": True,
            "pId": '',
            "temp": False
        }]
        for path, dirs, files in os.walk(root_path):
            # Update dirs in place so os.walk visits only directories shown in the tree.
            for names in (dirs, files):
                names[:] = sorted(name for name in names if not os.path.islink(os.path.join(path, name)))

            relative_path = os.path.relpath(path, root_path)
            for d in dirs:
                dir_id = os.path.relpath(safe_join(path, d), root_path)

                node = {
                    "name": d,
                    "title": d,
                    "id": dir_id,
                    "isParent": True,
                    "open": True,
                    "pId": relative_path if relative_path != '.' else 'root',
                    "temp": False
                }
                if expand_key == node['id']:
                    node['open'] = True
                nodes.append(node)
            for f in files:
                file_id = os.path.relpath(safe_join(path, f), root_path)
                node = {
                    "name": f,
                    "title": f,
                    "iconSkin": 'file',
                    "id": file_id,
                    "isParent": False,
                    "open": False,
                    "pId": relative_path if relative_path != '.' else 'root',
                    "temp": False
                }
                nodes.append(node)
        return nodes
