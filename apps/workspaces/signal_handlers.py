from typing import Any

from django.db.models.signals import post_delete
from django.dispatch import receiver

from orgs.models import Organization
from users.models import User
from users.signals import post_user_leave_org
from workspaces.const import WorkspaceType
from workspaces.models import Workspace, WorkspaceMember


@receiver(post_delete, sender=Organization)
def delete_team_workspaces_on_org_delete(sender: type[Organization], instance: Organization, **kwargs: Any) -> None:
    # Team workspaces are not org models, so org cleanup does not reach them.
    Workspace.objects.team().in_org(instance.id).delete()


@receiver(post_user_leave_org)
def remove_team_workspace_memberships_on_org_leave(
    sender: type, user: User, org: Organization, **kwargs: Any,
) -> None:
    """A user who leaves an organization leaves its team workspaces too."""
    WorkspaceMember.objects.filter(
        user=user, workspace__type=WorkspaceType.team, workspace__org_id=str(org.id),
    ).delete()
