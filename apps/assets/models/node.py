# -*- coding: utf-8 -*-
#
import re
import sys
import threading
import time
import uuid
from collections import defaultdict, OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, ClassVar
from weakref import WeakValueDictionary

from django.core.cache import cache
from django.db import models, transaction
from django.db.models import (
    Count, Exists, F, IntegerField, Manager, OuterRef, Q, Subquery, Value,
)
from django.db.models.functions import Coalesce, Concat
from django.db.transaction import atomic
from django.utils.translation import gettext_lazy as _, gettext

from common.utils import get_logger, timeit
from common.utils.lock import DistributedLock
from orgs.mixins.models import OrgManager, JMSOrgBaseModel
from orgs.models import Organization
from orgs.utils import get_current_org, tmp_to_org, tmp_to_root_org

__all__ = ['Node', 'FamilyMixin', 'compute_parent_key', 'NodeQuerySet']
logger = get_logger(__name__)


def compute_parent_key(key):
    try:
        return key[:key.rindex(':')]
    except ValueError:
        return ''


class NodeQuerySet(models.QuerySet):
    def with_has_children(self, include_assets=False):
        children = self.model._base_manager.filter(
            parent_key=OuterRef('key')
        )
        has_children = Exists(children)
        if include_assets:
            from .asset import Asset

            direct_assets = Asset.nodes.through.objects.filter(
                node_id=OuterRef('pk')
            )
            has_children |= Exists(direct_assets)
        return self.annotate(has_children=has_children)

    def with_realtime_assets_amount(self, include_descendants=True):
        """Count distinct direct or subtree assets from current M2M relations.

        The correlated subquery keeps this as one SQL query for a node list and
        avoids relying on the materialized ``Node.assets_amount`` field.
        """
        from .asset import Asset

        relations = Asset.nodes.through.objects.order_by()
        if include_descendants:
            relations = relations.filter(
                Q(node__key=OuterRef('key')) |
                Q(node__key__startswith=Concat(OuterRef('key'), Value(':')))
            ).annotate(group=Value(1)).values('group')
        else:
            relations = relations.filter(
                node_id=OuterRef('pk')
            ).values('node_id')
        relations = relations.annotate(
            amount=Count('asset_id', distinct=True)
        ).values('amount')
        return self.annotate(
            assets_amount_realtime=Coalesce(
                Subquery(relations, output_field=IntegerField()),
                Value(0),
            )
        )


