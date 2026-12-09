from django.db import DatabaseError, NotSupportedError, models, transaction
from django.db.models.signals import post_save
from django.utils.translation import gettext_lazy as _

from accounts.const import VaultTypeChoices
from common.db import fields

__all__ = [
    'VAULT_CREDENTIAL_FIELDS',
    'VAULT_METADATA_FIELDS',
    'VAULT_UPDATE_CHUNK_SIZE',
    'VaultQuerySetMixin',
    'VaultManagerMixin',
    'VaultModelMixin',
]


VAULT_SAVED_SECRET_MARK = '# Secret-has-been-saved-to-vault #'
VAULT_UPDATE_CHUNK_SIZE = 1000
VAULT_CREDENTIAL_FIELDS = frozenset({'secret', '_secret', 'secret_type'})
VAULT_METADATA_FIELDS = frozenset({
    'name', 'username', 'secret_type',
    'connectivity', 'su_from', 'su_from_id', 'privileged',
    'asset', 'asset_id', 'org_id',
})


def _history_tracked_fields(model):
    if getattr(model, 'history', None) is None:
        return frozenset()
    tracked_fields = getattr(model, '_history_tracked_fields', None)
    if tracked_fields is not None:
        return tracked_fields
    return None


def _needs_post_save_on_update(model, update_fields):
    if not update_fields:
        return False
    history_fields = _history_tracked_fields(model)
    if history_fields is None or history_fields.intersection(update_fields):
        return True
    if VAULT_CREDENTIAL_FIELDS.intersection(update_fields):
        return True
    if not VAULT_METADATA_FIELDS.intersection(update_fields):
        return False
    from accounts import signal_handlers
    return signal_handlers.vault_client.type != VaultTypeChoices.local


def _model_has_asset_fk(model):
    return any(
        field.name == 'asset' and field.is_relation
        for field in model._meta.concrete_fields
    )


class VaultSecretField(fields.EncryptTextField):
    """Keep the OpenBao remote-secret marker readable in the local database."""

    @staticmethod
    def _should_store_marker_plaintext():
        from django.conf import settings

        return (
            settings.VAULT_ENABLED
            and settings.VAULT_BACKEND == VaultTypeChoices.openbao
        )

    def from_db_value(self, value, expression, connection, context=None):
        if value == VAULT_SAVED_SECRET_MARK:
            return value
        return super().from_db_value(value, expression, connection, context)

    def get_prep_value(self, value):
        if value == VAULT_SAVED_SECRET_MARK and self._should_store_marker_plaintext():
            return value
        return super().get_prep_value(value)


class VaultQuerySetMixin(models.QuerySet):

    def _requires_locked_update(self, updated_fields):
        return False

    def _validate_locked_update(self, base, ids, updated_fields, chunk_size):
        pass

    def update(self, **kwargs):
        """
           1. 替换 secret 为 _secret
           2. 仅在影响凭据历史或外部 Vault 同步的字段更新时触发 post_save 信号，并传递 update_fields
        """
        if self.query.combinator:
            raise NotSupportedError(
                f'Calling QuerySet.update() after {self.query.combinator}() is not supported.'
            )
        if self.query.is_sliced:
            raise TypeError('Cannot update a query once a slice has been taken.')

        if 'secret' in kwargs:
            kwargs.update({
                '_secret': kwargs.pop('secret')
            })
        if self.query.select_for_update:
            unlocked = self.all()
            unlocked.query.select_for_update = False
        else:
            unlocked = self

        updated_fields = frozenset(kwargs.keys())
        needs_post_save = _needs_post_save_on_update(self.model, updated_fields)
        needs_lock = needs_post_save or self._requires_locked_update(updated_fields)
        if not needs_lock:
            rows = super(VaultQuerySetMixin, unlocked).update(**kwargs)
            self._result_cache = None
            return rows

        # Resolve the write database before opening the transaction so multi-DB
        # routing and row-level locks stay on the same connection.
        self._for_write = True
        db = self.db
        chunk_size = VAULT_UPDATE_CHUNK_SIZE

        with transaction.atomic(using=db):
            # Lock only base rows, even for DISTINCT or outer-joined filters, and
            # acquire them in a consistent order across overlapping updates.
            base = self.model._base_manager.using(db)
            targets = base.filter(pk__in=unlocked.order_by().values('pk')).order_by('pk').select_for_update()
            ids = list(targets.values_list('pk', flat=True))
            if not ids:
                self._result_cache = None
                return 0

            self._validate_locked_update(base, ids, updated_fields, chunk_size)

            # Keep the original predicates and annotations, but exclude rows that
            # became eligible after selection. A related row can still change the
            # match set, so abort before any Vault writes if a target dropped out.
            rows = 0
            for start in range(0, len(ids), chunk_size):
                batch_ids = ids[start:start + chunk_size]
                scoped = unlocked.filter(pk__in=batch_ids)
                rows += super(VaultQuerySetMixin, scoped).update(**kwargs)
            self._result_cache = None
            if rows != len(ids):
                raise DatabaseError('Vault update targets changed during the transaction.')

            if not needs_post_save:
                return rows

            select_asset = _model_has_asset_fk(self.model)
            for start in range(0, len(ids), chunk_size):
                batch_ids = ids[start:start + chunk_size]
                objs = base.filter(pk__in=batch_ids)
                if select_asset:
                    objs = objs.select_related('asset')
                for obj in objs:
                    post_save.send(
                        obj.__class__, instance=obj, created=False,
                        using=db, update_fields=updated_fields,
                    )
            return rows

    def bulk_update(self, objs, fields, batch_size=None):
        fields = ["_secret" if field == "secret" else field for field in fields]
        return super().bulk_update(objs, fields, batch_size=batch_size)


