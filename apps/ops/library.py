"""The template market: publish revisions of scripts, projects and job templates, and copy them into workspaces.

An item is a snapshot of one published revision. Later changes to the source do not
affect it, and copies made from it are independent resources of the target workspace.

Job template items bundle the script or project the template uses, at the revision
that template revision runs. Targets, inventories, variable sets and credentials
belong to the source workspace (assets of its organization, secrets), so they are not
published: the item lists what the template used (`requires`) and copies start without.
"""
import os
import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models import F, Model
from django.utils.translation import gettext, gettext_lazy as _
from rest_framework.exceptions import PermissionDenied, ValidationError

from ops.const import LibraryResourceType, ProjectSourceType, Types
from ops.credentials import merge_environment_ids
from ops.models import (
    Credential, Inventory, JobTemplate, LibraryItem, Project, ResourceRevision, Script, Variable, VariableSet,
)
from ops.revisions import JOB_CONTENT_FIELDS, PARAMETER_FIELDS, get_revision, publish
from orgs.utils import current_org, tmp_to_org
from workspaces.const import WorkspaceAction
from workspaces.models import Workspace

if TYPE_CHECKING:
    from users.models import User

__all__ = [
    'publish_library_item', 'copy_library_item', 'copy_tree', 'library_resource_type', 'library_file',
    'copy_permissions', 'CopyResult', 'LIBRARY_FILE_MAX_BYTES',
]

# Text files larger than this are previewed truncated.
LIBRARY_FILE_MAX_BYTES = 256 * 1024
# Names tried for a dependency whose name is taken in the target workspace.
MAX_NAME_SUFFIX = 100

RESOURCE_TYPES: dict[type, str] = {
    Script: LibraryResourceType.script, Project: LibraryResourceType.project,
    JobTemplate: LibraryResourceType.job_template,
}


def library_resource_type(resource: Model) -> str:
    resource_type = RESOURCE_TYPES.get(type(resource))
    if resource_type is None:
        raise ValidationError({'resource_type': _('This kind of resource cannot be published to the market')})
    return resource_type


def _parameters(content: dict) -> list[dict[str, Any]]:
    """Published parameter definitions; secret default values were never part of them."""
    return [{f: item.get(f) for f in PARAMETER_FIELDS if f in item} for item in content.get('parameters') or []]


def create_variables(items: list[dict[str, Any]], creator: 'User', **parent: Model) -> None:
    Variable.objects.bulk_create([
        Variable(
            creator=creator, **{k: v for k, v in item.items() if k in PARAMETER_FIELDS and k != 'extra_args'},
            extra_args=item.get('extra_args') or {}, **parent,
        )
        for item in items
    ])


def copy_tree(src: str, dest: str) -> None:
    """Copy a project directory, refusing symlinks."""
    if os.path.islink(src) or not os.path.isdir(src):
        raise ValidationError(_('The playbook files are missing'))

    def reject_symlinks(directory: str, names: list[str]) -> list[str]:
        if any(os.path.islink(os.path.join(directory, name)) for name in names):
            raise ValidationError(_('Invalid file path'))
        return []

    try:
        shutil.copytree(src, dest, ignore=reject_symlinks)
    except Exception:
        if os.path.isdir(dest) and not os.path.islink(dest):
            shutil.rmtree(dest)
        raise


def _file_list(directory: str) -> list[str]:
    files = []
    for root, dirs, names in os.walk(directory):
        dirs.sort()
        for name in sorted(names):
            path = os.path.join(root, name)
            if os.path.isfile(path) and not os.path.islink(path):
                files.append(os.path.relpath(path, directory).replace(os.sep, '/'))
    return files


def _check_name(resource_type: str, name: str) -> None:
    if not name:
        raise ValidationError({'name': _('This field is required.')})
    if LibraryItem.objects.filter(resource_type=resource_type, name=name).exists():
        raise ValidationError({'name': _('A template with this name is already in the market')})


