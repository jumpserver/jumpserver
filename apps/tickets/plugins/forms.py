"""Editable form parameters. Full business validation runs on ticket submission."""
from copy import deepcopy
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.module_loading import import_string
from django.utils.translation import gettext
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from orgs.utils import tmp_to_org
from tickets.workflow.approvers import available_users
from tickets.workflow.definition import json_snapshot
from tickets.workflow.resources import application_assets
from . import get_ticket_plugin
from .apply_asset.reapply import prefill_asset_resources
from .reapply import prefill_request


def _form_fields(plugin):
    if plugin.type == 'apply_asset':
        # The adjustment serializer accepts IDs without resolving required relations.
        fields = dict(plugin.get_resource_serializer().fields)
        application = import_string(plugin.apply_serializer)().fields
        fields.update({name: application[name] for name in ('apply_users', 'apply_protocols', 'resource_description')})
        return fields
    return {name: field for name, field in plugin.get_request_serializer().fields.items()
            if not field.read_only and name != 'files'}


def _freeze_nodes(data, request, org_id, asset_field):
    from assets.models import Node
    from tickets.api.perms import ApplyNodesViewSet

    # Save concrete IDs so that adding a server to a node cannot enlarge a saved request.
    view = ApplyNodesViewSet()
    view.request = request
    node_ids = set(data.pop('apply_nodes'))
    nodes = list(view.get_queryset().filter(org_id=org_id, pk__in=node_ids))
    if len(nodes) != len(node_ids):
        raise ValidationError({'apply_nodes': gettext('Select nodes available for application in this organization.')})
    members = Node.get_nodes_all_assets(*nodes)
    assets = application_assets(request, org_id).filter(pk__in=members.values('pk'), is_active=True)
    ids = assets.order_by('id').values_list('pk', flat=True)[:asset_field.max_length + 1]
    selected = list(dict.fromkeys([*data.get('apply_assets', []), *map(str, ids)]))
    try:
        asset_field.run_validation(selected)
    except ValidationError as exc:
        raise ValidationError({'apply_assets': exc.detail}) from exc
    data['apply_assets'] = selected


def _validate_selected_resources(plugin, data, request, org_id):
    """Check access to supplied IDs without requiring a complete application."""
    if plugin.type == 'apply_asset':
        users = data.get('apply_users')
        if users and users != [str(request.user.pk)] and (
            'tickets.apply_assetforothers' not in request.user.get_all_permissions()
            or not available_users(org_id).filter(pk=users[0]).exists()
        ):
            raise ValidationError({'apply_users': gettext('Select one active organization member.')})
        key, ids = 'apply_assets', data.get('apply_assets', [])
    else:
        if data.get('session'):
            serializer = plugin.get_request_serializer(context={'request': request, 'org_id': org_id})
            try:
                serializer.validate_session(data['session'])
            except ValidationError as exc:
                raise ValidationError({'session': exc.detail}) from exc
        key, ids = 'asset', [data['asset']] if data.get('asset') else []
    if ids and application_assets(request, org_id).filter(pk__in=ids, is_active=True).count() != len(set(ids)):
        raise ValidationError({key: gettext('Select active assets currently available for application.')})


def _clean_parameters(plugin, kind, data, request, org_id):
    if not isinstance(data, dict):
        raise ValidationError(gettext('Request parameters must be an object.'))
    fields = _form_fields(plugin)
    if data.keys() - fields.keys() - {'files'}:
        raise ValidationError(gettext('Unknown request parameters.'))
    result = {}
    for name, field in fields.items():
        value = data.get(name)
        if value is None or value == '':
            if name in data and field.allow_null:
                result[name] = None
            continue
        if value == [] and isinstance(field, serializers.ListField):
            result[name] = []
            continue
        try:
            if name == 'apply_actions':
                value = serializers.ListField(child=serializers.CharField()).run_validation(value)
            value = field.run_validation(value)
        except ValidationError as exc:
            raise ValidationError({name: exc.detail}) from exc
        if name == 'apply_actions':
            result[name] = [item['value'] for item in field.to_representation(value)]
        elif isinstance(field, serializers.DateTimeField):
            result[name] = value.isoformat()
        else:
            result[name] = field.to_representation(value)
    _validate_selected_resources(plugin, result, request, org_id)
    if plugin.type == 'apply_asset':
        if result.get('apply_nodes'):
            _freeze_nodes(result, request, org_id, fields['apply_assets'])
        if kind == 'template':
            start = result.pop('apply_date_start', None)
            end = result.pop('apply_date_expired', None)
            if start and end:
                duration = parse_datetime(end) - parse_datetime(start)
                if duration <= timedelta(0):
                    raise ValidationError({'apply_date_expired': gettext(
                        'The expiration date should be greater than the start date')})
                result['duration'] = duration.total_seconds()
    return result


def clean_form_data(plugin, kind, data, request, org_id):
    try:
        with tmp_to_org(org_id):
            return json_snapshot(_clean_parameters(plugin, kind, json_snapshot(data), request, org_id))
    except ValidationError as exc:
        raise ValidationError({'request_data': exc.detail}) from exc


def prefill_form(form, request):
    plugin = get_ticket_plugin(form.type)
    original = plugin.upgrade_form_data(deepcopy(form.request_data), form.schema_version)
    with tmp_to_org(form.org_id):
        if plugin.type != 'apply_asset':
            return prefill_request(plugin, original, request, form.org_id)
        data = {name: original[name] for name in _form_fields(plugin) if name in original}
        warnings = {}
        resources, assets, users = prefill_asset_resources(
            request, form.org_id, data.get('apply_assets', []), data.get('apply_accounts', []),
            data.get('apply_users', []), warnings, saved_form=True,
        )
        now = timezone.now()
        if form.kind == 'template' and original.get('duration'):
            try:
                end = now + timedelta(seconds=original['duration'])
            except OverflowError:
                warnings['dates'] = True
            else:
                data.update(apply_date_start=now.isoformat(), apply_date_expired=end.isoformat())
        if data.get('apply_date_expired'):
            remaining = (parse_datetime(data['apply_date_expired']) - now).total_seconds()
            if remaining <= (data.get('apply_expire_soon_notice_minutes') or 0) * 60:
                warnings['dates'] = True
        return {'request_data': {**data, **resources}, 'warnings': warnings, 'assets': assets, 'users': users}
