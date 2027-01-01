import common.db.fields
import django.core.validators
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ('assets', '0040_baseautomation_report_recipients'),
        ('users', '0010_case_sensitive_username'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='Workspace',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('comment', models.TextField(blank=True, default='', verbose_name='Comment')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=128, verbose_name='Name')),
                ('slug', models.SlugField(blank=True, db_index=False, max_length=64, null=True, verbose_name='Slug')),
                ('type', models.CharField(choices=[('personal', 'Personal'), ('team', 'Team')], default='team', max_length=16, verbose_name='Type')),
                ('org_id', models.CharField(blank=True, db_index=True, default='', max_length=36, verbose_name='Organization')),
                ('is_active', models.BooleanField(default=True, verbose_name='Active')),
                ('settings', models.JSONField(blank=True, default=dict, verbose_name='Settings')),
                ('asset_approvers', models.ManyToManyField(blank=True, help_text='Approve asset requests of this workspace. Leave empty to let organization administrators approve them.', related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Asset request approvers')),
                ('user', models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='personal_workspace', to=settings.AUTH_USER_MODEL, verbose_name='User')),
            ],
            options={
                'verbose_name': 'Workspace',
                'ordering': ['type', 'name'],
            },
        ),
        migrations.CreateModel(
            name='WorkspaceAssetAutoApprovalRule',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('comment', models.TextField(blank=True, default='', verbose_name='Comment')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('org_id', models.CharField(blank=True, db_index=True, default='', max_length=36, verbose_name='Organization')),
                ('name', models.CharField(max_length=128, verbose_name='Name')),
                ('priority', models.IntegerField(default=50, help_text='1-100, the lower the value will be match first', validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(100)], verbose_name='Priority')),
                ('is_active', models.BooleanField(default=True, verbose_name='Active')),
                ('users', common.db.fields.JSONManyToManyField(default=dict, to='users.User', verbose_name='Applicants')),
                ('assets', common.db.fields.JSONManyToManyField(default=dict, to='assets.Asset', verbose_name='Assets')),
                ('accounts', models.JSONField(default=list, help_text='Account usernames that may be approved automatically. Use @ALL for any account.', verbose_name='Accounts')),
                ('actions', models.IntegerField(default=1, verbose_name='Actions')),
                ('max_days', models.IntegerField(blank=True, help_text='Grants approved by this rule expire after this many days. Leave empty for no limit.', null=True, validators=[django.core.validators.MinValueValidator(1)], verbose_name='Maximum validity (days)')),
                ('workspaces', models.ManyToManyField(blank=True, help_text='Leave empty to apply to every team workspace in the organization', related_name='+', to='workspaces.workspace', verbose_name='Workspaces')),
            ],
            options={
                'verbose_name': 'Workspace asset auto approval rule',
                'ordering': ['priority', 'name'],
            },
        ),
        migrations.CreateModel(
            name='WorkspaceAssetRequest',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('comment', models.TextField(blank=True, default='', verbose_name='Comment')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('org_id', models.CharField(blank=True, db_index=True, default='', max_length=36, verbose_name='Organization')),
                ('applicant_display', models.CharField(default='', max_length=256, verbose_name='Applicant')),
                ('accounts', models.JSONField(default=list, verbose_name='Accounts')),
                ('actions', models.IntegerField(default=1, verbose_name='Actions')),
                ('date_expired', models.DateTimeField(blank=True, null=True, verbose_name='Date expired')),
                ('reason', models.CharField(blank=True, default='', max_length=1024, verbose_name='Reason')),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('approved', 'Approved'), ('rejected', 'Rejected'), ('canceled', 'Canceled')], default='pending', max_length=16, verbose_name='Status')),
                ('process_comment', models.CharField(blank=True, default='', max_length=1024, verbose_name='Process comment')),
                ('date_processed', models.DateTimeField(blank=True, null=True, verbose_name='Date processed')),
                ('applicant', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Applicant')),
                ('assets', models.ManyToManyField(related_name='+', to='assets.asset', verbose_name='Assets')),
                ('processed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Processed by')),
                ('processed_rule', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='workspaces.workspaceassetautoapprovalrule', verbose_name='Approval rule')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='asset_requests', to='workspaces.workspace', verbose_name='Workspace')),
            ],
            options={
                'verbose_name': 'Workspace asset request',
                'ordering': ['-date_created'],
                'permissions': [('approve_workspaceassetrequest', 'Can approve workspace asset request')],
            },
        ),
        migrations.CreateModel(
            name='WorkspaceAssetGrant',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('comment', models.TextField(blank=True, default='', verbose_name='Comment')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('org_id', models.CharField(blank=True, db_index=True, default='', max_length=36, verbose_name='Organization')),
                ('accounts', models.JSONField(default=list, verbose_name='Accounts')),
                ('actions', models.IntegerField(default=1, verbose_name='Actions')),
                ('origin', models.CharField(choices=[('admin', 'Added by administrator'), ('request', 'Approved request')], default='admin', max_length=16, verbose_name='Origin')),
                ('approve_type', models.CharField(choices=[('manual', 'Manual approval'), ('auto', 'Automatic approval')], default='manual', max_length=16, verbose_name='Approval type')),
                ('date_expired', models.DateTimeField(blank=True, null=True, verbose_name='Date expired')),
                ('is_active', models.BooleanField(default=True, verbose_name='Active')),
                ('approved_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Approved by')),
                ('approved_rule', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='grants', to='workspaces.workspaceassetautoapprovalrule', verbose_name='Approval rule')),
                ('asset', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='workspace_grants', to='assets.asset', verbose_name='Asset')),
                ('node', models.ForeignKey(blank=True, help_text='Includes every asset under the node, including assets added later', null=True, on_delete=django.db.models.deletion.CASCADE, related_name='workspace_grants', to='assets.node', verbose_name='Node')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='asset_grants', to='workspaces.workspace', verbose_name='Workspace')),
                ('request', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='grants', to='workspaces.workspaceassetrequest', verbose_name='Request')),
            ],
            options={
                'verbose_name': 'Workspace asset grant',
                'ordering': ['-date_created'],
            },
        ),
        migrations.CreateModel(
            name='WorkspaceMember',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('comment', models.TextField(blank=True, default='', verbose_name='Comment')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('role', models.CharField(choices=[('owner', 'Owner'), ('maintainer', 'Maintainer'), ('operator', 'Operator'), ('viewer', 'Viewer')], default='viewer', max_length=16, verbose_name='Role')),
                ('user', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='workspace_memberships', to=settings.AUTH_USER_MODEL, verbose_name='User')),
                ('user_group', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='workspace_memberships', to='users.usergroup', verbose_name='User group')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='members', to='workspaces.workspace', verbose_name='Workspace')),
            ],
            options={
                'verbose_name': 'Workspace member',
                'ordering': ['workspace', 'role', 'date_created'],
            },
        ),
        migrations.AddConstraint(
            model_name='workspace',
            constraint=models.UniqueConstraint(fields=('org_id', 'slug'), name='workspace_org_slug_unique'),
        ),
        migrations.AlterUniqueTogether(
            name='workspaceassetautoapprovalrule',
            unique_together={('org_id', 'name')},
        ),
        migrations.AlterUniqueTogether(
            name='workspacemember',
            unique_together={('workspace', 'user'), ('workspace', 'user_group')},
        ),
    ]