def _dependency_revision(model: type, pk: Any, pinned: int | None, user: 'User') -> tuple[Any, ResourceRevision]:
    """The script or project a template revision uses, at the revision its runs use."""
    from ops.workspace_scope import has_resource_perm
    resource = model.objects.filter(pk=pk).select_related('latest_revision').first()
    label = gettext('Script') if model is Script else gettext('Playbook project')
    if resource is None:
        raise ValidationError({'resource': gettext('The {resource} of the job no longer exists').format(
            resource=label)})
    if not has_resource_perm(resource, user, WorkspaceAction.view):
        raise PermissionDenied(gettext('You cannot read the {resource} of this job').format(resource=label))
    revision = get_revision(resource, pinned)
    if revision is None:
        raise ValidationError({'resource': gettext('{resource} "{name}" has no published revision').format(
            resource=label, name=resource.name)})
    return resource, revision


def _project_bundle(project: Project, revision: ResourceRevision) -> dict[str, Any]:
    content = revision.content or {}
    bundle: dict[str, Any] = {'parameters': _parameters(content), 'files': sorted(content.get('files') or {})}
    for key in ('kind', 'default_entry'):
        if key in content:
            bundle[key] = content[key]
    if content.get('git'):
        # Copies are built-in projects; the repository is shown where the files came from.
        bundle['git'] = {k: content['git'].get(k) for k in ('url', 'ref_type', 'ref', 'commit')}
    return bundle


def _requires(content: dict) -> dict[str, Any]:
    """What the template used that a copy has to set up again."""
    targets = content.get('targets') or {}
    requires: dict[str, Any] = {
        'groups': sorted(g.get('name') for g in targets.get('groups') or [] if g.get('name')),
        'target_group': content.get('target_group') or '',
        'inventory': '',
        'variable_sets': [],
        'credentials': [],
    }
    environment: dict = {}
    if content.get('inventory'):
        inventory = Inventory.objects.filter(pk=content['inventory']).first()
        if inventory is not None:
            requires['inventory'] = inventory.name
            revision = get_revision(inventory, content.get('inventory_revision'))
            environment = (revision.content if revision else None) or {}
            groups = environment.get('groups') or []
            requires['groups'] = sorted(g.get('name') for g in groups if g.get('name'))
    available = environment.get('credentials') or []
    selected = [pk for pk in content.get('inventory_credentials') or [] if pk in available]
    variable_sets, credentials = merge_environment_ids(
        (environment.get('variable_sets') or [], available), selected,
        content.get('variable_sets') or [], content.get('credentials') or [],
    )
    if variable_sets:
        names = dict(VariableSet.objects.filter(pk__in=variable_sets).values_list('id', 'name'))
        requires['variable_sets'] = [names[pk] for pk in _uuids(variable_sets) if pk in names]
    if credentials:
        rows = {c.id: c for c in Credential.objects.filter(pk__in=credentials).only('id', 'name', 'kind')}
        requires['credentials'] = [
            {'name': rows[pk].name, 'kind': rows[pk].kind} for pk in _uuids(credentials) if pk in rows
        ]
    return requires


def _uuids(values: list[Any]) -> list[Any]:
    import uuid
    result = []
    for value in values:
        try:
            result.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return result


def _template_bundle(revision: ResourceRevision, user: 'User') -> tuple[dict, str | None]:
    """The content of a job template item, and the project files to copy with it."""
    content = revision.content or {}
    if content.get('type') not in (Types.adhoc, Types.playbook):
        raise ValidationError({'resource': _('Only command and playbook job templates can be published')})
    bundle: dict[str, Any] = {f: content.get(f) for f in JOB_CONTENT_FIELDS}
    bundle['parameters'] = _parameters(content)
    files_dir = None
    if content['type'] == Types.adhoc and content.get('script'):
        script, script_revision = _dependency_revision(Script, content['script'], content.get('script_revision'), user)
        source = script_revision.content or {}
        bundle['script'] = {
            'name': script.name, 'revision': script_revision.version,
            'pinned': bool(content.get('script_revision')),
            'module': source.get('module') or 'shell', 'args': source.get('args') or '',
            'parameters': _parameters(source),
        }
    elif content['type'] == Types.playbook or content.get('project'):
        if not content.get('project'):
            raise ValidationError({'resource': _('The job has no playbook project')})
        project, project_revision = _dependency_revision(
            Project, content['project'], content.get('project_revision'), user,
        )
        bundle['project'] = {
            'name': project.name, 'revision': project_revision.version,
            'pinned': bool(content.get('project_revision')), **_project_bundle(project, project_revision),
        }
        files_dir = project_revision.snapshot_dir
    bundle['requires'] = _requires(content)
    return bundle, files_dir


