"""Move legacy resources into personal workspaces and publish their initial revisions."""
import logging
import os
from typing import Any

from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

logger = logging.getLogger(__name__)


def assign_workspaces(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    spaces = apps.get_model('workspaces', 'Workspace').objects.using(alias)
    users = apps.get_model('users', 'User').objects.using(alias)
    resources = [
        apps.get_model('ops', model).objects.using(alias).filter(workspace__isnull=True, creator__isnull=False)
        for model in ('JobTemplate', 'Script', 'Project')
    ]
    creators = set()
    for rows in resources:
        creators.update(rows.order_by().values_list('creator_id', flat=True).distinct())
    personal = spaces.filter(type='personal', user_id__isnull=False)
    missing = users.filter(pk__in=creators).exclude(pk__in=personal.values('user_id'))
    spaces.bulk_create([
        spaces.model(type='personal', user_id=pk, name=username, org_id='', created_by='System', updated_by='System')
        for pk, username in missing.values_list('pk', 'username')
    ], batch_size=500)
    for rows in resources:
        workspace = personal.filter(user_id=models.OuterRef('creator_id')).values('pk')
        rows.update(workspace_id=models.Subquery(workspace))


def backfill_workspace(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    jobs = apps.get_model('ops', 'JobTemplate').objects.using(alias)
    executions = apps.get_model('ops', 'JobExecution').objects.using(alias)
    workspace = jobs.filter(pk=models.OuterRef('job_template_id')).values('workspace_id')
    executions.filter(job_template_id__isnull=False).update(workspace_id=models.Subquery(workspace))


def publish_template(apps: Apps, alias: str, resource: Any, revision: Any) -> None:
    """Copy a formerly public template directly into the current market format."""
    from ops.models.revision import project_revision_dir
    from ops.revisions import snapshot_project_files

    items = apps.get_model('ops', 'LibraryItem').objects.using(alias)
    kind = revision.resource_type
    names = items.filter(resource_type=kind)
    if names.filter(source_id=resource.pk).exists():
        return
    # Names used to be unique per creator, but the market is shared.
    base = (resource.name or kind)[:128]
    name = base
    username = resource.creator.username if resource.creator_id else '-'
    number = 1
    while names.filter(name=name).exists():
        suffix = f' ({username[:100]})' if number == 1 else f' ({username[:100]} {number})'
        name = base[:128 - len(suffix)] + suffix
        number += 1

    source = revision.content
    content = {'parameters': source['parameters']}
    if kind == 'script':
        content.update(module=source['module'] or 'shell', args=source['args'])
    else:
        content['files'] = sorted(source['files'])
    item = items.create(
        resource_type=kind, name=name, comment=resource.comment or '', content=content,
        source_workspace_id=resource.workspace_id, source_id=resource.pk, source_revision=revision.version,
        publisher_id=resource.creator_id, created_by='System', updated_by='System',
    )
    if kind == 'project':
        snapshot_project_files(
            project_revision_dir(resource.pk, revision.version),
            os.path.join(settings.DATA_DIR, 'ops', 'library', str(item.pk)), source['files'],
        )


def publish_existing(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    from ops.models.revision import project_revision_dir
    from ops.revisions import (
        RevisionError, content_hash, job_template_content, project_content, script_content, snapshot_project_files,
    )

    alias = schema_editor.connection.alias
    variables = apps.get_model('ops', 'Variable').objects.using(alias)
    revisions = apps.get_model('ops', 'ResourceRevision').objects.using(alias)

    def publish(obj: Any, kind: str, content: dict, stats: dict | None = None) -> None:
        revision = revisions.create(
            resource_type=kind, resource_id=obj.pk, version=1, content=content,
            content_hash=content_hash(content), changelog='Initial revision', file_stats=stats or {},
            creator_id=obj.creator_id, created_by='System', updated_by='System',
        )
        obj.__class__.objects.using(alias).filter(pk=obj.pk).update(latest_revision_id=revision.pk)

    scripts = apps.get_model('ops', 'Script').objects.using(alias).filter(latest_revision__isnull=True)
    for script in scripts.iterator():
        content = script_content(script, variables.filter(script_id=script.pk))
        publish(script, 'script', content)

    projects = apps.get_model('ops', 'Project').objects.using(alias).filter(latest_revision__isnull=True)
    for project in projects.iterator():
        work_dir = os.path.join(settings.DATA_DIR, 'ops', 'playbook', str(project.pk))
        try:
            content, stats = project_content(project, variables.filter(project_id=project.pk), work_dir)
            dest = project_revision_dir(project.pk, 1)
            if os.path.isdir(dest) and not os.path.islink(dest):
                # A failed transaction may have already written the same snapshot.
                existing, _ = project_content(project, [], dest)
                if existing['files'] != content['files']:
                    raise RevisionError('The existing project snapshot differs from the draft')
            else:
                snapshot_project_files(work_dir, dest, content['files'])
        except (RevisionError, OSError) as exc:
            logger.warning('Project %s was not published: %s', project.pk, exc)
            continue
        publish(project, 'project', content, stats)

    # Quick commands and file transfers do not have published revisions.
    jobs = apps.get_model('ops', 'JobTemplate').objects.using(alias).filter(latest_revision__isnull=True, instant=False)
    jobs = jobs.exclude(type='upload_file').prefetch_related('assets', 'nodes')
    for job in jobs.iterator(chunk_size=200):
        publish(job, 'job_template', job_template_content(job, variables.filter(job_template_id=job.pk)))


def publish_public_templates(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    for model in ('Script', 'Project'):
        public = apps.get_model('ops', model).objects.using(alias).filter(scope='public', latest_revision__isnull=False)
        for obj in public.select_related('creator', 'latest_revision').order_by('date_created', 'pk').iterator():
            if model == 'Project' and not os.path.isdir(os.path.join(settings.DATA_DIR, 'ops', 'playbook', str(obj.pk))):
                continue
            publish_template(apps, alias, obj, obj.latest_revision)


def restore_legacy_fields(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    items = apps.get_model('ops', 'LibraryItem').objects.using(alias)
    for model in ('Script', 'Project'):
        public = items.filter(resource_type=model.lower(), source_id__isnull=False).values('source_id')
        apps.get_model('ops', model).objects.using(alias).exclude(pk__in=public).update(scope='private')
    apps.get_model('ops', 'Project').objects.using(alias).filter(source_type='git').update(create_method='vcs')


class Migration(migrations.Migration):
    dependencies = [('ops', '0014_workspace_resources')]

    operations = [
        migrations.RunPython(assign_workspaces, migrations.RunPython.noop),
        migrations.RunPython(backfill_workspace, migrations.RunPython.noop),
        migrations.RunPython(publish_existing, migrations.RunPython.noop),
        migrations.RunPython(publish_public_templates, restore_legacy_fields),
    ]
