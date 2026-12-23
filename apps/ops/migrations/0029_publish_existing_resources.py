"""Publish revision 1 of every script, project and job template from its current
content, so runs keep doing what they did before revisions existed."""
import logging
import os
import shutil

from django.conf import settings
from django.db import migrations

logger = logging.getLogger(__name__)


def publish_existing(apps, schema_editor):
    from ops.revisions import (
        RevisionError, content_hash, job_template_content, project_content, script_content,
        snapshot_project_files,
    )
    from ops.models.revision import project_revision_dir

    Script = apps.get_model('ops', 'Script')
    Project = apps.get_model('ops', 'Project')
    JobTemplate = apps.get_model('ops', 'JobTemplate')
    Variable = apps.get_model('ops', 'Variable')
    ResourceRevision = apps.get_model('ops', 'ResourceRevision')

    def create(model, obj, resource_type, content, stats=None):
        revision = ResourceRevision.objects.create(
            resource_type=resource_type, resource_id=obj.pk, version=1, content=content,
            content_hash=content_hash(content), changelog='Initial revision', file_stats=stats or {},
            creator_id=obj.creator_id, created_by='System', updated_by='System',
        )
        model.objects.filter(pk=obj.pk).update(latest_revision=revision)

    for script in Script.objects.filter(latest_revision__isnull=True).iterator():
        variables = Variable.objects.filter(script_id=script.pk)
        create(Script, script, 'script', script_content(script, variables))

    for project in Project.objects.filter(latest_revision__isnull=True).iterator():
        variables = Variable.objects.filter(project_id=project.pk)
        work_dir = os.path.join(settings.DATA_DIR, 'ops', 'playbook', str(project.pk))
        try:
            content, stats = project_content(project, variables, work_dir)
            dest = project_revision_dir(project.pk, 1)
            if os.path.isdir(dest) and not os.path.islink(dest):
                shutil.rmtree(dest)
            snapshot_project_files(work_dir, dest, content['files'])
        except (RevisionError, OSError) as e:
            logger.warning('Project %s was not published: %s', project.pk, e)
            continue
        create(Project, project, 'project', content, stats)

    # Quick commands and file transfers run what they were created with.
    templates = JobTemplate.objects.filter(latest_revision__isnull=True, instant=False) \
        .exclude(type='upload_file').prefetch_related('assets', 'nodes')
    for job in templates.iterator(chunk_size=200):
        variables = Variable.objects.filter(job_template_id=job.pk)
        create(JobTemplate, job, 'job_template', job_template_content(job, variables))


def unpublish(apps, schema_editor):
    directory = os.path.join(settings.DATA_DIR, 'ops', 'projects')
    if os.path.isdir(directory) and not os.path.islink(directory):
        shutil.rmtree(directory)


class Migration(migrations.Migration):
    dependencies = [
        ('ops', '0028_resource_revisions'),
    ]

    operations = [
        migrations.RunPython(publish_existing, unpublish),
    ]