class FamilyMixin:
    __parents = None
    __children = None
    __all_children = None
    is_node = True
    child_mark: int
    if TYPE_CHECKING:
        key: str
        pk: Any
        _state: Any
        _base_manager: ClassVar[Manager["Node"]]

        def save(self, *args: Any, **kwargs: Any) -> None: ...

    @staticmethod
    def clean_children_keys(nodes_keys):
        sort_key = lambda k: [int(i) for i in k.split(':')]
        nodes_keys = sorted(list(nodes_keys), key=sort_key)

        nodes_keys_clean = []
        base_key = ''
        for key in nodes_keys:
            if key.startswith(base_key + ':'):
                continue
            nodes_keys_clean.append(key)
            base_key = key
        return nodes_keys_clean

    @classmethod
    def get_node_all_children_key_pattern(cls, key, with_self=True):
        pattern = r'^{0}:'.format(key)
        if with_self:
            pattern += r'|^{0}$'.format(key)
        return pattern

    @classmethod
    def get_nodes_children_key_pattern(cls, nodes, with_self=True):
        keys = [i.key for i in nodes]
        keys = cls.clean_children_keys(keys)
        patterns = [cls.get_node_all_children_key_pattern(key) for key in keys]
        patterns = '|'.join(patterns)
        return patterns

    @classmethod
    def get_nodes_all_children(cls, nodes, with_self=True):
        pattern = cls.get_nodes_children_key_pattern(nodes, with_self=with_self)
        if not pattern:
            # 如果 pattern = ''
            # key__iregex 报错 (1139, "Got error 'empty (sub)expression' from regexp")
            return cls.objects.none()
        return Node.objects.filter(key__iregex=pattern)

    @classmethod
    def get_node_children_key_pattern(cls, key, with_self=True):
        pattern = r'^{0}:[0-9]+$'.format(key)
        if with_self:
            pattern += r'|^{0}$'.format(key)
        return pattern

    def get_children_key_pattern(self, with_self=False):
        return self.get_node_children_key_pattern(self.key, with_self=with_self)

    def get_all_children_pattern(self, with_self=False):
        return self.get_node_all_children_key_pattern(self.key, with_self=with_self)

    def is_children(self, other):
        children_pattern = other.get_children_key_pattern(with_self=False)
        return re.match(children_pattern, self.key)
    
    def is_descendant(self, other):
        all_children_pattern = other.get_all_children_pattern(with_self=False)
        return re.match(all_children_pattern, self.key)

    def get_children(self, with_self=False):
        q = Q(parent_key=self.key)
        if with_self:
            q |= Q(key=self.key)
        return Node.objects.filter(q)

    def get_all_children(self, with_self=False):
        q = Q(key__istartswith=f'{self.key}:')
        if with_self:
            q |= Q(key=self.key)
        return Node.objects.filter(q)

    @classmethod
    def get_ancestor_queryset(cls, queryset, with_self=True):
        parent_keys = set()
        for i in queryset:
            parent_keys.update(set(i.get_ancestor_keys(with_self=with_self)))
        queryset = queryset.model.objects.filter(key__in=list(parent_keys)).distinct()
        return queryset

    @property
    def children(self):
        return self.get_children(with_self=False)

    @property
    def all_children(self):
        return self.get_all_children(with_self=False)

    def create_child(self, value=None, _id=None):
        with atomic(savepoint=False):
            child_key = self.get_next_child_key()
            if value is None:
                value = child_key
            child = self.__class__.objects.create(
                id=_id, key=child_key, value=value
            )
            return child

    def get_or_create_child(self, value, _id=None):
        """
        :return: Node, bool (created)
        """
        children = self.get_children()
        exist = children.filter(value=value).exists()
        if exist:
            child = children.filter(value=value).first()
            created = False
        else:
            child = self.create_child(value, _id)
            created = True
        return child, created

    def get_valid_child_mark(self):
        key = "{}:{}".format(self.key, self.child_mark)
        if not self.__class__.objects.filter(key=key).exists():
            return self.child_mark
        children_keys = self.get_children().values_list('key', flat=True)
        children_keys_last = [key.split(':')[-1] for key in children_keys]
        children_keys_last = [int(k) for k in children_keys_last if k.strip().isdigit()]
        max_key_last = max(children_keys_last) if children_keys_last else 1
        return max_key_last + 1

    def get_next_child_key(self) -> str:
        # child_mark only reserves the next key. Saving the whole node from
        # here also rewrote every descendant path, which is quadratic in the
        # number of siblings.
        child_mark = self.get_valid_child_mark()
        key = f'{self.key}:{child_mark}'
        self.child_mark = child_mark + 1
        updated = 0
        if self.pk is not None:
            updated = (
                type(self)._base_manager.using(self._state.db)
                .filter(pk=self.pk)
                .update(child_mark=self.child_mark)
            )
        if not updated:
            self.save()
        return key

    def get_next_child_preset_name(self):
        name = gettext("New node")
        values = [
            child.value[child.value.rfind(' '):]
            for child in self.get_children()
            if child.value.startswith(name)
        ]
        values = [int(value) for value in values if value.strip().isdigit()]
        count = max(values) + 1 if values else 1
        return '{} {}'.format(name, count)

    # Parents
    @classmethod
    def get_node_ancestor_keys(cls, key, with_self=False):
        parent_keys = []
        key_list = key.split(":")
        if not with_self:
            key_list.pop()
        for i in range(len(key_list)):
            parent_keys.append(":".join(key_list))
            key_list.pop()
        return parent_keys

    def get_ancestor_keys(self, with_self=False):
        return self.get_node_ancestor_keys(self.key, with_self=with_self)

    @property
    def ancestors(self):
        return self.get_ancestors(with_self=False)

    def get_ancestors(self, with_self=False):
        ancestor_keys = self.get_ancestor_keys(with_self=with_self)
        return self.__class__.objects.filter(key__in=ancestor_keys)

    def compute_parent_key(self):
        return compute_parent_key(self.key)

    def is_parent(self, other):
        return other.is_children(self)

    def is_ancestor(self, other):
        return other.is_descendant(self)

    @property
    def parent(self):
        if self.is_org_root():
            return self
        parent_key = self.parent_key
        return Node.objects.get(key=parent_key)

    @parent.setter
    def parent(self, parent):
        if not self.is_node:
            self.key = parent.key + ':fake'
            return
        children = self.get_all_children()
        old_key = self.key
        with transaction.atomic():
            self.key = parent.get_next_child_key()
            self.save()
            for child in children:
                child.key = child.key.replace(old_key, self.key, 1)
                child.save()

    def get_siblings(self, with_self: bool = False) -> models.QuerySet['Node']:
        key = ':'.join(self.key.split(':')[:-1])
        pattern = r'^{}:[0-9]+$'.format(key)
        sibling = Node.objects.filter(
            key__iregex=pattern.format(self.key)
        )
        if not with_self:
            sibling = sibling.exclude(key=self.key)
        return sibling

    @classmethod
    def create_node_by_full_value(cls, full_value):
        if not full_value:
            return []
        nodes_family = full_value.split('/')
        nodes_family = [v for v in nodes_family if v]
        org_root = cls.org_root()
        if nodes_family[0] == org_root.value:
            nodes_family = nodes_family[1:]
        return cls.create_nodes_recurse(nodes_family, org_root)

    @classmethod
    def create_nodes_recurse(cls, values, parent=None):
        values = [v for v in values if v]
        if not values:
            return None
        if parent is None:
            parent = cls.org_root()
        value = values[0]
        child, created = parent.get_or_create_child(value=value)
        if len(values) == 1:
            return child
        return cls.create_nodes_recurse(values[1:], child)

    def get_family(self):
        ancestors = self.get_ancestors()
        children = self.get_all_children()
        return [*tuple(ancestors), self, *tuple(children)]


