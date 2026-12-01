from django.db import migrations, models


def copy_global_tags_to_pbs_servers(apps, schema_editor):
    """The daily/weekly cadence tags used to be one global setting; now each
    PBS server names its own. Seed every existing server with the previous
    global values so monitoring behavior does not change on upgrade."""
    PvePluginSettings = apps.get_model("pve_sync_plugin", "PvePluginSettings")
    PbsServerConfig = apps.get_model("pve_sync_plugin", "PbsServerConfig")

    settings_obj = PvePluginSettings.objects.filter(pk=1).first()
    daily_tag = getattr(settings_obj, "backup_tag_daily", "") if settings_obj else ""
    weekly_tag = getattr(settings_obj, "backup_tag_weekly", "") if settings_obj else ""
    if daily_tag or weekly_tag:
        PbsServerConfig.objects.update(
            backup_tag_daily=daily_tag or "",
            backup_tag_weekly=weekly_tag or "",
        )


class Migration(migrations.Migration):

    dependencies = [
        ("pve_sync_plugin", "0027_pbs_backup_cadence_tags"),
    ]

    operations = [
        migrations.AddField(
            model_name="pbsserverconfig",
            name="backup_tag_daily",
            field=models.CharField(
                blank=True,
                max_length=50,
                help_text="VM 標籤：與監控標籤（Settings 頁）同時存在時，此 VM 在本伺服器上需要每日備份",
            ),
        ),
        migrations.AddField(
            model_name="pbsserverconfig",
            name="backup_tag_weekly",
            field=models.CharField(
                blank=True,
                max_length=50,
                help_text="VM 標籤：與監控標籤（Settings 頁）同時存在時，此 VM 在本伺服器上需要每週備份",
            ),
        ),
        migrations.AddField(
            model_name="pbsserverconfig",
            name="backup_tag_monthly",
            field=models.CharField(
                blank=True,
                max_length=50,
                help_text="VM 標籤：與監控標籤（Settings 頁）同時存在時，此 VM 在本伺服器上需要每月備份",
            ),
        ),
        migrations.RunPython(copy_global_tags_to_pbs_servers, migrations.RunPython.noop),
        migrations.AddField(
            model_name="pvepluginsettings",
            name="backup_overdue_days_pbs_monthly",
            field=models.PositiveIntegerField(
                default=31,
                help_text="每月備份 VM（監控標籤 + 每月標籤）超過幾天沒有新備份視為逾期（0 = 不檢查）",
            ),
        ),
        migrations.RemoveField(
            model_name="pvepluginsettings",
            name="backup_tag_daily",
        ),
        migrations.RemoveField(
            model_name="pvepluginsettings",
            name="backup_tag_weekly",
        ),
        migrations.AlterField(
            model_name="pvepluginsettings",
            name="backup_watch_tag",
            field=models.CharField(
                blank=True,
                default="0N",
                max_length=50,
                help_text=(
                    "VM 標籤：PBS 備份監控的必要標籤，須再搭配該 PBS 伺服器設定的每日/每週/每月標籤其中之一"
                    "才會被監控（留空則停用備份逾期監控）。每日/每週/每月標籤請到各 PBS 伺服器的設定頁編輯。"
                ),
            ),
        ),
        migrations.AlterField(
            model_name="pvepluginsettings",
            name="backup_ignore_tag",
            field=models.CharField(
                blank=True,
                default="NO-Backup",
                max_length=50,
                help_text="VM 標籤：有此標籤的 VM 一律忽略備份逾期檢查（不需要備份），優先於每日/每週/每月標籤",
            ),
        ),
    ]
