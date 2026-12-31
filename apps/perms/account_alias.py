from collections.abc import Iterable

from django.db.models import Q

from accounts.const import AliasAccount

RESERVED_ACCOUNT_ALIASES: frozenset[str] = frozenset(AliasAccount.values)
EXCLUSION_PREFIX = '!'


def normalize_account_alias(alias: str) -> str:
    """Collapse repeated `!` prefixes to the canonical single exclusion prefix.

    Returns an empty string for bare `!` entries that exclude no account.
    """
    if not alias.startswith(EXCLUSION_PREFIX):
        return alias
    target = alias.lstrip(EXCLUSION_PREFIX)
    return f'{EXCLUSION_PREFIX}{target}' if target else ''


def normalize_permission_accounts(accounts: Iterable[str]) -> list[str]:
    """Canonicalize exclusion prefixes and deduplicate while preserving order."""
    normalized: list[str] = []
    seen: set[str] = set()
    for account in accounts:
        canonical = normalize_account_alias(account)
        if not canonical or canonical in seen:
            continue
        seen.add(canonical)
        normalized.append(canonical)
    return normalized


def parse_account_filter_values(raw: str) -> list[str]:
    """Split a comma-separated accounts query value into distinct non-empty tokens."""
    return list(dict.fromkeys(
        token for item in raw.split(',') if (token := item.strip())
    ))


def build_accounts_filter_q(accounts: Iterable[str]) -> Q | None:
    """Build a queryset predicate matching rules for any requested account.

    - Real usernames (including `@`-prefixed ones outside `AliasAccount`) match
      when listed explicitly or via `@ALL`, unless excluded by `!<account>`.
    - Reserved virtual aliases (`@INPUT`, `@USER`, `@ANON`, `@SPEC`) match only
      when listed explicitly and not excluded by `!<alias>`.
    - `@ALL` matches only when listed explicitly (`!@ALL` does not cancel `@ALL`
      expansion at runtime).
    - Exclusion-prefixed tokens (`!root`, `!!root`) match only rules containing
      the canonical exclusion entry, without expanding `@ALL`.
    - Returns `None` when no non-empty tokens are supplied (no filtering).
    """
    predicate: Q | None = None
    has_tokens = False
    for raw in accounts:
        if not raw:
            continue
        has_tokens = True
        if raw.startswith(EXCLUSION_PREFIX):
            canonical = normalize_account_alias(raw)
            if not canonical:
                continue
            branch = Q(accounts__contains=[canonical])
        elif raw == AliasAccount.ALL.value:
            branch = Q(accounts__contains=[raw])
        elif raw in RESERVED_ACCOUNT_ALIASES:
            branch = Q(accounts__contains=[raw]) & ~Q(accounts__contains=[f'{EXCLUSION_PREFIX}{raw}'])
        else:
            granted = Q(accounts__contains=[raw]) | Q(accounts__contains=[AliasAccount.ALL.value])
            excluded = Q(accounts__contains=[f'{EXCLUSION_PREFIX}{raw}'])
            branch = granted & ~excluded
        predicate = branch if predicate is None else (predicate | branch)

    if not has_tokens:
        return None
    if predicate is None:
        return Q(pk__in=[])
    return predicate
