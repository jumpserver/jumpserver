# Workspaces move to their own app. Rename the tables first, while the
# models are still part of the ops state; workspaces.0001_initial then
# takes over the models without touching the database.
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('ops', '0019_workspace_data'),
    ]

    operations = [
        migrations.AlterModelTable(name='workspace', table='workspaces_workspace'),
        migrations.AlterModelTable(name='workspacemember', table='workspaces_workspacemember'),
        migrations.AlterModelTable(name='workspaceassetgrant', table='workspaces_workspaceassetgrant'),
        migrations.AlterModelTable(name='workspaceassetrequest', table='workspaces_workspaceassetrequest'),
        migrations.AlterModelTable(
            name='workspaceassetautoapprovalrule', table='workspaces_workspaceassetautoapprovalrule',
        ),
    ]
