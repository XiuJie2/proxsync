import logging

from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from netbox.views import generic
from netbox.object_actions import BulkDelete
from dcim.models import Device
from virtualization.models import VirtualMachine

import json

logger = logging.getLogger(__name__)
import hmac
import hashlib

from netbox.context import current_request as _nb_current_request

from .filtersets import (
    PbsBackupStatusFilterSet,
    PbsServerConfigFilterSet,
    PveBackupStatusFilterSet,
    PveClusterConfigFilterSet,
    PveDriftEventFilterSet,
    PveSyncJobFilterSet,
    PveVmTaskLogFilterSet,
    PveWebhookEventFilterSet,
    VeeamBackupStatusFilterSet,
    VeeamServerConfigFilterSet,
)
from .forms import (
    PbsBackupSettingsForm,
    VeeamBackupSettingsForm,
    PbsBackupStatusFilterForm,
    PbsServerConfigFilterForm,
    PbsServerConfigForm,
    PveClusterConfigFilterForm,
    PveClusterConfigForm,
    PveDriftEventFilterForm,
    PvePluginSettingsForm,
    PveSyncJobFilterForm,
    PveWebhookEventFilterForm,
    VeeamBackupStatusFilterForm,
    VeeamServerConfigFilterForm,
    VeeamServerConfigForm,
)
from .models import (
    PbsBackupStatus,
    PbsServerConfig,
    PveBackupStatus,
    PveClusterConfig,
    PveDriftEvent,
    PvePluginSettings,
    PveSyncJob,
    PveVmTaskLog,
    PveWebhookEvent,
    VeeamBackupStatus,
    VeeamServerConfig,
    VmProvisioningLog,
)
from .tables import (
    PbsBackupStatusTable,
    PbsServerConfigTable,
    PveBackupStatusTable,
    PveClusterConfigTable,
    PveDriftEventTable,
    PveSyncJobTable,
    PveVmTaskLogTable,
    PveWebhookEventTable,
    VeeamBackupStatusTable,
    VeeamServerConfigTable,
    VmProvisioningLogTable,
)
from .backup_alerts import monitored_vms, pbs_alert_vms, veeam_alert_count, veeam_alert_q
from .tasks import enqueue_webhook_event
from .utils import get_plugin_config, get_threshold
from .view_helpers import (
    create_and_enqueue_sync_job,
    has_active_sync_job,
    resolve_cluster_name_for_vm,
)


# ============================================================================
# Dashboard
# ============================================================================