class VaultManagerMixin(models.Manager):
    """ 触发 bulk_create 和 bulk_update 操作下的 post_save 信号 """

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False):
        objs = super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts)
        for obj in objs:
            post_save.send(obj.__class__, instance=obj, created=True)
        return objs

    def bulk_update(self, objs, fields, batch_size=None) -> list:
        fields = ["_secret" if field == "secret" else field for field in fields]
        qs = self.get_queryset()
        if isinstance(qs, VaultQuerySetMixin):
            # QuerySet.bulk_update() delegates each batch to queryset.update(),
            # so VaultQuerySetMixin.update() already emits post_save once when needed.
            objs = list(objs)
            qs.bulk_update(objs, fields, batch_size=batch_size)
            return objs

        updated_fields = frozenset(fields)
        objs = list(objs)
        if not _needs_post_save_on_update(self.model, updated_fields):
            super().bulk_update(objs, fields, batch_size=batch_size)
            return objs

        super().bulk_update(objs, fields, batch_size=batch_size)
        for obj in objs:
            post_save.send(
                obj.__class__, instance=obj, created=False,
                using=self.db, update_fields=updated_fields,
            )
        return objs


class VaultModelMixin(models.Model):
    _secret = VaultSecretField(blank=True, null=True, verbose_name=_('Secret'))
    is_sync_metadata = True

    class Meta:
        abstract = True

    # 缓存 secret 值, lazy-property 不能用
    __secret = None

    @property
    def secret(self) -> str:
        if self.__secret:
            return self.__secret
        from accounts.backends import vault_client
        secret = vault_client.get(self)
        if not secret and not self.secret_has_save_to_vault:
            # vault_client 获取不到, 并且 secret 没有保存到 vault, 就从 self._secret 获取
            secret = self._secret
        self.__secret = secret
        return self.__secret

    @secret.setter
    def secret(self, value):
        """
        保存的时候通过 post_save 信号监听进行处理,
        先保存到 db, 再保存到 vault 同时删除本地 db _secret 值
        """
        self._secret = value
        self.__secret = value

    _secret_save_to_vault_mark = VAULT_SAVED_SECRET_MARK

    def mark_secret_save_to_vault(self):
        self._secret = self._secret_save_to_vault_mark
        self.skip_history_when_saving = True
        # Avoid calling overridden `save()` on concrete models (e.g. AccountTemplate)
        # which may mutate `secret/_secret` again and cause post_save recursion.
        super(VaultModelMixin, self).save(update_fields=['_secret'])

    def restore_secret_from_vault(self, secret):
        """Persist a Vault secret locally without sending it back to Vault."""
        self._secret = secret
        self.__secret = secret
        self.skip_history_when_saving = True
        self.skip_vault_when_saving = True
        try:
            # Bypass concrete model save overrides for the same reason as
            # mark_secret_save_to_vault(), while retaining field encryption.
            super(VaultModelMixin, self).save(update_fields=['_secret'])
        finally:
            del self.skip_vault_when_saving
            del self.skip_history_when_saving

    @property
    def secret_has_save_to_vault(self):
        return self._secret == self._secret_save_to_vault_mark

    def save(self, *args, **kwargs):
        """ 通过 post_save signal 处理 _secret 数据 """
        update_fields = kwargs.get('update_fields')
        if update_fields and 'secret' in update_fields:
            update_fields.remove('secret')
            update_fields.append('_secret')
        return super().save(*args, **kwargs)
