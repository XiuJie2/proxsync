"""Repair VM task logs that were labelled with another cluster's VM name.

sync_vm_tasks used to look VM names up by VMID across every cluster, so when
two PVE clusters reuse a VMID a log could get the other cluster's VM name.
Only logs whose name belongs to a same-VMID VM in a *different* cluster (and
not to the VM in their own cluster) are touched; names that differ because a VM
was renamed later are history and stay as they are.
"""

from django.db import migrations


def fix_names(apps, schema_editor):
    PveClusterConfig = apps.get_model("pve_sync_plugin", "PveClusterConfig")
    PveVmTaskLog = apps.get_model("pve_sync_plugin", "PveVmTaskLog")
    VirtualMachine = apps.get_model("virtualization", "VirtualMachine")

    cluster_ids = dict(
        PveClusterConfig.objects.exclude(netbox_cluster_id=None).values_list("name", "netbox_cluster_id")
    )
    if len(cluster_ids) < 2:
        return

    # (vmid, netbox cluster id) → names of NetBox VMs with that VMID in that cluster
    names = {}
    for serial, cluster_id, name in VirtualMachine.objects.filter(
        cluster_id__in=cluster_ids.values()
    ).exclude(serial="").values_list("serial", "cluster_id", "name"):
        if serial.isdigit():
            names.setdefault((int(serial), cluster_id), set()).add(name)

    for log in PveVmTaskLog.objects.filter(cluster_name__in=cluster_ids).iterator():
        own_id = cluster_ids[log.cluster_name]
        own = names.get((log.vmid, own_id), set())
        if log.vm_name in own:
            continue
        foreign = any(
            log.vm_name in names.get((log.vmid, cid), ())
            for cid in cluster_ids.values()
            if cid != own_id
        )
        if not foreign:
            continue
        new_name = sorted(own)[0] if len(own) == 1 else f"VM-{log.vmid}"
        PveVmTaskLog.objects.filter(pk=log.pk).update(vm_name=new_name)


class Migration(migrations.Migration):

    dependencies = [
        ("pve_sync_plugin", "0032_remove_backup_watch_tag"),
        ("virtualization", "__first__"),
    ]

    operations = [
        migrations.RunPython(fix_names, migrations.RunPython.noop),
    ]