class DashboardView(PermissionRequiredMixin, View):
    """Main plugin dashboard with recent jobs, alerts, and quick actions."""

    permission_required = "pve_sync_plugin.view_pvesyncjob"

    def get(self, request):
        clusters = PveClusterConfig.objects.filter(enabled=True).select_related("netbox_cluster", "netbox_site")
        pbs_overdue_days_daily = get_threshold("backup_overdue_days_pbs_daily")
        pbs_overdue_days_weekly = get_threshold("backup_overdue_days_pbs")
        pbs_overdue_days_monthly = get_threshold("backup_overdue_days_pbs_monthly")
        # Overdue counts only cover VMs monitored for PBS backups; each
        # server's own stale count uses only that server's own daily/weekly/
        # monthly tags (PbsBackupStatus.is_stale) — not any other server's.
        monitored_pbs_vm_ids = set(monitored_vms("pbs").values_list("pk", flat=True))
        pbs_servers = PbsServerConfig.objects.filter(enabled=True).select_related(
            "netbox_site", "netbox_device"
        ).prefetch_related("backup_statuses__vm__tags")
        for pbs in pbs_servers:
            statuses = list(pbs.backup_statuses.all())
            pbs.vm_count = len(statuses)
            pbs.vm_stale_count = 0
            for status in statuses:
                status.server = pbs
                if status.vm_id in monitored_pbs_vm_ids and status.is_stale:
                    pbs.vm_stale_count += 1
            # Datastores the last sync could not read (the sync itself still succeeds).
            last_job = (
                PveSyncJob.objects.filter(cluster_name=f"pbs:{pbs.name}", status="success")
                .order_by("-start_time")
                .only("details")
                .first()
            )
            pbs.backup_errors = (last_job.details or {}).get("backup_errors", []) if last_job else []
        veeam_overdue_days = get_threshold("backup_overdue_days_veeam")
        veeam_servers = VeeamServerConfig.objects.filter(enabled=True).select_related(
            "netbox_device", "netbox_vm"
        ).annotate(
            vm_count=Count("backup_statuses", distinct=True),
            vm_problem_count=Count(
                "backup_statuses",
                filter=veeam_alert_q("backup_statuses__"),
                distinct=True,
            ),
        )

        # Collect all NetBox cluster IDs linked to enabled PVE configs
        nb_cluster_ids = [c.netbox_cluster_id for c in clusters if c.netbox_cluster_id]

        # Node stats (devices inside PVE clusters)
        node_qs = Device.objects.filter(cluster__id__in=nb_cluster_ids) if nb_cluster_ids else Device.objects.none()
        total_nodes = node_qs.count()
        online_nodes = node_qs.filter(status='active').count()
        offline_nodes = total_nodes - online_nodes

        # VM stats across all PVE clusters
        vm_qs = VirtualMachine.objects.filter(cluster__id__in=nb_cluster_ids) if nb_cluster_ids else VirtualMachine.objects.none()
        vm_stats = vm_qs.aggregate(
            total=Count("id"),
            running=Count("id", filter=Q(status="active")),
            stopped=Count("id", filter=Q(status="offline")),
            staged=Count("id", filter=Q(status="staged")),
        )

        # Per-cluster node & VM counts for the clusters table
        cluster_stats = {}
        if nb_cluster_ids:
            for row in Device.objects.filter(cluster__id__in=nb_cluster_ids).values("cluster_id").annotate(
                total=Count("id"), online=Count("id", filter=Q(status="active"))
            ):
                cluster_stats[row["cluster_id"]] = {"nodes": row["total"], "nodes_online": row["online"]}
            for row in VirtualMachine.objects.filter(cluster__id__in=nb_cluster_ids).values("cluster_id").annotate(
                total=Count("id"), running=Count("id", filter=Q(status="active"))
            ):
                cid = row["cluster_id"]
                cluster_stats.setdefault(cid, {})
                cluster_stats[cid]["vms"] = row["total"]
                cluster_stats[cid]["vms_running"] = row["running"]

        # Attach stats to each cluster object for easy template access
        for c in clusters:
            s = cluster_stats.get(c.netbox_cluster_id, {})
            c.stat_nodes = s.get("nodes", 0)
            c.stat_nodes_online = s.get("nodes_online", 0)
            c.stat_vms = s.get("vms", 0)
            c.stat_vms_running = s.get("vms_running", 0)

        # Alerts
        pending_webhooks = PveWebhookEvent.objects.filter(processed=False).count()
        # Only VMs that actually get alerted (monitoring tag, not ignored).
        # Link to the VMs themselves: a VM never backed up has no
        # PveBackupStatus row, so a backup-status list would leave it out.
        backup_alert_vm_ids = list(pbs_alert_vms().values_list("pk", flat=True))
        backup_alerts = len(backup_alert_vm_ids)
        veeam_backup_alerts = veeam_alert_count()
        offline_node_list = (
            node_qs.exclude(status="active")
            .select_related("cluster")
            .order_by("name")
        ) if nb_cluster_ids else Device.objects.none()

        # Recent jobs (last 10 only — full history has its own list page)
        recent_jobs = PveSyncJob.objects.order_by("-start_time")[:10]

        webhook_url = request.build_absolute_uri(reverse("plugins:pve_sync_plugin:webhook"))

        context = {
            "clusters": clusters,
            "pbs_servers": pbs_servers,
            "veeam_servers": veeam_servers,
            "veeam_backup_alerts": veeam_backup_alerts,
            "pbs_overdue_days_daily": pbs_overdue_days_daily,
            "pbs_overdue_days_weekly": pbs_overdue_days_weekly,
            "pbs_overdue_days_monthly": pbs_overdue_days_monthly,
            "veeam_overdue_days": veeam_overdue_days,
            "total_nodes": total_nodes,
            "online_nodes": online_nodes,
            "offline_nodes": offline_nodes,
            "total_vms": vm_stats["total"],
            "running_vms": vm_stats["running"],
            "stopped_vms": vm_stats["stopped"],
            "staged_vms": vm_stats["staged"],
            "pending_webhooks": pending_webhooks,
            "backup_alerts": backup_alerts,
            "backup_alert_vm_query": "&".join(f"id={pk}" for pk in backup_alert_vm_ids),
            "offline_node_list": offline_node_list,
            "recent_jobs": recent_jobs,
            "webhook_url": webhook_url,
        }
        return render(request, "pve_sync/dashboard.html", context)


# ============================================================================
# PveSyncJob Views
# ============================================================================

class PveSyncJobListView(generic.ObjectListView):
    queryset = PveSyncJob.objects.all()
    table = PveSyncJobTable
    filterset = PveSyncJobFilterSet
    filterset_form = PveSyncJobFilterForm


class PveSyncJobView(generic.ObjectView):
    queryset = PveSyncJob.objects.all()
    template_name = "pve_sync/pvesyncjob.html"


class PveSyncJobDeleteView(generic.ObjectDeleteView):
    queryset = PveSyncJob.objects.all()


class PveSyncJobBulkDeleteView(generic.BulkDeleteView):
    queryset = PveSyncJob.objects.all()
    table = PveSyncJobTable


# ============================================================================
# PveWebhookEvent Views
# ============================================================================

class PveWebhookEventListView(generic.ObjectListView):
    queryset = PveWebhookEvent.objects.all()
    table = PveWebhookEventTable
    filterset = PveWebhookEventFilterSet
    filterset_form = PveWebhookEventFilterForm


class PveWebhookEventView(generic.ObjectView):
    queryset = PveWebhookEvent.objects.all()
    template_name = "pve_sync/pvewebhookevent.html"


class PveWebhookEventDeleteView(generic.ObjectDeleteView):
    queryset = PveWebhookEvent.objects.all()


class PveWebhookEventBulkDeleteView(generic.BulkDeleteView):
    queryset = PveWebhookEvent.objects.all()
    table = PveWebhookEventTable


# ============================================================================
# PveClusterConfig Views
# ============================================================================

class PveClusterConfigListView(generic.ObjectListView):
    queryset = PveClusterConfig.objects.select_related(
        "netbox_site", "netbox_cluster_type", "netbox_cluster"
    )
    table = PveClusterConfigTable
    filterset = PveClusterConfigFilterSet
    filterset_form = PveClusterConfigFilterForm