def publish_library_item(
        resource: Script | Project | JobTemplate, *, publisher: 'User', revision: int | str | None = None,
        name: str = '', comment: str = '',
) -> LibraryItem:
    """Publish a published revision of the resource (the latest by default), never its draft."""
    resource_type = library_resource_type(resource)
    name = (name or resource.name or '').strip()
    _check_name(resource_type, name)
    published = get_revision(resource, revision)
    if published is None:
        if revision not in (None, '', 'latest'):
            raise ValidationError({'revision': gettext('Revision {version} does not exist').format(version=revision)})
        raise ValidationError({'resource': _('Publish a revision of it first')})
    source = published.content or {}
    files_dir = None
    if isinstance(resource, Script):
        content: dict[str, Any] = {
            'module': source.get('module') or 'shell', 'args': source.get('args') or '',
            'parameters': _parameters(source),
        }
    elif isinstance(resource, Project):
        content = _project_bundle(resource, published)
        files_dir = published.snapshot_dir
    else:
        content, files_dir = _template_bundle(published, publisher)
    item = LibraryItem.objects.create(
        name=name, resource_type=resource_type, comment=comment or source.get('comment') or resource.comment or '',
        content=content, source_workspace_id=getattr(resource, 'workspace_id', None), source_id=resource.id,
        source_revision=published.version, publisher=publisher,
        created_by=str(publisher), updated_by=str(publisher),
    )
    if files_dir is not None:
        try:
            copy_tree(files_dir, item.work_dir)
        except Exception:
            item.delete()
            raise
    return item


# ---------------------------------------------------------------- copy


@dataclass
class CopyResult:
    resource: Script | Project | JobTemplate
    # Scripts and projects created for a job template, in creation order.
    dependencies: list[Script | Project] = field(default_factory=list)


def copy_permissions(item: LibraryItem) -> list[str]:
    """The RBAC permissions copying the item needs."""
    if item.resource_type == LibraryResourceType.script:
        return ['ops.add_script']
    if item.resource_type == LibraryResourceType.project:
        return ['ops.add_project']
    content = item.content or {}
    perms = ['ops.add_jobtemplate']
    if content.get('script'):
        perms.append('ops.add_script')
    if content.get('project'):
        perms.append('ops.add_project')
    return perms


def _free_name(model: type, workspace: Workspace, base: str) -> str:
    base = (base or '')[:120] or gettext('Untitled')
    names = set(model.objects.filter(workspace=workspace, name__startswith=base).values_list('name', flat=True))
    if base not in names:
        return base
    for index in range(2, MAX_NAME_SUFFIX + 2):
        candidate = f'{base} ({index})'
        if candidate not in names:
            return candidate
    raise ValidationError({'name': _('This name already exists in the workspace')})


def _check_free(model: type, workspace: Workspace, name: str) -> None:
    if model.objects.filter(workspace=workspace, name=name).exists():
        raise ValidationError({'name': _('This name already exists in the workspace')})


def _common(name: str, comment: str, workspace: Workspace, user: 'User') -> dict[str, Any]:
    return {
        'name': name, 'comment': (comment or '')[:1024], 'creator': user, 'workspace': workspace,
        'created_by': str(user), 'updated_by': str(user),
    }


def _create_script(data: dict, name: str, comment: str, workspace: Workspace, user: 'User') -> Script:
    script = Script.objects.create(
        module=data.get('module') or 'shell', args=data.get('args') or '', **_common(name, comment, workspace, user),
    )
    create_variables(data.get('parameters') or [], user, script=script)
    return script


def _create_project(data: dict, files_dir: str, name: str, comment: str, workspace: Workspace,
                    user: 'User', created: list[str]) -> Project:
    project = Project.objects.create(
        source_type=ProjectSourceType.builtin, kind=data.get('kind', 'playbook'),
        default_entry=data.get('default_entry', ''), **_common(name, comment, workspace, user),
    )
    copy_tree(files_dir, project.draft_dir)
    created.append(project.draft_dir)
    create_variables(data.get('parameters') or [], user, project=project)
    return project


