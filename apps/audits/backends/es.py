# -*- coding: utf-8 -*-
#
import uuid

from common.utils.timezone import local_now_display
from common.utils import get_logger
from common.utils.encode import Singleton
from common.plugins.es import ES
from ..const import ActorTypeChoices


logger = get_logger(__file__)


class OperateLogStore(ES, metaclass=Singleton):
    def __init__(self, config):
        properties = {
            "id": {
                "type": "keyword"
            },
            "user": {
                "type": "keyword"
            },
            "actor_type": {
                "type": "keyword"
            },
            "action": {
                "type": "keyword"
            },
            "resource_type": {
                "type": "keyword"
            },
            "org_id": {
                "type": "keyword"
            },
            "datetime": {
                "type": "date",
                "format": "yyyy-MM-dd HH:mm:ss"
            }
        }
        exact_fields = {}
        fuzzy_fields = {}
        match_fields = {
            'id', 'user', 'actor_type', 'action', 'resource_type',
            'resource', 'remote_addr', 'org_id'
        }
        keyword_fields = {
            'id', 'user', 'actor_type', 'action', 'resource_type', 'org_id'
        }
        if not config.get('INDEX'):
            config['INDEX'] = 'jumpserver_operate_log'
        super().__init__(config, properties, keyword_fields, exact_fields, fuzzy_fields, match_fields)
        self.pre_use_check()

    @staticmethod
    def make_data(data):
        op_id = data.get('id', str(uuid.uuid4()))
        datetime_param = data.get('datetime', local_now_display())
        data = {
            'id': op_id, 'user': data['user'],
            'actor_type': data.get('actor_type', ActorTypeChoices.user),
            'action': data['action'],
            'resource_type': data['resource_type'], 'resource': data['resource'],
            'remote_addr': data['remote_addr'], 'datetime': datetime_param,
            'before': data['before'], 'after': data['after'], 'org_id': data['org_id']
        }
        return data

    def get_query_body(self, **kwargs):
        has_single = 'actor_type' in kwargs
        has_multi = 'actor_type__in' in kwargs
        single_val = kwargs.pop('actor_type', None)
        multi_vals = kwargs.pop('actor_type__in', None)
        body = super().get_query_body(**kwargs)
        if not has_single and not has_multi:
            return body

        values = []
        if has_single and single_val is not None:
            values.append(single_val)
        if has_multi and multi_vals is not None:
            values.extend(multi_vals if isinstance(multi_vals, (list, tuple, set)) else [multi_vals])
        if not values:
            return body

        mapping = self.es.indices.get_mapping(index=self.index)
        props = (
            mapping
            .get(self.index, {})
            .get('mappings', {})
            .get('properties', {})
        )
        field = 'actor_type' if self.is_keyword(props, 'actor_type') else 'actor_type.keyword'
        match_clause = (
            {'term': {field: values[0]}}
            if len(values) == 1
            else {'terms': {field: values}}
        )
        if ActorTypeChoices.user in values:
            # Historical documents without actor_type represent regular users.
            actor_filter = {
                'bool': {
                    'should': [
                        match_clause,
                        {'bool': {'must_not': [{'exists': {'field': 'actor_type'}}]}},
                    ],
                    'minimum_should_match': 1,
                }
            }
        else:
            actor_filter = match_clause
        body['query']['bool']['filter'].append(actor_filter)
        return body

    def save(self, **kwargs):
        log_id = kwargs.get('id', '')
        before = kwargs.get('before') or {}
        after = kwargs.get('after') or {}

        # Most audit events are new records. Skip a remote lookup when there is
        # no caller-supplied ID and index the event directly.
        op_log = self.get({'id': log_id}) if log_id else None
        if op_log is not None:
            data = {'doc': {}}
            raw_after = op_log.get('after') or {}
            raw_before = op_log.get('before') or {}
            raw_before.update(before)
            raw_after.update(after)
            data['doc']['before'] = raw_before
            data['doc']['after'] = raw_after
            self.es.update(
                index=self.index, doc_type=self.doc_type,
                id=op_log.get('es_id'), body=data, refresh=True
            )
        else:
            data = self.make_data(kwargs)
            self.es.index(
                index=self.index, doc_type=self.doc_type, body=data,
                refresh=True
            )
