from django.db import migrations, models
from django.utils.text import slugify


def migrate_tag_strings_to_m2m(apps, schema_editor):
    """Each PBS server used to name one daily/weekly/monthly tag as plain
    text; turn that into a selection of real NetBox tags (creating them if
    they don't already exist) so the admin can pick from/extend the same
    list used everywhere else in NetBox."""
    PbsServerConfig = apps.get_model("pve_sync_plugin", "PbsServerConfig")
    Tag = apps.get_model("extras", "Tag")

    field_map = (
        ("backup_tag_daily", "backup_tags_daily"),
        ("backup_tag_weekly", "backup_tags_weekly"),
        ("backup_tag_monthly", "backup_tags_monthly"),
    )
    for server in PbsServerConfig.objects.all():
        for old_field, new_field in field_map:
            name = (getattr(server, old_field, "") or "").strip()
            if not name:
                continue
            tag = Tag.objects.filter(name__iexact=name).first()
            if tag is None:
                base_slug = slugify(name)[:100] or "tag"
                slug = base_slug
                suffix = 1
                while Tag.objects.filter(slug=slug).exists():
                    suffix += 1
                    slug = f"{base_slug}-{suffix}"[:100]
                tag = Tag.objects.create(name=name, slug=slug)
            getattr(server, new_field).add(tag)


class Migration(migrations.Migration):

    dependencies = [
        ("pve_sync_plugin", "0028_pbs_server_cadence_tags"),
        ("extras", "0138_customfieldchoiceset_choice_colors"),
    ]

    operations = [
        migrations.AddField(
            model_name="pbsserverconfig",
            name="backup_tags_daily",
            field=models.ManyToManyField(
                blank=True,
                related_name="+",
                to="extras.tag",
                help_text=(
                    "VM 標籤（可複選）：與監控標籤（Settings 頁）同時存在時，此 VM 在本伺服器上需要每日備份；"
                    "未選擇任何標籤則不檢查每日備份"
                ),
            ),
        ),
        migrations.AddField(
            model_name="pbsserverconfig",
            name="backup_tags_weekly",
            field=models.ManyToManyField(
                blank=True,
                related_name="+",
                to="extras.tag",
                help_text=(
                    "VM 標籤（可複選）：與監控標籤（Settings 頁）同時存在時，此 VM 在本伺服器上需要每週備份；"
                    "未選擇任何標籤則不檢查每週備份"
                ),
            ),
        ),
        migrations.AddField(
            model_name="pbsserverconfig",
            name="backup_tags_monthly",
            field=models.ManyToManyField(
                blank=True,
                related_name="+",
                to="extras.tag",
                help_text=(
                    "VM 標籤（可複選）：與監控標籤（Settings 頁）同時存在時，此 VM 在本伺服器上需要每月備份；"
                    "未選擇任何標籤則不檢查每月備份"
                ),
            ),
        ),
        migrations.RunPython(migrate_tag_strings_to_m2m, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="pbsserverconfig",
            name="backup_tag_daily",
        ),
        migrations.RemoveField(
            model_name="pbsserverconfig",
            name="backup_tag_weekly",
        ),
        migrations.RemoveField(
            model_name="pbsserverconfig",
            name="backup_tag_monthly",
        ),
    ]