class NodeAllAssetsMappingMixin:
    # { org_id: { node_key: [ asset1_id, asset2_id ] } }
    orgid_nodekey_assetsid_mapping = OrderedDict()
    locks_for_get_mapping_from_cache = WeakValueDictionary()
    _mapping_cache_lock = threading.RLock()
    _mapping_cache_metadata = {}
    # Redis remains the shared source; large organizations are not duplicated
    # indefinitely in every Web/worker/beat process.
    _mapping_cache_max_bytes = 8 * 1024 * 1024
    _mapping_cache_max_orgs = 32
    _mapping_cache_ttl = 60

    @classmethod
    def get_lock(cls, org_id):
        with cls._mapping_cache_lock:
            org_id = str(org_id)
            lock = cls.locks_for_get_mapping_from_cache.get(org_id)
            if lock is None:
                lock = threading.Lock()
                cls.locks_for_get_mapping_from_cache[org_id] = lock
            return lock

    @classmethod
    def get_node_all_asset_ids_mapping(cls, org_id):
        _mapping = cls.get_node_all_asset_ids_mapping_from_memory(org_id)
        if _mapping:
            return _mapping

        with cls.get_lock(org_id):
            _mapping = cls.get_node_all_asset_ids_mapping_from_cache_or_generate_to_cache(org_id)
            cls.set_node_all_asset_ids_mapping_to_memory(org_id, mapping=_mapping)
        return _mapping

    # from memory
    @classmethod
    def get_node_all_asset_ids_mapping_from_memory(cls, org_id):
        org_id = str(org_id)
        with cls._mapping_cache_lock:
            cls._expire_old_memory_mappings()
            mapping = cls.orgid_nodekey_assetsid_mapping.get(org_id)
            if mapping is None:
                return {}
            cls.orgid_nodekey_assetsid_mapping.move_to_end(org_id)
            return mapping

    @classmethod
    def set_node_all_asset_ids_mapping_to_memory(cls, org_id, mapping):
        # Conservatively count repeated references too. Stop as soon as this
        # entry exceeds the budget rather than allocating a recursive seen set.
        size = sys.getsizeof(mapping)
        for key, values in mapping.items():
            size += sys.getsizeof(key) + sys.getsizeof(values)
            if size > cls._mapping_cache_max_bytes:
                break
            for value in values:
                size += sys.getsizeof(value)
                if size > cls._mapping_cache_max_bytes:
                    break
            if size > cls._mapping_cache_max_bytes:
                break
        with cls._mapping_cache_lock:
            cls.expire_node_all_asset_ids_memory_mapping(org_id)
            cls._expire_old_memory_mappings()
            if size > cls._mapping_cache_max_bytes:
                return
            total = sum(meta[1] for meta in cls._mapping_cache_metadata.values())
            while cls.orgid_nodekey_assetsid_mapping and (
                total + size > cls._mapping_cache_max_bytes
                or len(cls.orgid_nodekey_assetsid_mapping) >= cls._mapping_cache_max_orgs
            ):
                oldest = next(iter(cls.orgid_nodekey_assetsid_mapping))
                total -= cls._mapping_cache_metadata[oldest][1]
                cls.expire_node_all_asset_ids_memory_mapping(oldest)
            org_id = str(org_id)
            cls.orgid_nodekey_assetsid_mapping[org_id] = mapping
            cls._mapping_cache_metadata[org_id] = (time.monotonic() + cls._mapping_cache_ttl, size)

    @classmethod
    def _expire_old_memory_mappings(cls):
        now = time.monotonic()
        expired = [key for key, (expires, _) in cls._mapping_cache_metadata.items() if expires <= now]
        for key in expired:
            cls.expire_node_all_asset_ids_memory_mapping(key)

    @classmethod
    def expire_node_all_asset_ids_memory_mapping(cls, org_id):
        with cls._mapping_cache_lock:
            org_id = str(org_id)
            cls.orgid_nodekey_assetsid_mapping.pop(org_id, None)
            cls._mapping_cache_metadata.pop(org_id, None)

    @classmethod
    def expire_all_orgs_node_all_asset_ids_memory_mapping(cls):
        orgs = Organization.objects.all()
        org_ids = [str(org.id) for org in orgs]
        org_ids.append(Organization.ROOT_ID)

        for i in org_ids:
            cls.expire_node_all_asset_ids_memory_mapping(i)

    # get order: from memory -> (from cache -> to generate)
    @classmethod
    def get_node_all_asset_ids_mapping_from_cache_or_generate_to_cache(cls, org_id):
        mapping = cls.get_node_all_asset_ids_mapping_from_cache(org_id)
        if mapping:
            return mapping

        lock_key = f'KEY_LOCK_GENERATE_ORG_{org_id}_NODE_ALL_ASSET_ids_MAPPING'
        with DistributedLock(lock_key):
            # 这里使用无限期锁，原因是如果这里卡住了，就卡在数据库了，说明
            # 数据库繁忙，所以不应该再有线程执行这个操作，使数据库忙上加忙

            _mapping = cls.get_node_all_asset_ids_mapping_from_cache(org_id)
            if _mapping:
                return _mapping

            _mapping = cls.generate_node_all_asset_ids_mapping(org_id)
            cache_key = cls._get_cache_key_for_node_all_asset_ids_mapping(org_id)
            cache.set(cache_key, _mapping, timeout=None)
            return _mapping

    @classmethod
    def get_node_all_asset_ids_mapping_from_cache(cls, org_id):
        cache_key = cls._get_cache_key_for_node_all_asset_ids_mapping(org_id)
        mapping = cache.get(cache_key)
        return mapping

    @classmethod
    def expire_node_all_asset_ids_cache_mapping(cls, org_id):
        cache_key = cls._get_cache_key_for_node_all_asset_ids_mapping(org_id)
        cache.delete(cache_key)

    @staticmethod
    def _get_cache_key_for_node_all_asset_ids_mapping(org_id):
        return 'ASSETS_ORG_NODE_ALL_ASSET_ids_MAPPING_{}'.format(org_id)

    @classmethod
    @timeit
    def generate_node_all_asset_ids_mapping(cls, org_id):
        logger.info(f'Generate node asset mapping: org_id={org_id}')
        t1 = time.time()
        with tmp_to_org(org_id):
            node_ids_key = Node.objects.annotate(
                char_id=F('id')
            ).values_list('char_id', 'key')
            node_ids_key = [(str(node_id), node_key) for node_id, node_key in node_ids_key]
            node_id_ancestor_keys_mapping = {
                node_id: cls.get_node_ancestor_keys(node_key, with_self=True)
                for node_id, node_key in node_ids_key
            }

            # * 直接取出全部. filter(node__org_id=org_id)(大规模下会更慢)
            nodes_asset_ids = cls.assets.through.objects.all() \
                .annotate(char_node_id=F('node_id')) \
                .annotate(char_asset_id=F('asset_id')) \
                .values_list('char_node_id', 'char_asset_id')

            nodeid_assetsid_mapping = defaultdict(set)
            for node_id, asset_id in nodes_asset_ids:
                node_id, asset_id = str(node_id), str(asset_id)
                nodeid_assetsid_mapping[node_id].add(asset_id)

        t2 = time.time()

        mapping = defaultdict(set)
        for node_id, node_key in node_ids_key:
            asset_ids = nodeid_assetsid_mapping[node_id]
            node_ancestor_keys = node_id_ancestor_keys_mapping[node_id]
            for ancestor_key in node_ancestor_keys:
                mapping[ancestor_key].update(asset_ids)

        t3 = time.time()
        logger.info('Generate asset nodes mapping, DB query: {:.2f}s, mapping: {:.2f}s'.format(t2 - t1, t3 - t2))
        return mapping