class PveClusterConfigView(generic.ObjectView):
    queryset = PveClusterConfig.objects.all()
    template_name = "pve_sync/pveclusterconfig.html"


class PveClusterConfigEditView(generic.ObjectEditView):
    queryset = PveClusterConfig.objects.all()
    form = PveClusterConfigForm


class PveClusterConfigDeleteView(generic.ObjectDeleteView):
    queryset = PveClusterConfig.objects.all()


class PveClusterConfigBulkDeleteView(generic.BulkDeleteView):
    queryset = PveClusterConfig.objects.all()
    table = PveClusterConfigTable


# ============================================================================
# PbsServerConfig Views
# ============================================================================

class PbsServerConfigListView(generic.ObjectListView):
    queryset = PbsServerConfig.objects.select_related("netbox_site")
    table = PbsServerConfigTable
    filterset = PbsServerConfigFilterSet
    filterset_form = PbsServerConfigFilterForm


class PbsServerConfigView(generic.ObjectView):
    queryset = PbsServerConfig.objects.all()
    template_name = "pve_sync/pbsserverconfig.html"

    def get_extra_context(self, request, instance):
        last_job = (
            PveSyncJob.objects.filter(cluster_name=f"pbs:{instance.name}", status="success")
            .order_by("-start_time")
            .first()
        )
        statuses = PbsBackupStatus.objects.filter(server=instance)
        return {
            "backup_vm_count": statuses.count(),
            "backup_stale_count": PbsBackupStatusFilterSet(
                {"stale": True, "monitored": True}, statuses
            ).qs.count(),
            "backup_errors": (last_job.details or {}).get("backup_errors", []) if last_job else [],
            "last_backup_job": last_job,
        }


class PbsServerConfigEditView(generic.ObjectEditView):
    queryset = PbsServerConfig.objects.all()
    form = PbsServerConfigForm


class PbsServerConfigDeleteView(generic.ObjectDeleteView):
    queryset = PbsServerConfig.objects.all()


class PbsServerConfigBulkDeleteView(generic.BulkDeleteView):
    queryset = PbsServerConfig.objects.all()
    table = PbsServerConfigTable


class TriggerPbsSyncView(PermissionRequiredMixin, View):
    """Web GUI endpoint for manually triggering a PBS sync."""

    permission_required = "pve_sync_plugin.add_pvesyncjob"

    def post(self, request, pbs_pk):
        pbs = get_object_or_404(PbsServerConfig, pk=pbs_pk, enabled=True)
        cluster_name = f"pbs:{pbs.name}"

        if has_active_sync_job(cluster_name):
            messages.warning(request, f"PBS sync for {pbs.name} is already running.")
            return redirect(request.POST.get("return_url") or reverse("plugins:pve_sync_plugin:dashboard"))

        try:
            job = PveSyncJob.objects.create(
                cluster_name=cluster_name,
                status="pending",
                trigger="manual",
                triggered_by=request.user if request.user.is_authenticated else None,
                details={"pbs_server_id": pbs.pk, "pbs_server_name": pbs.name},
            )
            from .tasks import enqueue_pbs_sync
            enqueue_pbs_sync(job, pbs)
            messages.success(request, f"PBS sync for {pbs.name} queued as job #{job.id}.")
        except Exception as exc:
            messages.error(request, f"Unable to start PBS sync: {exc}")
        return redirect(
            request.POST.get("return_url") or reverse("plugins:pve_sync_plugin:dashboard")
        )


# ============================================================================
# Veeam Views
# ============================================================================

class VeeamServerConfigListView(generic.ObjectListView):
    queryset = VeeamServerConfig.objects.all()
    table = VeeamServerConfigTable
    filterset = VeeamServerConfigFilterSet
    filterset_form = VeeamServerConfigFilterForm


class VeeamServerConfigView(generic.ObjectView):
    queryset = VeeamServerConfig.objects.all()
    template_name = "pve_sync/veeamserverconfig.html"

    def get_extra_context(self, request, instance):
        from .veeam import parse_time

        statuses = instance.backup_statuses.select_related("vm")
        from .utils import get_threshold

        from .utils import veeam_not_run_hours

        jobs = [
            dict(
                job,
                start_dt=parse_time(job.get("start")),
                end_dt=parse_time(job.get("end")),
                not_run_hours=veeam_not_run_hours(job.get("name")),
            )
            for job in instance.job_summary or []
        ]
        return {
            "jobs": jobs,
            "veeam_overdue_days": get_threshold("backup_overdue_days_veeam"),
            "not_run_hours": get_threshold("veeam_job_not_run_hours"),
            "repo_free_percent": get_threshold("veeam_repo_free_percent"),
            "backup_count": statuses.count(),
            "problem_statuses": [s for s in statuses if s.has_problem],
        }


class VeeamServerConfigEditView(generic.ObjectEditView):
    queryset = VeeamServerConfig.objects.all()
    form = VeeamServerConfigForm


class VeeamServerConfigDeleteView(generic.ObjectDeleteView):
    queryset = VeeamServerConfig.objects.all()


class VeeamServerConfigBulkDeleteView(generic.BulkDeleteView):
    queryset = VeeamServerConfig.objects.all()
    table = VeeamServerConfigTable


