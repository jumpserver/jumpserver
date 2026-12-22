"""Features that use workspaces.

Workspaces only know members, roles and the asset pool. Features such as
the job center register here to add their own settings section
(`Workspace.settings[key]`) and capabilities (`capabilities[key]` in the
workspace API) without the workspaces app depending on them.
"""
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rest_framework import serializers

if TYPE_CHECKING:
    from users.models import User
    from workspaces.models import Workspace

__all__ = [
    'WorkspaceFeature', 'register_workspace_feature', 'get_workspace_features',
    'get_workspace_setting', 'merge_workspace_settings',
]

Capabilities = Callable[['Workspace', 'User'], dict[str, Any]]


@dataclass(frozen=True)
class WorkspaceFeature:
    key: str
    settings_serializer: type[serializers.Serializer] | None = None
    capabilities: Capabilities | None = None


_features: dict[str, WorkspaceFeature] = {}


def register_workspace_feature(
    key: str, *,
    settings_serializer: type[serializers.Serializer] | None = None,
    capabilities: Capabilities | None = None,
) -> WorkspaceFeature:
    """Register a feature; call it from the feature app's `AppConfig.ready()`."""
    feature = WorkspaceFeature(key, settings_serializer, capabilities)
    _features[key] = feature
    return feature


def get_workspace_features() -> list[WorkspaceFeature]:
    return list(_features.values())


def get_workspace_setting(workspace: 'Workspace', key: str, name: str, default: Any = None) -> Any:
    section = (workspace.settings or {}).get(key)
    if not isinstance(section, dict):
        return default
    return section.get(name, default)


def merge_workspace_settings(current: dict | None, update: dict) -> dict:
    """Merge settings per feature section, keeping keys this version does not know."""
    merged = dict(current or {})
    for key, section in update.items():
        existing = merged.get(key)
        if isinstance(section, dict) and isinstance(existing, dict):
            merged[key] = {**existing, **section}
        else:
            merged[key] = section
    return merged
