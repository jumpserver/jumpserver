"""Bounded label edits and resource membership queries."""
from itertools import batched
from typing import TypedDict

from django.contrib.contenttypes.models import ContentType
from django.db import connections, transaction
from django.db.models import BigIntegerField, CharField, Exists, IntegerField, OuterRef, Q, QuerySet, UUIDField, Value
from django.db.models.functions import Cast, Coalesce, Concat, Replace
from django.utils import translation
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import get_object_or_404

from audits.const import ActionChoices
from audits.handler import create_or_update_operate_log
from common.const.signals import OP_LOG_SKIP_SIGNAL
from common.signals import label_bindings_changed
from orgs.utils import current_org
from .models import Label, LabeledResource


class Selection(TypedDict):
    include: list[str]
    exclude: list[str]


def resource_id(rows: QuerySet, field: str | OuterRef = 'res_id') -> Cast | Replace:
    """Compare the text stored on a binding to a resource's indexed primary key."""
    if isinstance(rows.model._meta.pk, IntegerField):
        return Cast(field, BigIntegerField())
    if connections[rows.db].features.has_native_uuid_field:
        return Cast(field, UUIDField())
    return Replace(field, Value('-'), Value(''))


def bound_condition(rows: QuerySet, bindings: QuerySet[LabeledResource]) -> Q:
    # Keep this as a boolean subplan on PostgreSQL. It can hash the matches
    # or probe the binding index, even after imports with stale statistics.
    # A large NOT IN can instead rescan the entire set for every resource.
    if connections[rows.db].features.has_native_uuid_field:
        key = Cast(OuterRef('pk'), CharField(max_length=36))
        return Q(Coalesce(Exists(bindings.filter(res_id=key)), Value(False)))
    ids = bindings.order_by().annotate(_resource=resource_id(rows)).values('_resource')
    return Q(pk__in=ids)


def visible_bindings(bindings: QuerySet[LabeledResource], rows: QuerySet) -> QuerySet[LabeledResource]:
    if connections[rows.db].features.has_native_uuid_field:
        key = resource_id(rows, OuterRef('res_id'))
        return bindings.filter(Coalesce(Exists(rows.filter(pk=key)), Value(False)))
    return bindings.alias(_resource=resource_id(rows)).filter(_resource__in=rows.order_by().values('pk'))


def search_resources(rows: QuerySet, keyword: str) -> QuerySet:
    """Match the same display text as the editor, including its unsaved rows."""
    model = rows.model._meta.label_lower
    if model == 'accounts.account':
        rows = rows.select_related('asset')
    if not keyword:
        return rows
    if model == 'assets.asset':
        detail = 'address'
    elif model in ('users.user', 'accounts.accounttemplate'):
        detail = 'username'
    elif model == 'accounts.account':
        detail = Coalesce('asset__name', Value('Dynamic'))
    else:
        return rows.filter(name__icontains=keyword)
    display = Concat('name', Value('('), detail, Value(')'), output_field=CharField())
    return rows.alias(_display=display).filter(_display__icontains=keyword)


def _audit_changes(label: Label, kind: ContentType, removed: list[str], added: list[str]) -> None:
    # The database audit store replaces diffs longer than 2048 characters
    # with a warning. Keep all IDs and use bounded, readable before/after rows.
    previous = set(removed)
    with translation.override('en'):
        field = str(kind.name)
        for keys in batched(removed + added, 50):
            old = [key for key in keys if key in previous]
            new = [key for key in keys if key not in previous]
            create_or_update_operate_log(
                ActionChoices.update, Label._meta.verbose_name, resource=label, org_id=label.org_id,
                before={field: {'name': 'resource_ids', 'value': old}},
                after={field: {'name': 'resource_ids', 'value': new}},
            )


@transaction.atomic
def apply_selection(label_id: str, kind: ContentType, selection: Selection, *, can_assign: bool) -> int:
    """Change only the requested IDs, inside the same per-label lock as PUT."""
    include, exclude = selection['include'], selection['exclude']
    if current_org.is_root() or (include and not can_assign):
        raise PermissionDenied()
    label = get_object_or_404(Label.objects.select_for_update(), pk=label_id)
    bindings = LabeledResource.objects.filter(label=label, res_type=kind)
    existing = set(
        bindings.select_for_update().filter(res_id__in=include + exclude).values_list('res_id', flat=True)
    )
    removed = [key for key in exclude if key in existing]
    added = [key for key in include if key not in existing]
    if removed:
        # Audit the delta below instead of resolving each generic relation
        # again from the pre/post-delete handlers.
        bindings.filter(res_id__in=removed).annotate(**{OP_LOG_SKIP_SIGNAL: Value(True)}).delete()
    if added:
        # The unique constraint keeps concurrent additions and their original
        # binding IDs intact, including bindings created by cloud sync.
        additions = [
            LabeledResource(label=label, res_type=kind, res_id=key, org_id=label.org_id)
            for key in added
        ]
        LabeledResource.objects.bulk_create(additions, ignore_conflicts=True)
    if removed or added:
        _audit_changes(label, kind, removed, added)
        label_bindings_changed.send(sender=kind.model_class(), instance=label)
    return bindings.count()