class TriggerVeeamSyncView(PermissionRequiredMixin, View):
    """Web GUI endpoint for manually triggering a Veeam sync."""

    permission_required = "pve_sync_plugin.add_pvesyncjob"

    def post(self, request, veeam_pk):
        server = get_object_or_404(VeeamServerConfig, pk=veeam_pk, enabled=True)
        cluster_name = f"veeam:{server.name}"

        if has_active_sync_job(cluster_name):
            messages.warning(request, f"Veeam sync for {server.name} is already running.")
            return redirect(request.POST.get("return_url") or reverse("plugins:pve_sync_plugin:dashboard"))

        try:
            job = PveSyncJob.objects.create(
                cluster_name=cluster_name,
                status="pending",
                trigger="manual",
                triggered_by=request.user if request.user.is_authenticated else None,
                details={"veeam_server_id": server.pk, "veeam_server_name": server.name},
            )
            from .tasks import enqueue_veeam_sync
            enqueue_veeam_sync(job, server)
            messages.success(request, f"Veeam sync for {server.name} queued as job #{job.id}.")
        except Exception as exc:
            messages.error(request, f"Unable to start Veeam sync: {exc}")
        return redirect(
            request.POST.get("return_url") or reverse("plugins:pve_sync_plugin:dashboard")
        )


class PbsBackupStatusListView(generic.ObjectListView):
    queryset = PbsBackupStatus.objects.select_related("vm", "server")
    table = PbsBackupStatusTable
    filterset = PbsBackupStatusFilterSet
    filterset_form = PbsBackupStatusFilterForm


class PbsBackupStatusView(generic.ObjectView):
    queryset = PbsBackupStatus.objects.select_related("vm", "server")
    template_name = "pve_sync/pbsbackupstatus.html"


class PbsBackupStatusDeleteView(generic.ObjectDeleteView):
    queryset = PbsBackupStatus.objects.all()


class PbsBackupStatusBulkDeleteView(generic.BulkDeleteView):
    queryset = PbsBackupStatus.objects.all()
    table = PbsBackupStatusTable


class VeeamBackupStatusListView(generic.ObjectListView):
    queryset = VeeamBackupStatus.objects.select_related("vm", "server")
    table = VeeamBackupStatusTable
    filterset = VeeamBackupStatusFilterSet
    filterset_form = VeeamBackupStatusFilterForm


class VeeamBackupStatusView(generic.ObjectView):
    queryset = VeeamBackupStatus.objects.select_related("vm", "server")
    template_name = "pve_sync/veeambackupstatus.html"


class VeeamBackupStatusDeleteView(generic.ObjectDeleteView):
    queryset = VeeamBackupStatus.objects.all()


class VeeamBackupStatusBulkDeleteView(generic.BulkDeleteView):
    queryset = VeeamBackupStatus.objects.all()
    table = VeeamBackupStatusTable


# ============================================================================
# PveBackupStatus Views
# ============================================================================

class PveBackupStatusListView(generic.ObjectListView):
    queryset = PveBackupStatus.objects.select_related("vm")
    table = PveBackupStatusTable
    filterset = PveBackupStatusFilterSet


class PveBackupStatusView(generic.ObjectView):
    queryset = PveBackupStatus.objects.all()
    template_name = "pve_sync/pvebackupstatus.html"


# ============================================================================
# PveDriftEvent
# ============================================================================

class PveDriftEventListView(generic.ObjectListView):
    queryset = PveDriftEvent.objects.select_related("sync_job")
    table = PveDriftEventTable
    filterset = PveDriftEventFilterSet
    filterset_form = PveDriftEventFilterForm


class PveDriftEventView(generic.ObjectView):
    queryset = PveDriftEvent.objects.select_related("sync_job")
    template_name = "pve_sync/pvedriftevent.html"


class PveDriftEventDeleteView(generic.ObjectDeleteView):
    queryset = PveDriftEvent.objects.all()


class PveDriftEventBulkDeleteView(generic.BulkDeleteView):
    queryset = PveDriftEvent.objects.all()
    table = PveDriftEventTable


# ============================================================================
# PveVmTaskLog — read-only list from PVE task history
# ============================================================================

class PveVmTaskLogListView(generic.ObjectListView):
    queryset = PveVmTaskLog.objects.order_by("-start_time")
    table = PveVmTaskLogTable
    filterset = PveVmTaskLogFilterSet
    template_name = "pve_sync/pvevmtasklog_list.html"


class PveVmTaskLogDeleteView(generic.ObjectDeleteView):
    queryset = PveVmTaskLog.objects.all()


class PveVmTaskLogBulkDeleteView(generic.BulkDeleteView):
    queryset = PveVmTaskLog.objects.all()
    table = PveVmTaskLogTable


# ============================================================================
# Plugin Settings (singleton)
# ============================================================================

class PvePluginSettingsView(PermissionRequiredMixin, View):
    """Edit singleton plugin settings from the NetBox Web UI."""

    permission_required = "pve_sync_plugin.change_pvepluginsettings"

    def get(self, request):
        settings_obj = PvePluginSettings.load()
        form = PvePluginSettingsForm(instance=settings_obj)
        return render(request, "pve_sync/settings.html", {"form": form})

    def post(self, request):
        settings_obj = PvePluginSettings.load()
        form = PvePluginSettingsForm(request.POST, instance=settings_obj)
        if form.is_valid():
            form.save()
            messages.success(request, "Proxmox Sync settings saved.")
            return redirect(reverse("plugins:pve_sync_plugin:settings"))
        return render(request, "pve_sync/settings.html", {"form": form})


