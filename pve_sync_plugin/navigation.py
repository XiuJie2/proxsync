"""Navigation items exposed under NetBox's Plugins menu."""

from netbox.plugins import PluginMenu, PluginMenuButton, PluginMenuItem

from netbox.choices import ButtonColorChoices


dashboard_item = PluginMenuItem(
    link="plugins:pve_sync_plugin:dashboard",
    link_text="Dashboard",
    buttons=(
        PluginMenuButton(
            "plugins:pve_sync_plugin:trigger-sync",
            "Run sync",
            "mdi mdi-sync",
            ButtonColorChoices.GREEN,
        ),
    ),
)

jobs_item = PluginMenuItem(
    link="plugins:pve_sync_plugin:pvesyncjob_list",
    link_text="Sync Jobs",
)

events_item = PluginMenuItem(
    link="plugins:pve_sync_plugin:pvewebhookevent_list",
    link_text="Webhook Events",
)

drift_events_item = PluginMenuItem(
    link="plugins:pve_sync_plugin:pvedriftevent_list",
    link_text="Drift Events",
)

settings_item = PluginMenuItem(
    link="plugins:pve_sync_plugin:settings",
    link_text="Settings",
)


vm_provisioning_item = PluginMenuItem(
    link="plugins:pve_sync_plugin:vmprovisioninglog_list",
    link_text="VM 佈建",
)

vm_task_log_item = PluginMenuItem(
    link="plugins:pve_sync_plugin:pvevmtasklog_list",
    link_text="VM 操作記錄",
)

# Reached from the dashboard instead of the menu: the PVE cluster / PBS / Veeam
# server lists (card titles), the backup status lists (overdue and per-server
# counts) and the PBS/Veeam backup settings pages (cog buttons).
menu = PluginMenu(
    label="Proxmox Sync",
    groups=(
        (
            "Overview",
            (dashboard_item,),
        ),
        (
            "Sync & Operations",
            (jobs_item, events_item, drift_events_item),
        ),
        (
            "VM Operations",
            (vm_provisioning_item, vm_task_log_item),
        ),
        (
            "Configuration",
            (settings_item,),
        ),
    ),
    icon_class="mdi mdi-hexagon-multiple",
)