class NodeAssetsMixin(NodeAllAssetsMappingMixin):
    org_id: str
    key = ''
    id = None
    objects: Manager

    def get_all_assets(self):
        from .asset import Asset
        q = Q(nodes__key__startswith=f'{self.key}:') | Q(nodes__key=self.key)
        return Asset.objects.filter(q).distinct()

    def get_assets_amount(self):
        return self.get_all_assets().count()

    @classmethod
    def get_node_all_assets_by_key_v2(cls, key):
        # 最初的写法是：
        #   Asset.objects.filter(Q(nodes__key__startswith=f'{node.key}:') | Q(nodes__id=node.id))
        #   可是 startswith 会导致表关联时 Asset 索引失效
        from .asset import Asset
        node_ids = cls.objects.filter(
            Q(key__startswith=f'{key}:') | Q(key=key)
        ).values_list('id', flat=True).distinct()
        assets = Asset.objects.filter(
            nodes__id__in=list(node_ids)
        ).distinct()
        return assets

    def get_assets(self):
        from .asset import Asset
        assets = Asset.objects.filter(nodes=self)
        return assets.distinct()

    def get_valid_assets(self):
        return self.get_assets().valid()

    def get_all_valid_assets(self):
        return self.get_all_assets().valid()

    @classmethod
    def get_nodes_all_asset_ids_by_keys(cls, nodes_keys):
        nodes = Node.objects.filter(key__in=nodes_keys)
        asset_ids = cls.get_nodes_all_assets(*nodes).values_list('id', flat=True)
        return asset_ids

    @classmethod
    @timeit
    def get_nodes_all_assets(cls, *nodes, distinct=True):
        from .asset import Asset
        node_ids = set()
        descendant_node_query = Q()
        for n in nodes:
            node_ids.add(n.id)
            descendant_node_query |= Q(key__istartswith=f'{n.key}:')
        if descendant_node_query:
            _ids = Node.objects.order_by().filter(descendant_node_query).values_list('id', flat=True)
            node_ids.update(_ids)
        assets = Asset.objects.order_by().filter(nodes__id__in=node_ids)
        if distinct:
            assets = assets.distinct()
        return assets

    def get_all_asset_ids(self):
        asset_ids = self.get_all_asset_ids_by_node_key(org_id=self.org_id, node_key=self.key)
        return set(asset_ids)

    @classmethod
    def get_all_asset_ids_by_node_key(cls, org_id, node_key):
        org_id = str(org_id)
        nodekey_assetsid_mapping = cls.get_node_all_asset_ids_mapping(org_id)
        asset_ids = nodekey_assetsid_mapping.get(node_key, [])
        return set(asset_ids)


