from __future__ import unicode_literals

import copy
from importlib import import_module
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.fields import EncryptJsonDictTextField
from common.db.models import JMSBaseModel
from common.plugins.es import QuerySet as ESQuerySet
from common.storage import jms_storage
from common.utils import get_logger
from common.utils.timezone import local_now_date_display
from terminal import const
from terminal.backends import TYPE_ENGINE_MAPPING
from .terminal import Terminal
from ..session.command import Command

logger = get_logger(__file__)


class CommonStorageModelMixin(models.Model):
    if TYPE_CHECKING:
        id: UUID

    name = models.CharField(max_length=128, verbose_name=_("Name"), unique=True)
    meta = EncryptJsonDictTextField(default={})
    is_default = models.BooleanField(default=False, verbose_name=_("Default"))

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return self.name

    def set_to_default(self) -> None:
        self.is_default = True
        self.save(update_fields=["is_default"])
        self.__class__.objects.select_for_update().filter(is_default=True).exclude(
            id=self.id
        ).update(is_default=False)

    @classmethod
    def default(cls):
        obj = cls.objects.filter(is_default=True).first()
        if obj is None:
            obj = cls.objects.filter(name="default", type="server").first()
        if obj is None:
            obj = cls.objects.first()
        return obj


class CommandStorage(CommonStorageModelMixin, JMSBaseModel):
    type = models.CharField(
        max_length=16,
        choices=const.CommandStorageType.choices,
        default=const.CommandStorageType.server.value,
        verbose_name=_("Type"),
    )

    @property
    def type_null(self) -> bool:
        return self.type == const.CommandStorageType.null.value

    @property
    def type_server(self) -> bool:
        return self.type == const.CommandStorageType.server.value

    @property
    def type_es(self) -> bool:
        return self.type == const.CommandStorageType.es.value

    @property
    def type_null_or_server(self) -> bool:
        return self.type_null or self.type_server

    @property
    def config(self):
        config = copy.deepcopy(self.meta)
        config.update({"TYPE": self.type})
        return config

    @property
    def valid_config(self):
        config = self.config
        if self.type_es and config.get("INDEX_BY_DATE"):
            engine_mod = import_module(TYPE_ENGINE_MAPPING[self.type])
            # 这里使用一个全新的 config, 防止修改当前的 config
            store = engine_mod.CommandStore(self.config)
            store._ensure_index_exists()
            index_prefix = config.get("INDEX") or "jumpserver"
            date = local_now_date_display()
            config["INDEX"] = "%s-%s" % (index_prefix, date)
        return config

    def is_valid(self):
        if self.type_null_or_server:
            return True

        if self.type not in TYPE_ENGINE_MAPPING:
            logger.error(f"Command storage `{self.type}` not support")
            return False

        engine_mod = import_module(TYPE_ENGINE_MAPPING[self.type])
        store = engine_mod.CommandStore(self.config)
        return store.ping(timeout=3)

    def used_by(self) -> models.QuerySet[Terminal]:
        return Terminal.objects.filter(
            command_storage=self.name, is_deleted=False
        )

    def get_command_queryset(self):
        if self.type_null:
            return Command.objects.none()

        if self.type_server:
            return Command.objects.all()

        if self.type in TYPE_ENGINE_MAPPING:
            engine_mod = import_module(TYPE_ENGINE_MAPPING[self.type])
            store = engine_mod.CommandStore(self.config)
            qs = ESQuerySet(store)
            qs.model = Command
            return qs

        logger.error(f"Command storage `{self.type}` not support")
        return Command.objects.none()

    def save(self, force_insert=False, force_update=False, using=None, update_fields=None):
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

        if self.type in TYPE_ENGINE_MAPPING:
            engine_mod = import_module(TYPE_ENGINE_MAPPING[self.type])
            backend = engine_mod.CommandStore(self.config)
            backend.pre_use_check()

    class Meta:
        verbose_name = _("Command storage")


class ReplayStorage(CommonStorageModelMixin, JMSBaseModel):
    type = models.CharField(
        max_length=16,
        choices=const.ReplayStorageType.choices,
        default=const.ReplayStorageType.server.value,
        verbose_name=_("Type"),
    )

    @property
    def type_null(self) -> bool:
        return self.type == const.ReplayStorageType.null.value

    @property
    def type_server(self) -> bool:
        return self.type == const.ReplayStorageType.server.value

    @property
    def type_null_or_server(self) -> bool:
        return self.type_null or self.type_server

    @property
    def type_swift(self) -> bool:
        return self.type == const.ReplayStorageType.swift.value

    @property
    def type_sftp(self) -> bool:
        return self.type == const.ReplayStorageType.sftp.value

    @property
    def type_ceph(self) -> bool:
        return self.type == const.ReplayStorageType.ceph.value

    @property
    def config(self):
        _config = {}

        # add type config
        if self.type_ceph:
            _type = const.ReplayStorageType.s3.value
        else:
            _type = self.type
        _config.update({"TYPE": _type})

        # add special config
        if self.type_swift:
            _config.update({"signer": "S3SignerType"})

        # add meta config
        _config.update(self.meta)
        return _config

    def is_valid(self):
        if self.type_null_or_server:
            return True
        storage = jms_storage.get_object_storage(self.config)
        target = f'jms-storage-test-{uuid4().hex}.txt'
        with NamedTemporaryFile(mode='wb', prefix='jms-storage-test-', suffix='.txt') as src:
            src.write(b'JumpServer storage connectivity test')
            src.flush()
            return storage.is_valid(src.name, target)

    def used_by(self) -> models.QuerySet[Terminal]:
        return Terminal.objects.filter(
            replay_storage=self.name, is_deleted=False
        )

    class Meta:
        verbose_name = _("Replay storage")