class _BackupSettingsView(PermissionRequiredMixin, View):
    """Edit one backup product's thresholds on a page of its own."""

    permission_required = "pve_sync_plugin.change_pvepluginsettings"
    form_class = None
    url_name = None
    title = ""
    icon = ""
    list_url_name = None
    # Only PBS monitoring follows the watch / ignore tags.
    uses_tags = False

    def _render(self, request, form):
        settings_obj = PvePluginSettings.load()
        return render(request, "pve_sync/backup_settings.html", {
            "form": form,
            "title": self.title,
            "icon": self.icon,
            "list_url": reverse(f"plugins:pve_sync_plugin:{self.list_url_name}"),
            "settings_obj": settings_obj,
            "uses_tags": self.uses_tags,
            "pbs_servers": (
                PbsServerConfig.objects.prefetch_related(
                    "backup_clusters", "backup_tags_daily", "backup_tags_weekly", "backup_tags_monthly"
                ) if self.uses_tags else None
            ),
        })

    def get(self, request):
        return self._render(request, self.form_class(instance=PvePluginSettings.load()))

    def post(self, request):
        form = self.form_class(request.POST, instance=PvePluginSettings.load())
        if form.is_valid():
            form.save()
            messages.success(request, f"{self.title}已儲存。")
            return redirect(reverse(f"plugins:pve_sync_plugin:{self.url_name}"))
        return self._render(request, form)


class PbsBackupSettingsView(_BackupSettingsView):
    form_class = PbsBackupSettingsForm
    url_name = "settings-pbs"
    title = "PBS 備份設定"
    icon = "mdi-database-check"
    list_url_name = "pbsserverconfig_list"
    uses_tags = True


class VeeamBackupSettingsView(_BackupSettingsView):
    form_class = VeeamBackupSettingsForm
    url_name = "settings-veeam"
    title = "Veeam 備份設定"
    icon = "mdi-shield-sync"
    list_url_name = "veeamserverconfig_list"


# ============================================================================
# Sync Triggers
# ============================================================================

class TriggerSyncView(PermissionRequiredMixin, View):
    """Web GUI endpoint for manually starting a sync."""

    permission_required = "pve_sync_plugin.add_pvesyncjob"

    def post(self, request):
        cluster_name = request.POST.get("cluster") or "default"

        # Prevent duplicate sync jobs for the same cluster
        if has_active_sync_job(cluster_name):
            messages.warning(
                request,
                f"Cluster '{cluster_name}' already has an active sync job. Please try again later.",
            )
            return redirect(reverse("plugins:pve_sync_plugin:dashboard"))

        try:
            job = create_and_enqueue_sync_job(cluster_name, request.user, "manual")
            messages.success(request, f"PVE sync queued as background job #{job.id}.")
            return redirect(job.get_absolute_url())
        except Exception as exc:
            messages.error(request, f"Unable to start sync: {exc}")
        return redirect(reverse("plugins:pve_sync_plugin:dashboard"))

    def get(self, request):
        messages.info(request, "Use Sync Now from the dashboard to start a sync.")
        return redirect(reverse("plugins:pve_sync_plugin:dashboard"))


class FullSyncView(PermissionRequiredMixin, View):
    """Clear state_db cache for a cluster and trigger a full resync."""

    permission_required = "pve_sync_plugin.add_pvesyncjob"

    def post(self, request, pk):
        from .models import PveClusterConfig, PvePluginSettings
        cluster = get_object_or_404(PveClusterConfig, pk=pk)

        if has_active_sync_job(cluster.name):
            messages.warning(request, f"Cluster '{cluster.name}' already has an active sync — please wait.")
            return redirect(cluster.get_absolute_url())

        try:
            settings = PvePluginSettings.load()
            db_path = settings.state_db_path or "/var/lib/pve-sync/state.db"
            import sys, os
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
            from state_db import StateDB
            cleared = StateDB(db_path).clear_cluster_cache(cluster.name)
            logger.info("Full sync: cleared %d state_db rows for cluster '%s'", cleared, cluster.name)
        except Exception as exc:
            logger.warning("Full sync: could not clear state_db: %s", exc)

        try:
            job = create_and_enqueue_sync_job(cluster.name, request.user, "manual",
                                              details={"source": "full_sync"})
            messages.success(request, f"Cache cleared — full sync queued as job #{job.id}.")
            return redirect(job.get_absolute_url())
        except Exception as exc:
            messages.error(request, f"Unable to start full sync: {exc}")
            return redirect(cluster.get_absolute_url())


class TriggerVmSyncView(PermissionRequiredMixin, View):
    """Queue a sync from a VM detail page."""

    permission_required = "pve_sync_plugin.add_pvesyncjob"

    def post(self, request, vm_id):
        from virtualization.models import VirtualMachine

        vm = get_object_or_404(VirtualMachine, pk=vm_id)
        cluster_name = resolve_cluster_name_for_vm(vm)

        try:
            job = create_and_enqueue_sync_job(
                cluster_name,
                request.user,
                "manual",
                details={
                    "vm_id": vm.pk,
                    "vm_name": vm.name,
                    "source": "vm_detail",
                },
            )
            messages.success(request, f"PVE sync for {vm.name} queued as background job #{job.id}.")
        except Exception as exc:
            messages.error(request, f"Unable to start sync for {vm.name}: {exc}")

        return redirect(request.POST.get("return_url") or vm.get_absolute_url())


