"""The template market: publish snapshots of templates and copy them into workspaces."""
import os
import shutil
from typing import TYPE_CHECKING, Any

from django.db.models import F, Model, QuerySet
from django.utils.translation import gettext, gettext_lazy as _
from rest_framework.exceptions import ValidationError

from ops.const import LibraryResourceType, Scope
from ops.models import Script, LibraryItem, Project, Variable
from workspaces.models import Workspace

if TYPE_CHECKING:
    from users.models import User

__all__ = ['publish_library_item', 'copy_library_item', 'snapshot_variables', 'copy_tree']

VARIABLE_FIELDS = ('name', 'var_name', 'default_value', 'type', 'tips', 'required', 'extra_args', 'group')


def snapshot_variables(variables: 'QuerySet[Variable]') -> list[dict[str, Any]]:
    return [{field: getattr(v, field) for field in VARIABLE_FIELDS} for v in variables.order_by('date_created')]


def create_variables(items: list[dict[str, Any]], creator: 'User', **parent: Model) -> None:
    Variable.objects.bulk_create([
        Variable(creator=creator, **{k: v for k, v in item.items() if k in VARIABLE_FIELDS}, **parent)
        for item in items
    ])


def copy_tree(src: str, dest: str) -> None:
    """Copy a playbook directory, refusing symlinks."""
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


def check_library_name(resource_type: str, name: str) -> None:
    if LibraryItem.objects.filter(resource_type=resource_type, name=name).exists():
        raise ValidationError({'name': _('A template with this name is already in the market')})


def publish_library_item(
        resource: Script | Project, *, publisher: 'User', name: str = '', comment: str = '',
) -> LibraryItem:
    """Publish the latest published revision of the resource, not its draft."""
    resource_type = LibraryResourceType.adhoc if isinstance(resource, Script) else LibraryResourceType.playbook
    name = name or resource.name or ''
    check_library_name(resource_type, name)
    revision = resource.latest_revision
    if revision is None:
        raise ValidationError({'resource': _('Publish a revision of it first')})
    published = revision.content or {}
    variables = [
        {f: item.get(f) for f in VARIABLE_FIELDS if f in item} for item in published.get('parameters', [])
    ]
    if isinstance(resource, Script):
        content = {'module': published.get('module'), 'args': published.get('args', ''), 'variables': variables}
    else:
        content = {'variables': variables}
    content['revision'] = revision.version
    item = LibraryItem.objects.create(
        name=name, resource_type=resource_type, comment=comment or published.get('comment') or '',
        content=content, source_workspace_id=getattr(resource, 'workspace_id', None), source_id=resource.id,
        publisher=publisher, created_by=str(publisher), updated_by=str(publisher),
    )
    if isinstance(resource, Project):
        try:
            copy_tree(revision.snapshot_dir, item.work_dir)
        except Exception:
            item.delete()
            raise
    return item


def copy_library_item(item: LibraryItem, workspace: Workspace, user: 'User', name: str = '') -> Script | Project:
    name = name or item.name
    content = item.content or {}
    variables = content.get('variables', [])
    common = {
        'name': name, 'comment': item.comment[:1024], 'creator': user, 'workspace': workspace,
        'scope': Scope.private, 'created_by': str(user), 'updated_by': str(user),
    }
    if item.resource_type == LibraryResourceType.adhoc:
        if Script.objects.filter(workspace=workspace, name=name).exists():
            raise ValidationError({'name': _('This name already exists in the workspace')})
        resource: Script | Project = Script.objects.create(
            module=content.get('module', 'shell'), args=content.get('args', ''), **common,
        )
        create_variables(variables, user, script=resource)
    else:
        if Project.objects.filter(workspace=workspace, name=name).exists():
            raise ValidationError({'name': _('This name already exists in the workspace')})
        resource = Project.objects.create(**common)
        try:
            copy_tree(item.work_dir, resource.work_dir)
        except Exception:
            resource.delete()
            raise
        create_variables(variables, user, project=resource)
    # Copies start published, like resources created in the workspace.
    from ops.revisions import publish
    publish(resource, user, gettext('Copied from the template market: {name}').format(name=item.name))
    LibraryItem.objects.filter(id=item.id).update(copies=F('copies') + 1)
    return resource