class SomeNodesMixin:
    objects: Manager['Node']
    key = ''
    default_key = '1'
    empty_key = '-11'
    empty_value = _("empty")

    def is_default_node(self):
        return self.key == self.default_key

    def is_org_root(self):
        if self.key.isdigit():
            return True
        else:
            return False

    @classmethod
    def org_root(cls):
        # 如果使用current_org 在set_current_org时会死循环
        ori_org = get_current_org()

        if ori_org and ori_org.is_default():
            return cls.default_node()

        if ori_org and ori_org.is_root():
            return cls.default_node()

        org_roots = cls.org_root_nodes()
        org_roots_length = len(org_roots)

        if org_roots_length == 1:
            root = org_roots[0]
            return root
        elif org_roots_length == 0:
            root = cls.create_org_root_node()
            return root
        else:
            error = 'Current org {} root node not 1, get {}'.format(ori_org, org_roots_length)
            raise ValueError(error)

    @classmethod
    def default_node(cls):
        default_org = Organization.default()
        with tmp_to_org(default_org):
            defaults = {'value': default_org.name}
            obj, created = cls.objects.get_or_create(defaults=defaults, key=cls.default_key)
            return obj

    @classmethod
    def create_org_root_node(cls):
        ori_org = get_current_org()
        with transaction.atomic():
            key = cls.get_next_org_root_node_key()
            root = cls.objects.create(key=key, value=ori_org.name)
            return root

    @classmethod
    def get_next_org_root_node_key(cls):
        with tmp_to_root_org():
            org_nodes_roots = cls.org_root_nodes()
            org_nodes_roots_keys = org_nodes_roots.values_list('key', flat=True)
            if not org_nodes_roots_keys:
                org_nodes_roots_keys = ['1']
            max_key = max([int(k) for k in org_nodes_roots_keys])
            key = str(max_key + 1) if max_key > 0 else '2'
            return key

    @classmethod
    def org_root_nodes(cls) -> models.QuerySet['Node']:
        root_nodes = cls.objects.filter(parent_key='', key__iregex=r'^[0-9]+$') \
            .exclude(key__startswith='-').order_by('key')
        return root_nodes


