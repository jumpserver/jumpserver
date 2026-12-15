from collections import defaultdict
from itertools import batched

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models import F, OuterRef, Subquery


ROOT_ID = '00000000-0000-0000-0000-000000000000'
DEFAULT_CREATORS = ('System', 'Legacy workflow import')


def mark_inherited_names(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    db = schema_editor.connection.alias
    workflows = apps.get_model('tickets', 'Workflow')._base_manager.using(db).filter(is_system=False)
    versions = apps.get_model('tickets', 'WorkflowVersion')._base_manager.using(db).filter(published_at__isnull=False)
    nodes = apps.get_model('tickets', 'WorkflowNode')._base_manager.using(db)
    edges = apps.get_model('tickets', 'WorkflowEdge')._base_manager.using(db)

    # The old edit path published an exact copy as local version 1 before applying edits.
    # Compare with the global version published at that time, even if either has since changed.
    defaults = workflows.filter(org_id=ROOT_ID, created_by__in=DEFAULT_CREATORS)
    for pk, kind, name, notes in defaults.values_list('pk', 'type', 'name', 'migration_notes'):
        local = workflows.filter(type=kind, name=name, legacy_flow_id__isnull=True, migration_notes=notes)
        local = local.exclude(org_id=ROOT_ID).exclude(created_by__in=DEFAULT_CREATORS)
        source = versions.filter(workflow_id=pk, published_at__lte=OuterRef('workflow__date_created'))
        copies = versions.filter(workflow_id__in=local.values('pk'), number=1, created_by=F('workflow__created_by'))
        copies = copies.annotate(source_id=Subquery(source.order_by('-number').values('pk')[:1]))
        pairs = copies.values_list('workflow_id', 'pk', 'source_id')
        for batch in batched(pairs.iterator(), 200):
            ids = {version for _, first, original in batch if original for version in (first, original)}
            if not ids:
                continue
            # Node and edge primary keys change when copied. Compare by stable node keys.
            graphs = defaultdict(dict)
            for version, key, *data in nodes.filter(version_id__in=ids).values_list(
                'version_id', 'key', 'type', 'name', 'config', 'position_x', 'position_y',
            ):
                graphs[version][key] = data
            for version, start, end, *data in edges.filter(version_id__in=ids).values_list(
                'version_id', 'source__key', 'target__key', 'condition', 'priority',
            ):
                graphs[version][start, end] = data
            matches = [
                workflow for workflow, first, original in batch
                if original in graphs and graphs[original] == graphs[first]
            ]
            local.filter(pk__in=matches).update(migration_notes={**notes, 'inherited_name': name})


def unmark_inherited_names(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    workflows = apps.get_model('tickets', 'Workflow')._base_manager.using(schema_editor.connection.alias)
    marked = workflows.filter(migration_notes__has_key='inherited_name')
    for pk, notes in marked.values_list('pk', 'migration_notes').iterator():
        notes.pop('inherited_name')
        workflows.filter(pk=pk).update(migration_notes=notes)


class Migration(migrations.Migration):
    dependencies = [('tickets', '0014_workflow_archived')]
    operations = [migrations.RunPython(mark_inherited_names, unmark_inherited_names)]
