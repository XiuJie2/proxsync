from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pve_sync_plugin", "0029_pbs_cadence_tags_m2m"),
    ]

    operations = [
        migrations.RenameField(
            model_name="pvepluginsettings",
            old_name="telegram_bot_token",
            new_name="discord_bot_token",
        ),
        migrations.RenameField(
            model_name="pvepluginsettings",
            old_name="telegram_chat_id",
            new_name="discord_channel_id",
        ),
        migrations.RenameField(
            model_name="pvepluginsettings",
            old_name="telegram_chat_id_backup",
            new_name="discord_channel_id_backup",
        ),
        migrations.AlterField(
            model_name="pvepluginsettings",
            name="discord_channel_id_backup",
            field=models.CharField(
                blank=True,
                max_length=100,
                help_text="備份異常通知專用頻道（留空則沿用上方的一般通知 Channel ID）",
            ),
        ),
        migrations.AlterField(
            model_name="pveclusterconfig",
            name="notify_on_sync",
            field=models.BooleanField(
                default=True,
                help_text="同步時是否發送 Discord 通知（含同步開始/完成、漂移偵測等）",
            ),
        ),
    ]