class Node(JMSOrgBaseModel, SomeNodesMixin, FamilyMixin, NodeAssetsMixin):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    key = models.CharField(unique=True, max_length=64, verbose_name=_("Key"))  # '1:1:1:1'
    value = models.CharField(max_length=128, verbose_name=_("Value"))
    full_value = models.CharField(max_length=4096, verbose_name=_('Full value'), default='')
    child_mark = models.IntegerField(default=0)
    date_create = models.DateTimeField(auto_now_add=True)
    parent_key = models.CharField(
        max_length=64, verbose_name=_("Parent key"), db_index=True, default=''
    )
    assets_amount = models.IntegerField(default=0)

    objects = OrgManager.from_queryset(NodeQuerySet)()
    is_node = True
    _parents = None

    class Meta:
        verbose_name = _("Node")
        ordering = ['parent_key', 'value']
        indexes = [
            models.Index(
                fields=['org_id', 'parent_key', 'value', 'id'],
                name='assets_node_org_parent_val_idx',
            ),
        ]
        permissions = [
            ('match_node', _('Can match node')),
        ]

    def __str__(self):
        return self.full_value

    def __gt__(self, other):
        self_key = [int(k) for k in self.key.split(':')]
        other_key = [int(k) for k in other.key.split(':')]
        self_parent_key = self_key[:-1]
        other_parent_key = other_key[:-1]

        if self_parent_key and self_parent_key == other_parent_key:
            return self.value > other.value
        return self_key > other_key

    def __lt__(self, other):
        return not self.__gt__(other)

    @property
    def name(self) -> str:
        return self.value

    def computed_full_value(self):
        # 不要在列表中调用该属性
        values = self.__class__.objects.filter(
            key__in=self.get_ancestor_keys()
        ).values_list('key', 'value')
        values = [v for k, v in sorted(values, key=lambda x: len(x[0]))]
        values.append(str(self.value))
        return '/' + '/'.join(values)

    @property
    def level(self):
        return len(self.key.split(':'))

    def as_tree_node(self):
        from common.tree import TreeNode
        name = '{} ({})'.format(self.value, self.assets_amount)
        data = {
            'id': self.key,
            'name': name,
            'title': name,
            'pId': self.parent_key,
            'isParent': True,
            'open': self.is_org_root(),
            'meta': {
                'data': {
                    "id": self.id,
                    "name": self.name,
                    "value": self.value,
                    "key": self.key,
                    "assets_amount": self.assets_amount,
                },
                'type': 'node'
            }
        }
        tree_node = TreeNode(**data)
        return tree_node

    def has_offspring_assets(self):
        # 拥有后代资产
        return self.get_all_assets().exists()

    def delete(self, using=None, keep_parents=False):
        if self.has_offspring_assets():
            return
        self.all_children.delete()
        return super().delete(using=using, keep_parents=keep_parents)

    def update_child_full_value(self):
        nodes = self.get_all_children(with_self=True)
        sort_key_func = lambda n: [int(i) for i in n.key.split(':')]
        nodes_sorted = sorted(list(nodes), key=sort_key_func)
        nodes_mapper = {n.key: n for n in nodes_sorted}
        if not self.is_org_root():
            # 如果是org_root，那么parent_key为'', parent为自己，所以这种情况不处理
            # 更新自己时，自己的parent_key获取不到
            nodes_mapper.update({self.parent_key: self.parent})
        for node in nodes_sorted:
            parent = nodes_mapper.get(node.parent_key)
            if not parent:
                if node.parent_key:
                    logger.error(f'Node parent node in mapper: {node.parent_key} {node.value}')
                continue
            node.full_value = parent.full_value + '/' + node.value
        self.__class__.objects.bulk_update(nodes, ['full_value'])

    def _saved_path_components(
        self,
        update_fields: list[str] | None,
        stored: tuple[Any, ...] | None,
    ) -> tuple[str, str]:
        # Partial saves must not rebuild full_value from unsaved path edits.
        # A dirty `value` or `key` that is absent from update_fields stays in
        # memory only; the stored row is what descendants will inherit.
        value = self.value
        key = self.key
        if update_fields is not None and stored is not None:
            if 'value' not in update_fields:
                value = stored[1]
            if 'key' not in update_fields:
                key = stored[2]
        return value, key

    @contextmanager
    def _using_path_fields(self, value: str, key: str) -> Iterator[None]:
        saved = (self.value, self.key, self.parent_key)
        self.value = value
        self.key = key
        self.parent_key = compute_parent_key(key)
        try:
            yield
        finally:
            self.value, self.key, self.parent_key = saved

    def save(
        self,
        force_insert: bool | tuple[Any, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        normalized_update_fields = (
            list(update_fields) if update_fields is not None else None
        )
        path_fields = {'full_value', 'value', 'key'}
        rebuild_path = normalized_update_fields is None or bool(
            path_fields.intersection(normalized_update_fields)
        )
        is_insert = bool(force_insert) or (self._state.adding and not force_update)
        stored_path: tuple[Any, ...] | None = None
        if rebuild_path and not is_insert and self.pk is not None:
            db = using or self._state.db
            stored_path = (
                type(self)._base_manager.using(db)
                .filter(pk=self.pk)
                .values_list('full_value', 'value', 'key')
                .first()
            )
        previous_full_value = stored_path[0] if stored_path is not None else None
        path_value, path_key = self._saved_path_components(
            normalized_update_fields, stored_path,
        )
        # FamilyMixin.parent moves nodes with a full save() (update_fields
        # is None), so the post-save signal cannot rely on update_fields to
        # detect a changed key. Compare the persisted key with the stored one;
        # the signal reads _key_changed to expire the node-asset mapping cache.
        key_changed = (
            rebuild_path and not is_insert and stored_path is not None
            and stored_path[2] != path_key
        )
        if rebuild_path:
            with self._using_path_fields(path_value, path_key):
                self.full_value = self.computed_full_value()
        if normalized_update_fields is not None:
            if rebuild_path and 'full_value' not in normalized_update_fields:
                normalized_update_fields.append('full_value')
            if 'key' in normalized_update_fields and 'parent_key' not in normalized_update_fields:
                normalized_update_fields.append('parent_key')
        self._key_changed = key_changed
        try:
            super().save(
                force_insert=force_insert,
                force_update=force_update,
                using=using,
                update_fields=normalized_update_fields,
            )
        finally:
            self._key_changed = False
        if rebuild_path and not is_insert and previous_full_value != self.full_value:
            with self._using_path_fields(path_value, path_key):
                self.update_child_full_value()
