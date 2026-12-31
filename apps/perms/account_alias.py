from collections.abc import Iterable

from django.db.models import Q

from accounts.const import AliasAccount

RESERVED_ACCOUNT_ALIASES: frozenset[str] = frozenset(AliasAccount.values)
EXCLUSION_PREFIX = '!'


def normalize_account_alias(alias: str) -> str:
    """Collapse repeated `!` prefixes to a single leading `!`.

    Preserves `""` (empty-username grant) and normalizes `"!"` / `"!!"`
    to `"!"` (empty-username exclusion), matching runtime `lstrip('!')`.
    """
    if not alias.startswith(EXCLUSION_PREFIX):
        return alias
    return f'{EXCLUSION_PREFIX}{alias.lstrip(EXCLUSION_PREFIX)}'


def normalize_permission_accounts(accounts: Iterable[str]) -> list[str]:
    """Canonicalize exclusion prefixes and deduplicate while preserving order."""
    return list(dict.fromkeys(normalize_account_alias(account) for account in accounts))


def parse_account_filter_values(raw: str) -> list[str]:
    """Split a comma-separated accounts query value into distinct non-empty tokens."""
    return list(dict.fromkeys(
        token for item in raw.split(',') if (token := item.strip())
    ))


def build_accounts_filter_q(accounts: Iterable[str]) -> Q | None:
    """Build a queryset predicate matching rules for any requested account.

    - Regular usernames (including `""` and `@`-prefixed usernames outside
      `AliasAccount`) match when listed explicitly or via `@ALL`, unless
      excluded by `!<account>`.
    - Reserved virtual aliases (`@INPUT`, `@USER`, `@ANON`, `@SPEC`) match
      only when listed explicitly and not excluded by `!<alias>`.
    - `@ALL` matches only when listed explicitly (`!@ALL` does not cancel
      `@ALL` expansion at runtime).
    - Exclusion-prefixed tokens (`!root`, `!!root`, `!`, `!!`) match only
      rules containing the canonical exclusion entry, without expanding
      `@ALL`.
    - Returns `None` when `accounts` is empty (no filtering).
    """
    predicate: Q | None = None
    for raw in accounts:
        if raw.startswith(EXCLUSION_PREFIX):
            branch = Q(accounts__contains=[normalize_account_alias(raw)])
        elif raw == AliasAccount.ALL.value:
            branch = Q(accounts__contains=[raw])
        elif raw in RESERVED_ACCOUNT_ALIASES:
            branch = Q(accounts__contains=[raw]) & ~Q(accounts__contains=[f'{EXCLUSION_PREFIX}{raw}'])
        else:
            granted = Q(accounts__contains=[raw]) | Q(accounts__contains=[AliasAccount.ALL.value])
            excluded = Q(accounts__contains=[f'{EXCLUSION_PREFIX}{raw}'])
            branch = granted & ~excluded
        predicate = branch if predicate is None else (predicate | branch)
    return predicate