# ============================================================================
# VM Provisioning
# ============================================================================

def _cluster_ctx():
    """Return (clusters, cluster_nodes) shared by the create and edit provisioning forms."""
    from dcim.models import Device
    clusters = list(PveClusterConfig.objects.order_by("name"))
    cluster_nodes = {}
    for c in clusters:
        if c.netbox_cluster_id:
            nodes = list(
                Device.objects
                .filter(cluster_id=c.netbox_cluster_id)
                .order_by("name")
                .values_list("name", flat=True)
            )
            cluster_nodes[c.name] = nodes
    return clusters, cluster_nodes


def _parse_provisioning_post(post):
    """Parse the fields shared by the create and edit provisioning forms out of a POST dict."""
    def _int(key):
        try:
            return int(post.get(key, "").strip()) or None
        except (ValueError, TypeError):
            return None

    def _ip_with_prefix(ip_key, prefix_key, default_prefix=16):
        """Combine a bare-IP field with its prefix-length field into "ip/prefix".

        Left as-is if the user already typed a "/" manually. Defaults to /16
        when the prefix field is blank/invalid.
        """
        ip = post.get(ip_key, "").strip()
        if not ip or "/" in ip:
            return ip
        try:
            prefix_len = int(post.get(prefix_key, "").strip())
        except (ValueError, TypeError):
            prefix_len = default_prefix
        if not 1 <= prefix_len <= 32:
            prefix_len = default_prefix
        return f"{ip}/{prefix_len}"

    # Build from the known checklist keys rather than scanning POST by prefix —
    # QEMU_GA_ITEMS keys already start with "chk_", so a naive startswith("chk_")
    # scan also matched the "chk_exists_*" hidden markers and produced garbage
    # double-prefixed entries. An unchecked box simply won't appear in POST,
    # so absence already means False; no hidden marker needed.
    checklist = {key: post.get(key) == "on" for key, _label in VmProvisioningLog.QEMU_GA_ITEMS}

    return {
        "vm_name":       post.get("vm_name", "").strip(),
        "vmid":          _int("vmid"),
        "cluster_name":  post.get("cluster", "").strip(),
        "node":          post.get("node", "").strip(),
        "os_type":       post.get("os_type", "").strip(),
        "cpu":           _int("cpu"),
        "ram_gb":        _int("ram_gb"),
        "disk_gb":       _int("disk_gb"),
        "management_ip": _ip_with_prefix("management_ip", "management_prefix"),
        "management_gw": post.get("management_gateway", "").strip(),
        "internet_ip":   _ip_with_prefix("internet_ip", "internet_prefix"),
        "internet_gw":   post.get("internet_gateway", "").strip(),
        "notes":         post.get("notes", "").strip(),
        "checklist":     checklist,
    }


class VmProvisioningCombinedView(PermissionRequiredMixin, View):
    """Combined VM provisioning planner + logs list on one page."""

    permission_required = "pve_sync_plugin.view_pveclusterconfig"

    def _form_ctx(self):
        from ipam.models import IPRange
        clusters, cluster_nodes = _cluster_ctx()
        return {
            "clusters":         clusters,
            "cluster_nodes":    cluster_nodes,
            "ip_ranges":        IPRange.objects.order_by("start_address"),
            "qemu_ga_items":    VmProvisioningLog.QEMU_GA_ITEMS,
            "os_type_choices":  VmProvisioningLog.OS_TYPE_CHOICES,
        }

    def _table_ctx(self, request):
        import django_tables2
        qs    = VmProvisioningLog.objects.order_by("-created")
        table = VmProvisioningLogTable(qs)
        django_tables2.RequestConfig(request, paginate={"per_page": 25}).configure(table)
        return {"table": table}

    def get(self, request, expand_form=False):
        ctx = {"expand_form": expand_form}
        ctx.update(self._form_ctx())
        ctx.update(self._table_ctx(request))
        return render(request, "pve_sync/vm_provisioning_combined.html", ctx)

    def post(self, request):
        fields = _parse_provisioning_post(request.POST)
        if not fields["vm_name"]:
            messages.error(request, "VM 名稱不能為空。")
            return self.get(request, expand_form=True)

        log = VmProvisioningLog.objects.create(
            created_by=request.user.get_username(),
            **fields,
        )
        messages.success(request, f"規劃記錄 #{log.pk}「{log.vm_name}」已儲存。")
        return redirect(log.get_absolute_url())


class VmProvisioningLogView(PermissionRequiredMixin, View):
    permission_required = "pve_sync_plugin.view_pveclusterconfig"

    def get(self, request, pk):
        log = get_object_or_404(VmProvisioningLog, pk=pk)
        clusters, cluster_nodes = _cluster_ctx()
        return render(request, "pve_sync/vm_provisioning_log.html", {
            "object":           log,
            "clusters":         clusters,
            "cluster_nodes":    cluster_nodes,
            "qemu_ga_items":    VmProvisioningLog.QEMU_GA_ITEMS,
            "os_type_choices":  VmProvisioningLog.OS_TYPE_CHOICES,
        })

    def post(self, request, pk):
        log = get_object_or_404(VmProvisioningLog, pk=pk)
        fields = _parse_provisioning_post(request.POST)
        if not fields["vm_name"]:
            messages.error(request, "VM 名稱不能為空。")
            return redirect(log.get_absolute_url())

        for key, value in fields.items():
            setattr(log, key, value)

        new_status = request.POST.get("status")
        if new_status in dict(VmProvisioningLog.STATUS_CHOICES):
            log.status = new_status

        log.save()
        messages.success(request, "規劃記錄已更新。")
        return redirect(log.get_absolute_url())


