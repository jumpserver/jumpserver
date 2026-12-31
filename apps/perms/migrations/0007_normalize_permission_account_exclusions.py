from typing import Any

from django.db import migrations, transaction
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models import QuerySet

BATCH_SIZE = 500


def normalize_accounts(accounts: list[Any]) -> list[Any]:
    normalized: list[Any] = []
    seen: set[str] = set()
    for account in accounts:
        if not isinstance(account, str):
            normalized.append(account)
            continue
        if account.startswith('!'):
            target = account.lstrip('!')
            canonical = f'!{target}' if target else ''
        else:
            canonical = account
        if not canonical or canonical in seen:
            continue
        seen.add(canonical)
        normalized.append(canonical)
    return normalized


def _update_permission_accounts(
    queryset: QuerySet[Any],
    db: str,
    pk: Any,
    expected_accounts: list[Any],
    normalized: list[Any],
) -> None:
    updated = queryset.filter(pk=pk, accounts=expected_accounts).update(accounts=normalized)
    if updated:
        return

    with transaction.atomic(using=db):
        current = (
            queryset.select_for_update()
            .filter(pk=pk)
            .values_list('accounts', flat=True)
            .first()
        )
        if not isinstance(current, list):
            return
        refreshed = normalize_accounts(current)
        if refreshed != current:
            queryset.filter(pk=pk, accounts=current).update(accounts=refreshed)


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    db = schema_editor.connection.alias
    AssetPermission = apps.get_model('perms', 'AssetPermission')
    queryset = AssetPermission._base_manager.using(db)
    last_pk: Any = None
    while True:
        page = queryset.order_by('pk')
        if last_pk is not None:
            page = page.filter(pk__gt=last_pk)
        rows = list(page.values_list('pk', 'accounts')[:BATCH_SIZE])
        if not rows:
            break
        last_pk = rows[-1][0]
        for pk, accounts in rows:
            if not isinstance(accounts, list):
                continue
            normalized = normalize_accounts(accounts)
            if normalized != accounts:
                _update_permission_accounts(queryset, db, pk, accounts, normalized)


def backwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    pass


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('perms', '0006_assetpermission_expire_soon_notice'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
