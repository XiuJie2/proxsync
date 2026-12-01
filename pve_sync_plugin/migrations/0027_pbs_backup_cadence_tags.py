from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pve_sync_plugin", "0026_veeam_in_job"),
    ]

    operations = [
        migrations.AddField(
            model_name="pvepluginsettings",
            name="backup_tag_daily",
            field=models.CharField(
                blank=True,
                default="Online",
                max_length=50,
                help_text="VM 標籤：與監控標籤同時存在時，此 VM 需要每日備份（每日提醒一次逾期）",
            ),
        ),
        migrations.AddField(
            model_name="pvepluginsettings",
            name="backup_tag_weekly",
            field=models.CharField(
                blank=True,
                default="Beta",
                max_length=50,
                help_text="VM 標籤：與監控標籤同時存在時，此 VM 需要每週備份（每週提醒一次逾期）",
            ),
        ),
        migrations.AddField(
            model_name="pvepluginsettings",
            name="backup_overdue_days_pbs_daily",
            field=models.PositiveIntegerField(
                default=1,
                help_text="每日備份 VM（監控標籤 + 每日標籤）超過幾天沒有新備份視為逾期（0 = 不檢查）",
            ),
        ),
        migrations.AlterField(
            model_name="pvepluginsettings",
            name="backup_watch_tag",
            field=models.CharField(
                blank=True,
                default="0N",
                max_length=50,
                help_text=(
                    "VM 標籤：PBS 備份監控的必要標籤，須再搭配下方的每日或每週標籤其中之一才會被監控"
                    "（留空則停用備份逾期監控）"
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
                help_text="VM 標籤：有此標籤的 VM 一律忽略備份逾期檢查（不需要備份），優先於每日/每週標籤",
            ),
        ),
        migrations.AlterField(
            model_name="pvepluginsettings",
            name="backup_overdue_days_pbs",
            field=models.PositiveIntegerField(
                default=7,
                help_text="每週備份 VM（監控標籤 + 每週標籤）超過幾天沒有新備份視為逾期（0 = 不檢查）",
            ),
        ),
    ]
