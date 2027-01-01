import re
import uuid
from typing import TYPE_CHECKING, Any, ClassVar

from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from common.db.models import JMSBaseModel
from workspaces.const import WorkspaceRole, WorkspaceType
from orgs.models import Organization

if TYPE_CHECKING:
    from users.models import User

__all__ = ['Workspace', 'WorkspaceMember']


class WorkspaceQuerySet(models.QuerySet):
    def team(self) -> 'WorkspaceQuerySet':
        return self.filter(type=WorkspaceType.team)

    def personal(self) -> 'WorkspaceQuerySet':
        return self.filter(type=WorkspaceType.personal)

    def in_org(self, org_id: str) -> 'WorkspaceQuerySet':
        return self.filter(org_id=str(org_id))

    def joined_by(self, user: 'User', org_id: str | None) -> 'WorkspaceQuerySet':
        """The user's personal workspace plus active team workspaces they belong to.

        `org_id=None` matches team workspaces of every organization.
        """
        member_ws_ids = WorkspaceMember.objects \
            .filter(Q(user=user) | Q(user_group__in=user.groups.all())) \
            .values_list('workspace_id', flat=True)
        personal = Q(type=WorkspaceType.personal, user=user)
        team = Q(type=WorkspaceType.team, is_active=True, id__in=member_ws_ids)
        if org_id is not None:
            team &= Q(org_id=str(org_id))
        return self.filter(personal | team)


class WorkspaceManager(models.Manager['Workspace']):
    def get_queryset(self) -> WorkspaceQuerySet:
        return WorkspaceQuerySet(self.model, using=self._db)

    def team(self) -> WorkspaceQuerySet:
        return self.get_queryset().team()

    def personal(self) -> WorkspaceQuerySet:
        return self.get_queryset().personal()

    def in_org(self, org_id: str) -> WorkspaceQuerySet:
        return self.get_queryset().in_org(org_id)

    def joined_by(self, user: 'User', org_id: str | None) -> WorkspaceQuerySet:
        return self.get_queryset().joined_by(user, org_id)

    def get_or_create_personal(self, user: 'User') -> 'Workspace':
        workspace = self.filter(type=WorkspaceType.personal, user=user).first()
        if workspace:
            return workspace
        try:
            with transaction.atomic():
                return self.create(
                    type=WorkspaceType.personal, user=user, name=user.username,
                    created_by=str(user), updated_by=str(user),
                )
        except IntegrityError:
            # Another request created it concurrently; `user` is unique.
            return self.get(type=WorkspaceType.personal, user=user)


