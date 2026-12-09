"""PBS cluster scope moves from the global PBS backup settings to each PBS server.

Every existing PBS server starts with the clusters that were chosen globally
(all clusters when none were chosen, which used to mean "all"), so nothing
changes until a server is edited.
"""

from django.db import migrations, models


def copy_global_to_servers(apps, schema_editor):
    PvePluginSettings = apps.get_model("pve_sync_plugin", "PvePluginSettings")
    PbsServerConfig = apps.get_model("pve_sync_plugin", "PbsServerConfig")
    Cluster = apps.get_model("virtualization", "Cluster")
    settings = PvePluginSettings.objects.filter(pk=1).first()
    cluster_ids = list(settings.backup_clusters_pbs.values_list("pk", flat=True)) if settings else []
    if not cluster_ids:
        cluster_ids = list(Cluster.objects.values_list("pk", flat=True))
    for server in PbsServerConfig.objects.all():
        server.backup_clusters.set(cluster_ids)


def copy_servers_to_global(apps, schema_editor):
    """Reverse: the global setting gets the clusters of every server together."""
    PvePluginSettings = apps.get_model("pve_sync_plugin", "PvePluginSettings")
    PbsServerConfig = apps.get_model("pve_sync_plugin", "PbsServerConfig")
    settings = PvePluginSettings.objects.filter(pk=1).first()
    if settings is None:
        return
    cluster_ids = set()
    for server in PbsServerConfig.objects.all():
        cluster_ids |= set(server.backup_clusters.values_list("pk", flat=True))
    settings.backup_clusters_pbs.set(cluster_ids)


class Migration(migrations.Migration):

    dependencies = [
        ("pve_sync_plugin", "0030_telegram_to_discord"),
        ("virtualization", "0052_gfk_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="pbsserverconfig",
            name="backup_clusters",
            field=models.ManyToManyField(
                blank=True,
                related_name="+",
                to="virtualization.cluster",
                help_text=(
                    "這台 PBS 負責備份的 PVE 叢集（可複選）。逾期檢查只看這些叢集的 VM，"
                    "同步時也只把備份對應到這些叢集的 VM（不同叢集 VMID 重複時才對得準）；"
                    "不選 = 不檢查任何叢集（備份仍會同步記錄）"
                ),
            ),
        ),
        migrations.RunPython(copy_global_to_servers, copy_servers_to_global),
        migrations.RemoveField(
            model_name="pvepluginsettings",
            name="backup_clusters_pbs",
        ),
    ]
