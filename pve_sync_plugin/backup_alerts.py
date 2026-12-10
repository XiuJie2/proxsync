"""Backup-overdue alerts. PBS and Veeam are checked independently: PBS covers
VMs with the watch tag plus a daily, weekly or monthly cadence tag (minus the
ignore tag), Veeam every VM it backs up (overdue days follow the job name,
e.g. Everyday); neither looks at the other.

Each PBS server picks its own daily/weekly/monthly cadence tags (any number
of them, via a NetBox tag selector on that server's edit page); a VM only
counts for a cadence if it carries *every* tag in that server's selection
together (e.g. daily = 0N + Online means a VM needs both, not just one). A
VM's matching cadence sets both its overdue threshold (global, on the PBS
backup settings page) and how often it is reminded — see PBS_CADENCE_FIELDS
and pbs_cadence_match in utils.py. A cadence with no tags selected on any
server is never checked.

PBS alerts are sent after a PBS sync and Veeam alerts after a Veeam sync.
The Dashboard counts use the same queries, so the numbers it shows are the
VMs that actually get alerted.
"""

import datetime
import html
import logging
import time

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from .utils import (
    PBS_CADENCE_FIELDS,
    VEEAM_JOB_PERIODS,
    get_plugin_config,
    get_threshold,
    pbs_cadence_match,
    pbs_cadence_tag_ids,
    pbs_config_scope,
    send_backup_alert,
)

logger = logging.getLogger(__name__)

# A VM is reminded at most once in this window, however many syncs run — the
# daily-cadence interval. Weekly/monthly-cadence PBS VMs use the longer
# intervals below instead (see _pbs_alert_interval / _PBS_CADENCE_INTERVALS).
ALERT_INTERVAL = datetime.timedelta(hours=20)
WEEKLY_ALERT_INTERVAL = datetime.timedelta(days=6)
MONTHLY_ALERT_INTERVAL = datetime.timedelta(days=28)
_PBS_CADENCE_INTERVALS = {
    "backup_tags_daily": ALERT_INTERVAL,
    "backup_tags_weekly": WEEKLY_ALERT_INTERVAL,
    "backup_tags_monthly": MONTHLY_ALERT_INTERVAL,
}
_PBS_CADENCE_LABELS = {
    "backup_tags_daily": "每日",
    "backup_tags_weekly": "每週",
    "backup_tags_monthly": "每月",
}
# Stay well under Discord's per-channel rate limit (about 5 messages / 5s).
_SEND_GAP_SECONDS = 3
# Leading icon of each product's alerts, so PBS and Veeam can be told apart.
_PRODUCT_ICONS = {"PBS": "🟠", "Veeam": "🟢"}


def monitored_vms(kind=None):
    """VMs monitored for backups. PBS: VMs in a cluster that some enabled PBS
    server checks (its own cluster selection; none chosen = that server checks
    nothing) and carrying one of the daily, weekly or monthly tags picked on an
    enabled PBS server, minus the ignore tag. This is a broad prefilter: the
    exact rule (every tag of one server's selection, that server covering the
    VM's cluster) is pbs_cadence_match, applied by is_stale. Veeam: every VM
    (the tags are PBS-only), limited to the clusters chosen on the Veeam
    backup settings page when ``kind`` is "veeam"."""
    from virtualization.models import VirtualMachine

    from .models import PbsServerConfig, PvePluginSettings

    qs = VirtualMachine.objects.all()
    if kind != "veeam":
        cadence_tag_ids = set()
        for tag_field, _ in PBS_CADENCE_FIELDS:
            cadence_tag_ids |= pbs_cadence_tag_ids(tag_field)
        cluster_ids = set()
        for server in PbsServerConfig.objects.filter(enabled=True):
            cluster_ids |= server.backup_cluster_ids()
        if not cadence_tag_ids or not cluster_ids:
            return VirtualMachine.objects.none()
        qs = qs.filter(tags__pk__in=cadence_tag_ids, cluster_id__in=cluster_ids)
        ignore_tag = get_plugin_config("backup_ignore_tag", "")
        if ignore_tag:
            qs = qs.exclude(tags__name__iexact=ignore_tag)
    if kind == "veeam":
        cluster_ids = list(PvePluginSettings.load().backup_clusters_veeam.values_list("pk", flat=True))
        if cluster_ids:
            qs = qs.filter(cluster_id__in=cluster_ids)
    return qs.distinct()


def veeam_stale_q(prefix=""):
    """Q on VeeamBackupStatus (or a model reaching it via ``prefix``) for rows
    with no restore point or one older than the job's overdue days; the same
    test as VeeamBackupStatus.is_stale."""
    q = Q(**{f"{prefix}last_restore_point__isnull": True})
    default = get_threshold("backup_overdue_days_veeam")
    if not default:
        return q
    now = timezone.now()

    def older_than(days):
        # is_stale counts whole days, so "more than N days" starts at N + 1.
        return Q(**{f"{prefix}last_restore_point__lte": now - datetime.timedelta(days=days + 1)})

    unnamed = Q()
    for pattern, days in VEEAM_JOB_PERIODS:
        named = Q(**{f"{prefix}job_name__iregex": pattern})
        q |= named & older_than(days)
        unnamed &= ~named
    return q | (unnamed & older_than(default))


def veeam_alert_q(prefix=""):
    """Q on VeeamBackupStatus for rows that are alerted: overdue or failed,
    for VMs still in a backup job (left-over restore points of a VM no longer
    in any job are not checked). Matches VeeamBackupStatus.has_problem."""
    problem = veeam_stale_q(prefix) | Q(**{f"{prefix}last_result": "failed"})
    return problem & ~Q(**{f"{prefix}in_job": False})


