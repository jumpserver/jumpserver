"""Market items use the resource names of R1 and the content format of revisions.

`adhoc` / `playbook` become `script` / `project`; `content.variables` becomes
`content.parameters`; `content.revision` moves to `source_revision`; project items
list their files.
"""
import os

from django.conf import settings
from django.db import migrations, models

TYPES = {'adhoc': 'script', 'playbook': 'project'}
PARAMETER_FIELDS = ('name', 'var_name', 'type', 'required', 'default_value', 'tips', 'group', 'extra_args')


def file_list(directory):
    files = []
    for root, dirs, names in os.walk(directory):
        dirs.sort()
        for name in sorted(names):
            path = os.path.join(root, name)
            if os.path.isfile(path) and not os.path.islink(path):
                files.append(os.path.relpath(path, directory).replace(os.sep, '/'))
    return files


def forwards(apps, schema_editor):
    LibraryItem = apps.get_model('ops', 'LibraryItem')
    for item in LibraryItem.objects.filter(resource_type__in=list(TYPES)):
        content = dict(item.content or {})
        parameters = [
            {f: v.get(f) for f in PARAMETER_FIELDS if f in v} for v in content.pop('variables', None) or []
        ]
        revision = content.pop('revision', None)
        if item.resource_type == 'adhoc':
            new = {'module': content.get('module') or 'shell', 'args': content.get('args') or '',
                   'parameters': parameters}
        else:
            work_dir = os.path.join(settings.DATA_DIR, 'ops', 'library', str(item.id))
            new = {'parameters': parameters, 'files': file_list(work_dir)}
        item.resource_type = TYPES[item.resource_type]
        item.content = new
        item.source_revision = revision if isinstance(revision, int) else None
        item.save(update_fields=['resource_type', 'content', 'source_revision'])


def backwards(apps, schema_editor):
    LibraryItem = apps.get_model('ops', 'LibraryItem')
    # Job template items did not exist before.
    LibraryItem.objects.filter(resource_type='job_template').delete()
    old = {v: k for k, v in TYPES.items()}
    for item in LibraryItem.objects.filter(resource_type__in=list(old)):
        content = dict(item.content or {})
        variables = content.pop('parameters', None) or []
        content.pop('files', None)
        content.pop('git', None)
        content['variables'] = variables
        if item.source_revision:
            content['revision'] = item.source_revision
        item.resource_type = old[item.resource_type]
        item.content = content
        item.save(update_fields=['resource_type', 'content'])


class Migration(migrations.Migration):

    dependencies = [
        ('ops', '0034_project_git'),
    ]

    operations = [
        migrations.AddField(
            model_name='libraryitem',
            name='source_revision',
            field=models.PositiveIntegerField(blank=True, null=True, verbose_name='Source revision'),
        ),
        migrations.AlterField(
            model_name='libraryitem',
            name='resource_type',
            field=models.CharField(
                choices=[('script', 'Script'), ('project', 'Playbook project'), ('job_template', 'Job template')],
                max_length=16, verbose_name='Resource type',
            ),
        ),
        migrations.RunPython(forwards, backwards),
    ]