def _copy_template(item: LibraryItem, name: str, workspace: Workspace, user: 'User',
                   created_dirs: list[str]) -> CopyResult:
    content = item.content or {}
    _check_free(JobTemplate, workspace, name)
    dependencies: list[Script | Project] = []
    fields: dict[str, Any] = {f: content[f] for f in JOB_CONTENT_FIELDS if content.get(f) is not None}
    fields['run_options'] = fields.get('run_options') or {}
    if content.get('script'):
        data = content['script']
        script = _create_script(data, _free_name(Script, workspace, data.get('name') or name), '', workspace, user)
        dependencies.append(script)
        fields.update(script=script, script_revision=1 if data.get('pinned') else None)
    if content.get('project'):
        data = content['project']
        project = _create_project(
            data, item.work_dir, _free_name(Project, workspace, data.get('name') or name), '', workspace, user,
            created_dirs,
        )
        dependencies.append(project)
        if project.kind == 'script':
            # NULL follows the entry's interpreter. The model default is Shell.
            fields['module'] = content.get('module')
        fields.update(project=project, project_revision=1 if data.get('pinned') else None)
    org_id = workspace.org_id if workspace.is_team else str(current_org.id)
    with tmp_to_org(org_id):
        job = JobTemplate.objects.create(owner=user, **fields, **_common(name, item.comment, workspace, user))
    create_variables(content.get('parameters') or [], user, job_template=job)
    for dependency in dependencies:
        publish(dependency, user, gettext('Copied from the template market: {name}').format(name=item.name))
    return CopyResult(resource=job, dependencies=dependencies)


def copy_library_item(item: LibraryItem, workspace: Workspace, user: 'User', name: str = '') -> CopyResult:
    name = (name or item.name).strip()
    content = item.content or {}
    if item.resource_type == LibraryResourceType.job_template and not workspace.is_team and current_org.is_root():
        raise ValidationError({'workspace': _('Switch to an organization to copy a job template')})
    created_dirs: list[str] = []
    try:
        with transaction.atomic():
            if item.resource_type == LibraryResourceType.script:
                _check_free(Script, workspace, name)
                result = CopyResult(_create_script(content, name, item.comment, workspace, user))
            elif item.resource_type == LibraryResourceType.project:
                _check_free(Project, workspace, name)
                result = CopyResult(_create_project(content, item.work_dir, name, item.comment, workspace, user,
                                                    created_dirs))
            else:
                result = _copy_template(item, name, workspace, user, created_dirs)
            # Copies start published, like resources created in the workspace.
            publish(result.resource, user,
                    gettext('Copied from the template market: {name}').format(name=item.name))
            LibraryItem.objects.filter(id=item.id).update(copies=F('copies') + 1)
    except Exception:
        # The transaction rolls back the rows, not the files.
        for directory in created_dirs:
            if os.path.isdir(directory) and not os.path.islink(directory):
                shutil.rmtree(directory, ignore_errors=True)
        raise
    return result


# ---------------------------------------------------------------- preview


def library_file(item: LibraryItem, path: str) -> dict[str, Any]:
    """A file of a project item, or of the project bundled with a job template item."""
    files = (item.content or {}).get('files')
    if files is None:
        files = ((item.content or {}).get('project') or {}).get('files')
    if not path or path not in (files or []):
        raise ValidationError({'path': _('No such file')})
    root = os.path.realpath(item.work_dir)
    full = os.path.realpath(os.path.join(root, path))
    if not full.startswith(root + os.sep) or os.path.islink(os.path.join(item.work_dir, path)) \
            or not os.path.isfile(full):
        raise ValidationError({'path': _('No such file')})
    size = os.path.getsize(full)
    with open(full, 'rb') as f:
        data = f.read(LIBRARY_FILE_MAX_BYTES)
    truncated = size > LIBRARY_FILE_MAX_BYTES
    binary = {'path': path, 'size': size, 'binary': True, 'truncated': False, 'content': ''}
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as e:
        # The cut of a truncated file may split a character.
        if not truncated or e.start < len(data) - 3:
            return binary
        text = data[:e.start].decode('utf-8', errors='replace')
    if '\x00' in text:
        return binary
    return {'path': path, 'size': size, 'binary': False, 'truncated': truncated, 'content': text}