@pbs_config_scope()
def pbs_alert_vms():
    """VMs monitored for PBS whose backup is overdue or missing, one row per
    VM. Matches PveBackupStatus.is_stale (which cadence-scopes via
    pbs_cadence_match), evaluated in Python rather than as a Q: "every tag in
    one server's selection together" can't be expressed as a single query
    filter across several servers' selections OR'd together."""
    from virtualization.models import VirtualMachine

    candidates = monitored_vms("pbs").select_related("pve_backup_status")
    matching_ids = [
        vm.pk
        for vm in candidates
        if (
            status.is_stale
            if (status := getattr(vm, "pve_backup_status", None)) is not None
            # Never backed up: monitored_vms is only a prefilter (any one
            # cadence tag), so check the full tag selection here too — a VM
            # carrying just "Online" of "0N + Online" is not monitored.
            else pbs_cadence_match(vm)[0] is not None
        )
    ]
    return VirtualMachine.objects.filter(pk__in=matching_ids).select_related("cluster", "pve_backup_status")


def veeam_alert_statuses(server=None):
    from .models import VeeamBackupStatus

    qs = VeeamBackupStatus.objects.filter(vm__in=monitored_vms("veeam")).filter(veeam_alert_q())
    if server is not None:
        qs = qs.filter(server=server)
    return qs.select_related("vm", "vm__cluster", "server")


def pbs_alert_count():
    return pbs_alert_vms().count()


def veeam_alert_count():
    return veeam_alert_statuses().values("vm").distinct().count()


def _cluster_labels():
    """NetBox cluster pk -> the name of its PVE cluster config (as the old
    per-sync alerts showed it)."""
    from .models import PveClusterConfig

    return dict(PveClusterConfig.objects.values_list("netbox_cluster_id", "name"))


def _pbs_alert_interval(vm):
    """How often an overdue PBS VM is reminded again: once a day/week/month
    for the matching cadence tag selection (default: daily)."""
    field, _names = pbs_cadence_match(vm)
    return _PBS_CADENCE_INTERVALS.get(field, ALERT_INTERVAL)


def _send_per_vm(kind, product, items):
    """Send one message per VM in ``items`` ([(vm, [problem, ...], signature)]).
    A VM is reminded again after its alert interval (daily for PBS VMs tagged
    for daily backup, weekly for weekly, ALERT_INTERVAL for Veeam), or at once
    when its problem changes (a different ``signature``, e.g. a new failed
    run). Returns the number of VMs reminded."""
    labels = _cluster_labels()
    sent = 0
    for vm, problems, signature in items:
        key = f"pve_sync:backup_alert:{kind}:{vm.pk}"
        reminded = cache.get(key)
        # 1 is what was stored before signatures: an overdue-only reminder.
        if reminded == signature or (reminded == 1 and signature in ("pbs", "stale")):
            continue
        if sent:
            time.sleep(_SEND_GAP_SECONDS)
        cluster = labels.get(vm.cluster_id) or (vm.cluster.name if vm.cluster else "—")
        text = (
            f"{_PRODUCT_ICONS[product]} <b>{product} 備份逾期警告</b>\n\n"
            f"🖥️ 名稱: <b>{html.escape(vm.name)}</b> (ID: {html.escape(vm.serial or '?')})\n"
            f"🔀 叢集: {html.escape(cluster)}\n"
            f"📅 時間: {timezone.localtime().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            + "\n".join(f"⏰ {html.escape(p)}" for p in problems)
            + f"\n⚠️ 請確認 {product} 備份任務是否正常執行。"
        )
        if send_backup_alert(text) is not True:
            continue
        interval = _pbs_alert_interval(vm) if product == "PBS" else ALERT_INTERVAL
        cache.set(key, signature, int(interval.total_seconds()))
        sent += 1
    return sent


@pbs_config_scope()
def send_pbs_overdue_alerts():
    """Remind about monitored VMs with an overdue (or no) backup, one message
    per VM. Returns the number of VMs reminded."""
    items = []
    for vm in pbs_alert_vms().order_by("name"):
        field, tag_names = pbs_cadence_match(vm)
        cadence = _PBS_CADENCE_LABELS.get(field, "每週")
        if tag_names:
            cadence = f"{cadence}，標籤: {', '.join(tag_names)}"
        status = getattr(vm, "pve_backup_status", None)
        if status is not None and status.last_backup:
            problem = f"PBS（{cadence}）：已 {status.backup_age_days} 天未備份"
        else:
            problem = f"PBS（{cadence}）：從未有備份記錄"
        items.append((vm, [problem], "pbs"))
    return _send_per_vm("pbs", "PBS", items)


def send_veeam_overdue_alerts(server):
    """Same as send_pbs_overdue_alerts, for the VMs in a backup job on
    ``server`` whose backup is overdue or whose last run failed."""
    items = []
    label = f"Veeam（{server.name}）"
    for status in veeam_alert_statuses(server).order_by("vm__name"):
        problems, kinds = [], []
        if status.last_restore_point is None:
            problems.append(f"{label}：沒有還原點")
            kinds.append("stale")
        elif status.is_stale:
            problems.append(f"{label}：已 {status.backup_age_days} 天未備份")
            kinds.append("stale")
        if status.last_result == "failed":
            reason = f"，{status.last_run_reason[:150]}" if status.last_run_reason else ""
            problems.append(f"{label}：最後一次備份失敗{reason}")
            kinds.append(f"failed@{status.last_run_start.isoformat() if status.last_run_start else ''}")
        if problems:
            items.append((status.vm, problems, "+".join(kinds)))
    return _send_per_vm(f"veeam{server.pk}", "Veeam", items)