class Workspace(JMSBaseModel):
    """Collaboration boundary shared by features such as the job center.

    Personal workspaces belong to one user and to no organization. Team
    workspaces belong to exactly one organization; their members are
    managed by workspace roles rather than by the job creator.
    """
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    SLUG_PATTERN = r'^(?!personal$)[a-z0-9]+(?:-[a-z0-9]+)*$'
    # Personal spaces share the virtual URL segment "personal" and have no stored slug.
    slug = models.SlugField(max_length=64, null=True, blank=True, db_index=False, verbose_name=_('Slug'))
    type = models.CharField(
        max_length=16, choices=WorkspaceType.choices, default=WorkspaceType.team,
        verbose_name=_('Type'),
    )
    org_id = models.CharField(
        max_length=36, blank=True, default='', db_index=True, verbose_name=_('Organization'),
    )
    user_id: uuid.UUID | None
    user = models.OneToOneField(
        'users.User', null=True, blank=True, on_delete=models.CASCADE,
        related_name='personal_workspace', verbose_name=_('User'),
    )
    is_active = models.BooleanField(default=True, verbose_name=_('Active'))
    asset_approvers = models.ManyToManyField(
        'users.User', blank=True, related_name='+', verbose_name=_('Asset request approvers'),
        help_text=_('Approve asset requests of this workspace. '
                    'Leave empty to let organization administrators approve them.'),
    )
    settings = models.JSONField(default=dict, blank=True, verbose_name=_('Settings'))

    objects: ClassVar[WorkspaceManager] = WorkspaceManager()

    class Meta:
        verbose_name = _('Workspace')
        ordering = ['type', 'name']
        constraints = [
            models.UniqueConstraint(fields=['org_id', 'slug'], name='workspace_org_slug_unique'),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def is_personal(self) -> bool:
        return self.type == WorkspaceType.personal

    @property
    def is_team(self) -> bool:
        return self.type == WorkspaceType.team

    @property
    def owner_users(self) -> 'models.QuerySet[User]':
        """Users who are direct owners (owners through a user group are not listed)."""
        from users.models import User
        return User.objects.filter(
            workspace_memberships__workspace=self, workspace_memberships__role=WorkspaceRole.owner,
        ).distinct()

    @property
    def org(self) -> Organization | None:
        if not self.org_id:
            return None
        return Organization.get_instance(self.org_id)

    @property
    def org_name(self) -> str:
        org = self.org
        return org.name if org else ''

    def clean(self) -> None:
        if self.is_personal:
            if not self.user_id:
                raise ValidationError({'user': _('A personal workspace must belong to a user')})
            if self.org_id:
                raise ValidationError({'org_id': _('A personal workspace does not belong to an organization')})
        else:
            if self.user_id:
                raise ValidationError({'user': _('A team workspace cannot belong to a single user')})
            if not self.org_id or self.org_id == Organization.ROOT_ID:
                raise ValidationError({'org_id': _('A team workspace must belong to an organization')})

    def generate_slug(self) -> str:
        base = slugify(self.name.replace('_', '-'))[:64].rstrip('-')
        spaces = Workspace.objects.in_org(self.org_id)
        if not base or base == 'personal':
            base = 'team'
        elif not spaces.filter(slug=base).exists():
            return base
        suffix = str(self.pk)[:8]
        while spaces.filter(slug=f'{base[:55].rstrip("-")}-{suffix}').exists():
            suffix = uuid.uuid4().hex[:8]
        return f'{base[:55].rstrip("-")}-{suffix}'

    @staticmethod
    def valid_slug(value: str) -> bool:
        return len(value) <= 64 and bool(re.fullmatch(Workspace.SLUG_PATTERN, value))

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Callers may pass Organization.id (a UUID); keep the in-memory value comparable.
        self.org_id = str(self.org_id) if self.org_id else ''
        # Keep the personal/team invariants even for writes that skip serializers.
        self.clean()
        if self.is_personal:
            self.slug = None
        elif self._state.adding and not self.slug:
            self.slug = self.generate_slug()
        elif not self.slug or not self.valid_slug(self.slug):
            raise ValidationError({'slug': _('Invalid slug')})
        elif not self._state.adding and Workspace.objects.filter(pk=self.pk).exclude(slug=self.slug).exists():
            raise ValidationError({'slug': _('The workspace slug cannot be changed')})
        super().save(*args, **kwargs)


class WorkspaceMember(JMSBaseModel):
    workspace_id: uuid.UUID
    user_id: uuid.UUID | None
    user_group_id: uuid.UUID | None
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name='members', verbose_name=_('Workspace'),
    )
    user = models.ForeignKey(
        'users.User', null=True, blank=True, on_delete=models.CASCADE,
        related_name='workspace_memberships', verbose_name=_('User'),
    )
    user_group = models.ForeignKey(
        'users.UserGroup', null=True, blank=True, on_delete=models.CASCADE,
        related_name='workspace_memberships', verbose_name=_('User group'),
    )
    role = models.CharField(
        max_length=16, choices=WorkspaceRole.choices, default=WorkspaceRole.viewer,
        verbose_name=_('Role'),
    )

    class Meta:
        verbose_name = _('Workspace member')
        unique_together = [('workspace', 'user'), ('workspace', 'user_group')]
        ordering = ['workspace', 'role', 'date_created']

    def __str__(self) -> str:
        return '{}: {} ({})'.format(self.workspace, self.user or self.user_group, self.role)

    def clean(self) -> None:
        if bool(self.user_id) == bool(self.user_group_id):
            raise ValidationError(_('Specify either a user or a user group'))
