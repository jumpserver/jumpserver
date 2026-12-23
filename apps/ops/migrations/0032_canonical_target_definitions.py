"""Store inventory definitions, inline target groups and their revisions in the one
spelling of ops.targets.canonical_definition (groups by name, vars by name), and
rehash the revisions it changes, so drafts saved before compare equal to them."""
from django.db import migrations


def canonicalize(apps, schema_editor):
    from ops.revisions import canonical_targets, content_hash, inventory_definition
    from ops.targets import canonical_definition

    Inventory = apps.get_model('ops', 'Inventory')
    JobTemplate = apps.get_model('ops', 'JobTemplate')
    ResourceRevision = apps.get_model('ops', 'ResourceRevision')

    for inventory in Inventory.objects.all().iterator():
        definition = canonical_definition(inventory.definition or {})
        if definition != inventory.definition:
            Inventory.objects.filter(pk=inventory.pk).update(definition=definition)

    for job in JobTemplate.objects.exclude(target_groups=[], target_vars={}).iterator():
        targets = canonical_targets(job.target_groups, job.target_vars)
        if (targets['groups'], targets['vars']) != (job.target_groups, job.target_vars):
            JobTemplate.objects.filter(pk=job.pk).update(target_groups=targets['groups'], target_vars=targets['vars'])

    for revision in ResourceRevision.objects.filter(resource_type__in=['inventory', 'job_template']).iterator():
        content = dict(revision.content or {})
        if revision.resource_type == 'inventory':
            content.update(canonical_definition(inventory_definition(content)))
        elif content.get('targets'):
            targets = content['targets']
            content['targets'] = canonical_targets(targets.get('groups'), targets.get('vars'))
        else:
            continue
        digest = content_hash(content)
        if content != revision.content or digest != revision.content_hash:
            ResourceRevision.objects.filter(pk=revision.pk).update(content=content, content_hash=digest)


class Migration(migrations.Migration):

    dependencies = [
        ('ops', '0031_inventories'),
    ]

    operations = [
        migrations.RunPython(canonicalize, migrations.RunPython.noop),
    ]
