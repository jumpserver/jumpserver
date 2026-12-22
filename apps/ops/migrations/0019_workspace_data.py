"""Move job center data into workspaces.

- Jobs, ad hoc templates and playbooks without a workspace go to their
  creator's personal workspace (created when missing). Rows without a
  creator stay as they are; nobody could see them before either.
- Public templates are also published to the template market, so the
  people who used them can still find and copy them.
"""
import os
import shutil

from django.conf import settings
from django.db import migrations

RESOURCE_MODELS = ('Job', 'AdHoc', 'Playbook')
VARIABLE_FIELDS = ('name', 'var_name', 'default_value', 'type', 'tips', 'required', 'extra_args')


def get_personal_workspaces(apps, user_ids):
    Workspace = apps.get_model('ops', 'Workspace')
    User = apps.get_model('users', 'User')
    workspaces = dict(
        Workspace.objects.filter(type='personal', user_id__in=user_ids).values_list('user_id', 'id')
    )
    missing = User.objects.filter(id__in=set(user_ids) - set(workspaces)).only('id', 'username', 'name')
    Workspace.objects.bulk_create([
        Workspace(
            type='personal', user_id=user.id, name=user.username, org_id='',
            created_by='System', updated_by='System',
        )
        for user in missing
    ])
    workspaces.update(
        Workspace.objects.filter(type='personal', user_id__in=user_ids).values_list('user_id', 'id')
    )
    return workspaces


def move_into_personal_workspaces(apps):
    models = [apps.get_model('ops', name) for name in RESOURCE_MODELS]
    user_ids = set()
    for model in models:
        user_ids.update(
            model.objects.filter(workspace__isnull=True, creator__isnull=False)
            .values_list('creator_id', flat=True).distinct()
        )
    workspaces = get_personal_workspaces(apps, user_ids)
    for model in models:
        for user_id, workspace_id in workspaces.items():
            # A queryset update skips the job version bump and history.
            model.objects.filter(workspace__isnull=True, creator_id=user_id).update(workspace_id=workspace_id)


def unique_name(LibraryItem, resource_type, name, username):
    name = (name or resource_type)[:128]
    if not LibraryItem.objects.filter(resource_type=resource_type, name=name).exists():
        return name
    suffix = f' ({username})'
    candidate = f'{name[:128 - len(suffix)]}{suffix}'
    index = 2
    while LibraryItem.objects.filter(resource_type=resource_type, name=candidate).exists():
        tail = f' ({username} {index})'
        candidate = f'{name[:128 - len(tail)]}{tail}'
        index += 1
    return candidate


def variables_of(Variable, **parent):
    return [
        {field: getattr(v, field) for field in VARIABLE_FIELDS}
        for v in Variable.objects.filter(**parent).order_by('date_created')
    ]


def publish_public_templates(apps):
    LibraryItem = apps.get_model('ops', 'LibraryItem')
    Variable = apps.get_model('ops', 'Variable')
    AdHoc = apps.get_model('ops', 'AdHoc')
    Playbook = apps.get_model('ops', 'Playbook')

    for adhoc in AdHoc.objects.filter(scope='public').select_related('creator').order_by('date_created'):
        if LibraryItem.objects.filter(source_id=adhoc.id).exists():
            continue
        username = adhoc.creator.username if adhoc.creator else '-'
        LibraryItem.objects.create(
            name=unique_name(LibraryItem, 'adhoc', adhoc.name, username), resource_type='adhoc',
            comment=adhoc.comment or '', source_workspace_id=adhoc.workspace_id, source_id=adhoc.id,
            publisher_id=adhoc.creator_id, created_by='System', updated_by='System',
            content={'module': adhoc.module, 'args': adhoc.args, 'variables': variables_of(Variable, adhoc=adhoc)},
        )

    base = os.path.join(settings.DATA_DIR, 'ops')
    for playbook in Playbook.objects.filter(scope='public').select_related('creator').order_by('date_created'):
        if LibraryItem.objects.filter(source_id=playbook.id).exists():
            continue
        src = os.path.join(base, 'playbook', str(playbook.id))
        if os.path.islink(src) or not os.path.isdir(src):
            continue
        username = playbook.creator.username if playbook.creator else '-'
        item = LibraryItem.objects.create(
            name=unique_name(LibraryItem, 'playbook', playbook.name, username), resource_type='playbook',
            comment=playbook.comment or '', source_workspace_id=playbook.workspace_id, source_id=playbook.id,
            publisher_id=playbook.creator_id, created_by='System', updated_by='System',
            content={'variables': variables_of(Variable, playbook=playbook)},
        )
        dest = os.path.join(base, 'library', str(item.id))
        try:
            shutil.copytree(src, dest, symlinks=False, ignore=lambda d, names: [
                n for n in names if os.path.islink(os.path.join(d, n))
            ])
        except OSError:
            item.delete()


def forwards(apps, schema_editor):
    move_into_personal_workspaces(apps)
    publish_public_templates(apps)


class Migration(migrations.Migration):

    dependencies = [
        ('ops', '0018_library_item'),
        ('users', '0010_case_sensitive_username'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
