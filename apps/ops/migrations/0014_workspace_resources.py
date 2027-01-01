import common.db.fields
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('assets', '0040_baseautomation_report_recipients'),
        ('ops', '0013_rename_resources'),
        ('workspaces', '0001_initial'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='project',
            options={'ordering': ['date_created'], 'verbose_name': 'Playbook project'},
        ),
        migrations.AlterModelOptions(
            name='script',
            options={'verbose_name': 'Script'},
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='account_mode',
            field=models.CharField(default='inherit', max_length=16, verbose_name='Run as policy'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='account_overrides',
            field=models.JSONField(blank=True, default=list, verbose_name='Accounts'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='hooks',
            field=models.JSONField(blank=True, default=list, verbose_name='Job hooks'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='input_bindings',
            field=models.JSONField(blank=True, default=dict, verbose_name='Parameter sources'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='inventory_credentials',
            field=models.JSONField(blank=True, default=list, verbose_name='Inventory credentials'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='inventory_revision',
            field=models.PositiveIntegerField(blank=True, null=True, verbose_name='Inventory revision'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='owner',
            field=models.ForeignKey(blank=True, db_constraint=False, help_text='Scheduled runs use this identity when they run as the owner', null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Owner'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='playbook_entry',
            field=models.CharField(blank=True, default='', max_length=128, verbose_name='Entry file'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='project_revision',
            field=models.PositiveIntegerField(blank=True, null=True, verbose_name='Project revision'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='run_as',
            field=models.CharField(choices=[('owner', 'Owner'), ('system', 'System')], default='owner', max_length=16, verbose_name='Scheduled run as'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='run_options',
            field=models.JSONField(blank=True, default=dict, verbose_name='Run options'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='schedule_paused_reason',
            field=models.CharField(blank=True, default='', max_length=512, verbose_name='Schedule paused reason'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='script',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='ops.script', verbose_name='Script'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='script_revision',
            field=models.PositiveIntegerField(blank=True, null=True, verbose_name='Script revision'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='target_group',
            field=models.CharField(blank=True, default='', max_length=64, verbose_name='Target group'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='target_groups',
            field=models.JSONField(blank=True, default=list, verbose_name='Target groups'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='target_ranges',
            field=models.JSONField(blank=True, default=list, verbose_name='Targets'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='target_vars',
            field=models.JSONField(blank=True, default=dict, verbose_name='Target vars'),
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='workspace',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='workspaces.workspace', verbose_name='Workspace'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='bindings',
            field=models.JSONField(blank=True, default=dict, verbose_name='Bindings'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='draft_snapshot',
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='is_draft_run',
            field=models.BooleanField(default=False, verbose_name='Draft run'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='playbook_entry',
            field=models.CharField(blank=True, default='', max_length=128, verbose_name='Entry file'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='retry_of',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='retries', to='ops.jobexecution', verbose_name='Retry of'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='retry_scope',
            field=models.CharField(blank=True, choices=[('all', 'All hosts'), ('failed', 'Failed hosts')], default='', max_length=16, verbose_name='Retry scope'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='retry_targets',
            field=models.JSONField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='run_options',
            field=models.JSONField(blank=True, default=dict, verbose_name='Run options'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='secret_parameters',
            field=common.db.fields.EncryptJsonDictTextField(blank=True, default=None, null=True, verbose_name='Secret parameters'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='trigger',
            field=models.CharField(choices=[('manual', 'Manual'), ('scheduled', 'Scheduled')], default='manual', max_length=16, verbose_name='Trigger'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='workspace_id',
            field=models.UUIDField(db_index=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='account_mode',
            field=models.CharField(default='inherit', max_length=16, verbose_name='Run as policy'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='account_overrides',
            field=models.JSONField(blank=True, default=list, verbose_name='Accounts'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='favorited_by',
            field=models.ManyToManyField(blank=True, editable=False, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='hooks',
            field=models.JSONField(blank=True, default=list, verbose_name='Job hooks'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='input_bindings',
            field=models.JSONField(blank=True, default=dict, verbose_name='Parameter sources'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='inventory_credentials',
            field=models.JSONField(blank=True, default=list, verbose_name='Inventory credentials'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='inventory_revision',
            field=models.PositiveIntegerField(blank=True, null=True, verbose_name='Inventory revision'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='owner',
            field=models.ForeignKey(blank=True, help_text='Scheduled runs use this identity when they run as the owner', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Owner'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='playbook_entry',
            field=models.CharField(blank=True, default='', max_length=128, verbose_name='Entry file'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='project_revision',
            field=models.PositiveIntegerField(blank=True, null=True, verbose_name='Project revision'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='run_as',
            field=models.CharField(choices=[('owner', 'Owner'), ('system', 'System')], default='owner', max_length=16, verbose_name='Scheduled run as'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='run_options',
            field=models.JSONField(blank=True, default=dict, verbose_name='Run options'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='schedule_paused_reason',
            field=models.CharField(blank=True, default='', max_length=512, verbose_name='Schedule paused reason'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='script',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='job_templates', to='ops.script', verbose_name='Script'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='script_revision',
            field=models.PositiveIntegerField(blank=True, null=True, verbose_name='Script revision'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='target_group',
            field=models.CharField(blank=True, default='', max_length=64, verbose_name='Target group'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='target_groups',
            field=models.JSONField(blank=True, default=list, verbose_name='Target groups'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='target_ranges',
            field=models.JSONField(blank=True, default=list, verbose_name='Targets'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='target_vars',
            field=models.JSONField(blank=True, default=dict, verbose_name='Target vars'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='workspace',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='job_templates', to='workspaces.workspace', verbose_name='Workspace'),
        ),
        migrations.AddField(
            model_name='project',
            name='default_entry',
            field=models.CharField(blank=True, default='', max_length=128, verbose_name='Default entry'),
        ),
        migrations.AddField(
            model_name='project',
            name='git_commit',
            field=models.CharField(blank=True, default='', max_length=64, verbose_name='Git commit'),
        ),
        migrations.AddField(
            model_name='project',
            name='git_host_key',
            field=models.TextField(blank=True, default='', verbose_name='Git host key'),
        ),
        migrations.AddField(
            model_name='project',
            name='git_ref',
            field=models.CharField(blank=True, default='', max_length=255, verbose_name='Git ref'),
        ),
        migrations.AddField(
            model_name='project',
            name='git_ref_type',
            field=models.CharField(blank=True, choices=[('branch', 'Branch'), ('tag', 'Tag'), ('commit', 'Commit')], default='branch', max_length=16, verbose_name='Git ref type'),
        ),
        migrations.AddField(
            model_name='project',
            name='git_url',
            field=models.CharField(blank=True, default='', max_length=1024, verbose_name='Git URL'),
        ),
        migrations.AddField(
            model_name='project',
            name='kind',
            field=models.CharField(choices=[('playbook', 'Playbook'), ('script', 'Script')], default='playbook', max_length=16, verbose_name='Type'),
        ),
        migrations.AddField(
            model_name='project',
            name='last_synced_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Last synced at'),
        ),
        migrations.AddField(
            model_name='project',
            name='source_type',
            field=models.CharField(choices=[('builtin', 'Built-in files'), ('git', 'Git repository')], default='builtin', max_length=16, verbose_name='Source type'),
        ),
        migrations.AddField(
            model_name='project',
            name='sync_before_run',
            field=models.BooleanField(default=False, verbose_name='Sync before run'),
        ),
        migrations.AddField(
            model_name='project',
            name='sync_error',
            field=models.TextField(blank=True, default='', verbose_name='Sync error'),
        ),
        migrations.AddField(
            model_name='project',
            name='sync_status',
            field=models.CharField(choices=[('never', 'Never synced'), ('running', 'Syncing'), ('success', 'Synced'), ('failed', 'Sync failed')], default='never', max_length=16, verbose_name='Sync status'),
        ),
        migrations.AddField(
            model_name='project',
            name='workspace',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='projects', to='workspaces.workspace', verbose_name='Workspace'),
        ),
        migrations.AddField(
            model_name='script',
            name='workspace',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='scripts', to='workspaces.workspace', verbose_name='Workspace'),
        ),
        migrations.AddField(
            model_name='variable',
            name='group',
            field=models.CharField(blank=True, default='', max_length=128, verbose_name='Group'),
        ),
        migrations.AddField(
            model_name='variable',
            name='secret_default',
            field=common.db.fields.EncryptTextField(blank=True, null=True, verbose_name='Secret default value'),
        ),
        migrations.AlterField(
            model_name='historicaljobtemplate',
            name='project',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='ops.project', verbose_name='Playbook project'),
        ),
        migrations.AlterField(
            model_name='jobexecution',
            name='job_template',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='executions', to='ops.jobtemplate', verbose_name='Job'),
        ),
        migrations.AlterField(
            model_name='jobtemplate',
            name='project',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to='ops.project', verbose_name='Playbook project'),
        ),
        migrations.AlterField(
            model_name='variable',
            name='job_template',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='variable', to='ops.jobtemplate', verbose_name='Job template'),
        ),
        migrations.AlterField(
            model_name='variable',
            name='project',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='variable', to='ops.project', verbose_name='Playbook project'),
        ),
        migrations.AlterField(
            model_name='variable',
            name='script',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='variable', to='ops.script', verbose_name='Script'),
        ),
        migrations.AlterField(
            model_name='variable',
            name='var_name',
            field=models.CharField(help_text='Use {{ region }} or {{ jms_region }} in scripts and {{ jms_region }} in playbooks. Shell scripts can read target environment variables such as $HOME and $HTTP_PROXY.', max_length=1024, null=True, verbose_name='Variable name'),
        ),
        migrations.CreateModel(
            name='Credential',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=128, verbose_name='Name')),
                ('group', models.CharField(blank=True, default='', max_length=128, verbose_name='Group')),
                ('kind', models.CharField(choices=[('username_password', 'Username and password'), ('ssh_key', 'SSH private key'), ('git', 'Git'), ('http_token', 'HTTP token'), ('vault', 'Ansible Vault'), ('generic', 'Generic')], max_length=32, verbose_name='Kind')),
                ('inputs', common.db.fields.EncryptJsonDictTextField(blank=True, default=dict, verbose_name='Inputs')),
                ('injectors', models.JSONField(blank=True, default=dict, verbose_name='Injectors')),
                ('comment', models.CharField(blank=True, default='', max_length=1024, null=True, verbose_name='Comment')),
                ('creator', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL, verbose_name='Creator')),
                ('workspace', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='credentials', to='workspaces.workspace', verbose_name='Workspace')),
            ],
            options={
                'verbose_name': 'Credential',
                'ordering': ['name'],
                'unique_together': {('workspace', 'name')},
            },
        ),
        migrations.AddField(
            model_name='project',
            name='git_credential',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.RESTRICT, related_name='git_projects', to='ops.credential', verbose_name='Git credential'),
        ),
        migrations.CreateModel(
            name='Inventory',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('org_id', models.CharField(blank=True, db_index=True, default='', max_length=36, verbose_name='Organization')),
                ('name', models.CharField(max_length=128, verbose_name='Name')),
                ('definition', models.JSONField(blank=True, default=dict, verbose_name='Definition')),
                ('comment', models.CharField(blank=True, default='', max_length=1024, null=True, verbose_name='Comment')),
                ('creator', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL, verbose_name='Creator')),
                ('workspace', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='inventories', to='workspaces.workspace', verbose_name='Workspace')),
            ],
            options={
                'verbose_name': 'Inventory',
                'ordering': ['name'],
            },
        ),
        migrations.AddField(
            model_name='historicaljobtemplate',
            name='inventory',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='ops.inventory', verbose_name='Inventory'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='inventory',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.RESTRICT, related_name='job_templates', to='ops.inventory', verbose_name='Inventory'),
        ),
        migrations.CreateModel(
            name='InventoryCredential',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('credential', models.ForeignKey(on_delete=django.db.models.deletion.RESTRICT, related_name='inventory_links', to='ops.credential')),
                ('inventory', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='credential_links', to='ops.inventory')),
            ],
            options={
                'unique_together': {('inventory', 'credential')},
            },
        ),
        migrations.AddField(
            model_name='inventory',
            name='credentials',
            field=models.ManyToManyField(blank=True, related_name='inventories', through='ops.InventoryCredential', to='ops.credential', verbose_name='Credentials'),
        ),
        migrations.CreateModel(
            name='JobTemplateCredential',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('credential', models.ForeignKey(on_delete=django.db.models.deletion.RESTRICT, related_name='template_links', to='ops.credential')),
                ('job_template', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='credential_links', to='ops.jobtemplate')),
            ],
            options={
                'unique_together': {('job_template', 'credential')},
            },
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='credentials',
            field=models.ManyToManyField(blank=True, related_name='job_templates', through='ops.JobTemplateCredential', to='ops.credential', verbose_name='Credentials'),
        ),
        migrations.CreateModel(
            name='ResourceRevision',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('comment', models.TextField(blank=True, default='', verbose_name='Comment')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('resource_type', models.CharField(choices=[('script', 'Script'), ('project', 'Playbook project'), ('job_template', 'Job'), ('inventory', 'Inventory')], max_length=32, verbose_name='Resource type')),
                ('resource_id', models.UUIDField(db_index=True, verbose_name='Resource')),
                ('version', models.PositiveIntegerField(verbose_name='Version')),
                ('content', models.JSONField(default=dict, verbose_name='Content')),
                ('content_hash', models.CharField(max_length=64, verbose_name='Content hash')),
                ('changelog', models.TextField(blank=True, default='', verbose_name='Changelog')),
                ('file_stats', models.JSONField(blank=True, default=dict, verbose_name='File stats')),
                ('creator', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Creator')),
            ],
            options={
                'verbose_name': 'Resource revision',
                'ordering': ['resource_type', 'resource_id', '-version'],
                'unique_together': {('resource_type', 'resource_id', 'version')},
            },
        ),
        migrations.AddField(
            model_name='inventory',
            name='latest_revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='ops.resourcerevision', verbose_name='Latest revision'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='inventory_revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='ops.resourcerevision', verbose_name='Inventory revision'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='project_revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='ops.resourcerevision', verbose_name='Project revision'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='script_revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='ops.resourcerevision', verbose_name='Script revision'),
        ),
        migrations.AddField(
            model_name='jobexecution',
            name='template_revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='ops.resourcerevision', verbose_name='Template revision'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='latest_revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='ops.resourcerevision', verbose_name='Latest revision'),
        ),
        migrations.AddField(
            model_name='project',
            name='latest_revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='ops.resourcerevision', verbose_name='Latest revision'),
        ),
        migrations.AddField(
            model_name='script',
            name='latest_revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='ops.resourcerevision', verbose_name='Latest revision'),
        ),
        migrations.CreateModel(
            name='VariableSet',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=128, verbose_name='Name')),
                ('group', models.CharField(blank=True, default='', max_length=128, verbose_name='Group')),
                ('variables', models.JSONField(blank=True, default=list, verbose_name='Variables')),
                ('secret_values', common.db.fields.EncryptJsonDictTextField(blank=True, default=dict, verbose_name='Secret values')),
                ('comment', models.CharField(blank=True, default='', max_length=1024, null=True, verbose_name='Comment')),
                ('creator', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL, verbose_name='Creator')),
                ('workspace', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='variable_sets', to='workspaces.workspace', verbose_name='Workspace')),
            ],
            options={
                'verbose_name': 'Variable set',
                'ordering': ['name'],
                'unique_together': {('workspace', 'name')},
            },
        ),
        migrations.CreateModel(
            name='JobTemplateVariableSet',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('order', models.PositiveIntegerField(default=0)),
                ('job_template', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='variable_set_links', to='ops.jobtemplate')),
                ('variable_set', models.ForeignKey(on_delete=django.db.models.deletion.RESTRICT, related_name='template_links', to='ops.variableset')),
            ],
            options={
                'ordering': ['order'],
                'unique_together': {('job_template', 'variable_set')},
            },
        ),
        migrations.CreateModel(
            name='InventoryVariableSet',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('order', models.PositiveIntegerField(default=0)),
                ('inventory', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='variable_set_links', to='ops.inventory')),
                ('variable_set', models.ForeignKey(on_delete=django.db.models.deletion.RESTRICT, related_name='inventory_links', to='ops.variableset')),
            ],
            options={
                'ordering': ['order'],
                'unique_together': {('inventory', 'variable_set')},
            },
        ),
        migrations.AddField(
            model_name='inventory',
            name='variable_sets',
            field=models.ManyToManyField(blank=True, related_name='inventories', through='ops.InventoryVariableSet', to='ops.variableset', verbose_name='Variable sets'),
        ),
        migrations.AddField(
            model_name='jobtemplate',
            name='variable_sets',
            field=models.ManyToManyField(blank=True, related_name='job_templates', through='ops.JobTemplateVariableSet', to='ops.variableset', verbose_name='Variable sets'),
        ),
        migrations.CreateModel(
            name='JobExecutionHost',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('host', models.CharField(max_length=255, verbose_name='Host')),
                ('address', models.CharField(blank=True, default='', max_length=1024, verbose_name='Address')),
                ('status', models.CharField(choices=[('timeout', 'Timeout'), ('ok', 'OK'), ('changed', 'Changed'), ('failed', 'Failed'), ('unreachable', 'Unreachable'), ('skipped', 'Skipped')], default='ok', max_length=16, verbose_name='Status')),
                ('ok', models.PositiveIntegerField(default=0, verbose_name='OK')),
                ('changed', models.PositiveIntegerField(default=0, verbose_name='Changed')),
                ('failures', models.PositiveIntegerField(default=0, verbose_name='Failed')),
                ('dark', models.PositiveIntegerField(default=0, verbose_name='Unreachable')),
                ('skipped', models.PositiveIntegerField(default=0, verbose_name='Skipped')),
                ('rescued', models.PositiveIntegerField(default=0, verbose_name='Rescued')),
                ('ignored', models.PositiveIntegerField(default=0, verbose_name='Ignored')),
                ('date_start', models.DateTimeField(blank=True, null=True, verbose_name='Date start')),
                ('date_finished', models.DateTimeField(blank=True, null=True, verbose_name='Date finished')),
                ('duration', models.FloatField(blank=True, null=True, verbose_name='Duration')),
                ('error', models.TextField(blank=True, default='', verbose_name='Error')),
                ('tasks', models.JSONField(blank=True, default=list, verbose_name='Tasks')),
                ('tasks_dropped', models.PositiveIntegerField(default=0, verbose_name='Tasks not recorded')),
                ('asset', models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.SET_NULL, to='assets.asset', verbose_name='Asset')),
                ('execution', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='hosts', to='ops.jobexecution', verbose_name='Execution')),
            ],
            options={
                'verbose_name': 'Job execution host',
                'ordering': ('host',),
                'indexes': [models.Index(fields=['execution', 'status'], name='ops_jobexec_executi_8ff7c6_idx')],
            },
        ),
        migrations.CreateModel(
            name='LibraryItem',
            fields=[
                ('created_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Created by')),
                ('updated_by', models.CharField(blank=True, max_length=128, null=True, verbose_name='Updated by')),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Date created')),
                ('date_updated', models.DateTimeField(auto_now=True, verbose_name='Date updated')),
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=128, verbose_name='Name')),
                ('resource_type', models.CharField(choices=[('script', 'Script'), ('project', 'Playbook project'), ('job_template', 'Job')], max_length=16, verbose_name='Resource type')),
                ('comment', models.TextField(blank=True, default='', verbose_name='Comment')),
                ('content', models.JSONField(default=dict, verbose_name='Content')),
                ('source_id', models.UUIDField(blank=True, null=True, verbose_name='Source')),
                ('source_revision', models.PositiveIntegerField(blank=True, null=True, verbose_name='Source revision')),
                ('copies', models.IntegerField(default=0, verbose_name='Copies')),
                ('publisher', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Publisher')),
                ('source_workspace', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='workspaces.workspace', verbose_name='Source workspace')),
            ],
            options={
                'verbose_name': 'Template market item',
                'ordering': ['name'],
                'unique_together': {('resource_type', 'name')},
            },
        ),
        migrations.AlterUniqueTogether(
            name='inventory',
            unique_together={('org_id', 'workspace', 'name')},
        ),
        migrations.AlterUniqueTogether(
            name='jobtemplate',
            unique_together={('name', 'org_id', 'workspace', 'type')},
        ),
        migrations.AlterUniqueTogether(
            name='project',
            unique_together={('workspace', 'name')},
        ),
        migrations.AlterUniqueTogether(
            name='script',
            unique_together={('workspace', 'name')},
        ),
    ]