class VmProvisioningLogDeleteView(generic.ObjectDeleteView):
    queryset = VmProvisioningLog.objects.all()


class VmPlannerFreeIpsApi(PermissionRequiredMixin, View):
    """AJAX — return free IPs for an IP Range, optionally biased toward a preferred last octet."""

    permission_required = "pve_sync_plugin.view_pveclusterconfig"

    def get(self, request, range_id):
        from ipam.models import IPRange, IPAddress
        import netaddr

        try:
            ip_range = IPRange.objects.get(pk=range_id)
        except IPRange.DoesNotExist:
            return JsonResponse({"error": "Range not found"}, status=404)

        start_ip = ip_range.start_address.ip   # netaddr.IPAddress
        end_ip   = ip_range.end_address.ip
        prefix_len = ip_range.start_address.prefixlen

        # Fetch all IPAddresses once and filter in Python — avoids inet prefix
        # comparison issues with PostgreSQL __gte/__lte on mixed prefix-length values.
        used = set()
        for addr in IPAddress.objects.all().values_list("address", flat=True):
            h = addr.ip  # netaddr.IPAddress (host part)
            if start_ip <= h <= end_ip:
                used.add(str(h))

        # Build free list; keep up to 50 entries
        free = []
        for ip in netaddr.IPRange(str(start_ip), str(end_ip)):
            if str(ip) not in used:
                free.append({"ip": str(ip), "cidr": f"{ip}/{prefix_len}"})
            if len(free) >= 50:
                break

        # Preferred last octet — client sends ?prefer_last_octet=224 so we
        # can surface the same-octet IP first if it's free.
        prefer = request.GET.get("prefer_last_octet", "").strip()
        preferred = None
        if prefer.isdigit():
            octet = int(prefer)
            match = next((f for f in free if int(f["ip"].split(".")[-1]) == octet), None)
            if match:
                preferred = match

        return JsonResponse({
            "prefix_len": prefix_len,
            "range_display": f"{start_ip} – {end_ip}",
            "free_ips": free,
            "preferred": preferred,   # None if same-octet IP is already taken
        })


class VmPlannerFreeVmidApi(PermissionRequiredMixin, View):
    """AJAX — 回傳目前尚未使用的最小 VMID。

    PVE 上的 VM 都已同步進 NetBox（VirtualMachine.serial 存放 vmid），
    所以直接查 NetBox 現有 VM 的 vmid，再排除還在規劃/部署中、尚未同步
    進 NetBox 的 VmProvisioningLog vmid，取兩者聯集之外最小的可用值。
    """

    permission_required = "pve_sync_plugin.view_pveclusterconfig"

    def get(self, request):
        cluster_name = request.GET.get("cluster", "").strip()
        try:
            start = int(request.GET.get("start", "100"))
        except (TypeError, ValueError):
            start = 100
        start = max(start, 100)

        vm_qs = VirtualMachine.objects.exclude(serial="")
        if cluster_name:
            cfg = PveClusterConfig.objects.filter(name=cluster_name).first()
            if cfg and cfg.netbox_cluster_id:
                vm_qs = vm_qs.filter(cluster_id=cfg.netbox_cluster_id)

        used = set()
        for serial in vm_qs.values_list("serial", flat=True):
            try:
                used.add(int(serial))
            except (TypeError, ValueError):
                continue

        log_qs = VmProvisioningLog.objects.filter(status="planning", vmid__isnull=False)
        if cluster_name:
            log_qs = log_qs.filter(cluster_name=cluster_name)
        used.update(log_qs.values_list("vmid", flat=True))

        vmid = start
        while vmid in used:
            vmid += 1

        return JsonResponse({"vmid": vmid})


class VmPlannerCheckIpApi(PermissionRequiredMixin, View):
    """AJAX — check IP availability: IPAM first, then ARP/ping network probe."""

    permission_required = "pve_sync_plugin.view_pveclusterconfig"

    def get(self, request):
        import subprocess
        import shutil
        import re
        import netaddr
        from ipam.models import IPAddress as NetBoxIPAddress

        ip_str = request.GET.get("ip", "").strip()
        try:
            ip_obj = netaddr.IPAddress(ip_str)
            if ip_obj.version != 4:
                raise ValueError("IPv6 not supported")
        except Exception:
            return JsonResponse({"error": "Invalid IP address"}, status=400)

        ip_str = str(ip_obj)

        # ── 1. IPAM check (authoritative) ──
        # Filter by host bits using __net_host_contained: finds any /N record
        # whose host address matches ip_str, without a full table scan.
        ipam_qs = NetBoxIPAddress.objects.filter(
            address__net_host_contained=ip_str
        ).values_list("address", flat=True).first()
        ipam_entry = str(ipam_qs) if ipam_qs else None

        if ipam_entry:
            return JsonResponse({
                "ip": ip_str,
                "status": "in_use",
                "source": "ipam",
                "detail": f"已在 NetBox IPAM 分配 ({ipam_entry})",
            })

        # ── 2. Network probe — ARP (Layer-2) ──
        status = "unknown"
        source = "none"
        detail = ""

        if shutil.which("arping"):
            try:
                route = subprocess.run(
                    ["ip", "route", "get", ip_str],
                    capture_output=True, text=True, timeout=3,
                )
                iface = None
                parts = route.stdout.split()
                for i, p in enumerate(parts):
                    if p == "dev" and i + 1 < len(parts):
                        iface = parts[i + 1]
                        break

                cmd = ["arping", "-c", "1", "-w", "2", ip_str]
                if iface:
                    cmd = ["arping", "-c", "1", "-w", "2", "-i", iface, ip_str]

                result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                source = "arp"
                if result.returncode == 0 and "bytes from" in result.stdout:
                    status = "in_use"
                    mac_match = re.search(r"from\s+([\da-fA-F:]{17})", result.stdout)
                    mac = mac_match.group(1) if mac_match else "unknown MAC"
                    detail = f"ARP 有回應，MAC: {mac}（未記錄於 IPAM）"
                # else: status stays "unknown", let ping decide
            except Exception as exc:
                logger.debug("arping probe failed for %s: %s", ip_str, exc)

        # ── 3. Ping — runs whenever ARP didn't confirm in_use ──
        if status != "in_use":
            try:
                result = subprocess.run(
                    ["ping", "-c", "1", "-W", "1", "-q", ip_str],
                    capture_output=True, text=True, timeout=4,
                )
                source = "ping"
                if result.returncode == 0:
                    status = "in_use"
                    detail = "Ping 有回應（未記錄於 IPAM）"
                else:
                    status = "free"
                    detail = "IPAM 未分配，Ping 無回應"
            except Exception as exc:
                logger.debug("ping probe failed for %s: %s", ip_str, exc)
                source = "none"
                detail = "IPAM 未分配，無法探測網路"

        # ── 4. TCP probe — last resort when ARP/ping saw nothing ──
        # Ping/ARP alone regularly miss real hosts: many Windows machines
        # drop ICMP by default firewall policy, and when this server isn't
        # on the target's local L2 segment (routed to it instead), ARP can't
        # apply at all. A TCP SYN to a common port still gets an immediate
        # RST (or an accept) from a live host even with ICMP blocked, so try
        # a short list of ports before concluding the IP is really free.
        if status == "free":
            import socket
            import errno
            for port in (445, 139, 3389, 22, 80, 443, 8006):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(0.3)
                try:
                    rc = sock.connect_ex((ip_str, port))
                except OSError:
                    rc = -1
                finally:
                    sock.close()
                if rc == 0:
                    status, source = "in_use", "tcp"
                    detail = f"TCP port {port} 可連線（未記錄於 IPAM，ICMP 可能被防火牆阻擋）"
                    break
                if rc == errno.ECONNREFUSED:
                    status, source = "in_use", "tcp"
                    detail = f"TCP port {port} 拒絕連線但主機存活（未記錄於 IPAM，ICMP 可能被防火牆阻擋）"
                    break
            if status == "free":
                detail = "IPAM 未分配，Ping 與常見 TCP Port 皆無回應"

        return JsonResponse({
            "ip": ip_str,
            "status": status,   # "free" | "in_use" | "unknown"
            "source": source,   # "ipam" | "arp" | "ping" | "none"
            "detail": detail,
        })


# ============================================================================
# Webhook Receiver (function-based 鈥?needs @csrf_exempt)
# ============================================================================

@csrf_exempt
@require_http_methods(["POST"])
def webhook_receiver(request):
    """
    鎺ユ敹 PVE Webhook 浜嬩欢

    POST /api/plugins/pve-sync/webhook/

    Headers:
        X-PVE-Signature: <hmac_sha256_signature>

    Body (JSON):
    {
        "event": "vm-started",
        "node": "pve01",
        "vmid": 100,
        "vmname": "web01",
        "timestamp": "2025-03-30T15:30:00Z"
    }
    """
    try:
        raw_body = request.body.decode("utf-8")
        data = json.loads(raw_body)

        webhook_secret = get_plugin_config("webhook_secret")
        if webhook_secret:
            signature = request.headers.get("X-PVE-Signature", "")
            expected = hmac.new(
                webhook_secret.encode(), raw_body.encode(), hashlib.sha256
            ).hexdigest()

            if not hmac.compare_digest(signature, expected):
                return JsonResponse(
                    {"status": "error", "message": "Invalid signature"}, status=403
                )

        # Suppress changelog: webhook is unauthenticated so current_request.user
        # would be AnonymousUser which ObjectChange.user rejects.
        _saved_request = _nb_current_request.get()
        _nb_current_request.set(None)
        try:
            event = PveWebhookEvent.objects.create(
                event_type=data.get("event", "unknown"),
                node=data.get("node"),
                vmid=data.get("vmid"),
                vm_name=data.get("vmname"),
                raw_data=data,
            )
        finally:
            _nb_current_request.set(_saved_request)

        rq_job_id = enqueue_webhook_event(event)

        return JsonResponse(
            {
                "status": "success",
                "message": "Webhook received",
                "event_id": event.id,
                "rq_job_id": rq_job_id,
            }
        )

    except json.JSONDecodeError:
        return JsonResponse(
            {"status": "error", "message": "Invalid JSON"}, status=400
        )
    except Exception as e:
        return JsonResponse(
            {"status": "error", "message": str(e)}, status=500
        )
