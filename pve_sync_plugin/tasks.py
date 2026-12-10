"""Background tasks for NetBox's RQ worker."""

import datetime
import logging
import os
from datetime import timezone as dt_timezone

from django.utils import timezone

from .choices import BackupStatusChoices
from .models import PveClusterConfig, PveSyncJob, PveWebhookEvent
from .utils import get_plugin_config, get_threshold, pbs_config_scope, pbs_overdue_days_for_vm

logger = logging.getLogger(__name__)

# Maximum allowed runtime before a sync job is considered stale.
_JOB_TIMEOUT_MINUTES = 30
# RQ job timeout — must exceed the longest expected sync run.
_RQ_JOB_TIMEOUT = _JOB_TIMEOUT_MINUTES * 60  # 1800 seconds


def enqueue_sync(job):
    """Queue a sync job on NetBox's default RQ queue."""
    try:
        import django_rq

        rq_job = django_rq.get_queue("default").enqueue(
            run_sync_job, job.id, job_timeout=_RQ_JOB_TIMEOUT
        )
        job.details["rq_job_id"] = rq_job.id
        job.save(update_fields=["details"])
        return rq_job.id
    except Exception as exc:
        job.status = "failed"
        job.end_time = timezone.now()
        job.details["queue_error"] = str(exc)
        job.save(update_fields=["status", "end_time", "details"])
        raise


def enqueue_webhook_event(event):
    try:
        import django_rq

        rq_job = django_rq.get_queue("default").enqueue(
            process_webhook_event, event.id
        )
        return rq_job.id
    except Exception as exc:
        event.mark_processed(error=f"Queue error: {exc}")
        raise


def _heartbeat_thread(job_id, stop_event):
    """Write a heartbeat to job.details every 30 s so the UI knows the worker is alive."""
    import threading
    from django.db import connection

    while not stop_event.wait(30):
        try:
            connection.close()  # Each iteration needs a fresh DB connection in this thread
            job = PveSyncJob.objects.get(pk=job_id)
            details = dict(job.details or {})
            details["heartbeat"] = timezone.now().isoformat()
            PveSyncJob.objects.filter(pk=job_id).update(details=details)
        except Exception:
            pass


def run_sync_job(job_id):
    """Run a PVE sync from a PveSyncJob record."""
    import threading

    job = PveSyncJob.objects.get(pk=job_id)
    job.status = "running"
    job.save(update_fields=["status"])
    config_path = None

    stop_hb = threading.Event()
    hb = threading.Thread(target=_heartbeat_thread, args=(job_id, stop_hb), daemon=True)
    hb.start()

    try:
        from .sync.config_bridge import cleanup_runtime_env, write_runtime_config_file
        from .sync.engine import PVESyncEngine

        config_path = write_runtime_config_file(job.cluster_name)

        engine = PVESyncEngine(config_path=config_path, job_id=job.id)
        stats = engine.run()

        job.refresh_from_db()
        job.status = "success"
        job.end_time = timezone.now()
        job.total_vms = stats.get("total_vms", 0)
        job.success_vms = stats.get("success_vms", 0)
        job.failed_vms = max(job.total_vms - job.success_vms, 0)
        job.nodes_offline = stats.get("nodes_offline", 0)
        job.config_drifts = stats.get("config_drifts_detected", 0)
        job.tag_changes = stats.get("tag_changes", 0)
        job.resource_alerts = stats.get("resources_alert", 0)
        job.details.pop("heartbeat", None)
        job.save()

        _update_cluster_status(job)
        logger.info("PVE sync job %s completed", job.id)
        return {"status": "success", "job_id": job.id}

    except Exception as exc:
        logger.exception("PVE sync job %s failed", job.id)
        job.refresh_from_db()
        job.status = "failed"
        job.end_time = timezone.now()
        job.details["error"] = str(exc)
        job.details.pop("heartbeat", None)
        job.save(update_fields=["status", "end_time", "details"])
        _update_cluster_status(job)
        return {"status": "failed", "job_id": job.id, "error": str(exc)}

    finally:
        stop_hb.set()

        if config_path:
            try:
                os.unlink(config_path)
            except OSError:
                pass

        try:
            from .sync.config_bridge import cleanup_runtime_env

            cleanup_runtime_env()
        except ImportError:
            pass


def _webhook_cluster_name(event):
    """The PVE cluster a webhook event came from.

    Uses the payload's "cluster" field when it names a configured cluster,
    otherwise the cluster whose NetBox node device matches the event's node
    (node devices may carry a "-<cluster>" suffix when the name is taken).
    Falls back to the default cluster when that is missing or ambiguous.
    """
    from dcim.models import Device

    configs = list(PveClusterConfig.objects.filter(enabled=True))
    wanted = str((event.raw_data or {}).get("cluster") or "").strip()
    for cfg in configs:
        if wanted and cfg.name == wanted:
            return cfg.name

    node = (event.node or "").strip()
    if node:
        by_cluster_id = {cfg.netbox_cluster_id: cfg for cfg in configs if cfg.netbox_cluster_id}
        matches = {
            by_cluster_id[cluster_id].name
            for name, cluster_id in Device.objects.filter(cluster_id__in=by_cluster_id).values_list("name", "cluster_id")
            if name.lower() == node.lower() or name.lower() == f"{node}-{by_cluster_id[cluster_id].name}".lower()
        }
        if len(matches) == 1:
            return matches.pop()
    return get_plugin_config("default_cluster_name", "default")


def process_webhook_event(event_id):
    event = PveWebhookEvent.objects.get(pk=event_id)
    if event.processed:
        return {"status": "skipped", "event_id": event.id}

    event_mapping = {
        "vm-started": True,
        "vm-stopped": True,
        "vm-migrated": True,
        "backup-done": True,
        "backup-failed": True,
        "configuration-change": True,
    }
    should_sync = event_mapping.get(event.event_type, False)
    sync_job = None

    if should_sync:
        sync_job = PveSyncJob.objects.create(
            cluster_name=_webhook_cluster_name(event),
            status="pending",
            trigger="webhook",
            details={"webhook_event_id": event.id, "vmid": event.vmid},
        )
        enqueue_sync(sync_job)

    event.mark_processed(sync_job=sync_job)
    return {
        "status": "processed",
        "event_id": event.id,
        "sync_triggered": should_sync,
    }


def cleanup_stale_jobs():
    """Mark jobs stuck in 'pending' or 'running' for too long as failed.

    This is intended to be called periodically (e.g. from a management
    command or housekeeping cron) to prevent orphaned jobs.
    """
    cutoff = timezone.now() - datetime.timedelta(minutes=_JOB_TIMEOUT_MINUTES)
    stale_jobs = PveSyncJob.objects.filter(
        status__in=["pending", "running"],
        start_time__lt=cutoff,
    )
    count = stale_jobs.update(
        status="failed",
        end_time=timezone.now(),
    )
    if count:
        logger.warning("Marked %d stale sync jobs as failed", count)
    return count


def _update_cluster_status(job):
    cluster = PveClusterConfig.objects.filter(name=job.cluster_name).first()
    if not cluster:
        return
    cluster.last_sync = job.end_time
    cluster.last_sync_status = job.status
    cluster.save(update_fields=["last_sync", "last_sync_status"])


def _record_sync_outcome(config, kind, ok, error=""):
    """Track consecutive sync failures of a PBS/Veeam server and alert once
    when they reach the configured count, then once more on recovery."""
    import html

    from .utils import get_threshold, send_backup_alert

    threshold = get_threshold("sync_failure_alert_count")
    name = html.escape(config.name)
    if ok:
        if config.failure_alerted:
            send_backup_alert(
                f"✅ <b>{kind} 同步已恢復</b>\n\n🗄️ 伺服器: {name}\n"
                f"先前連續失敗 {config.consecutive_failures} 次，現已同步成功。"
            )
        config.consecutive_failures = 0
        config.failure_alerted = False
    else:
        config.consecutive_failures += 1
        if threshold and config.consecutive_failures >= threshold and not config.failure_alerted:
            sent = send_backup_alert(
                f"❌ <b>{kind} 同步連續失敗 {config.consecutive_failures} 次</b>\n\n"
                f"🗄️ 伺服器: {name}\n"
                f"💬 {html.escape(str(error)[:500])}\n\n"
                f"⚠️ 無法取得備份狀態，請確認伺服器連線與帳號。"
            )
            # Not configured (None) counts as handled so it is not retried forever.
            config.failure_alerted = sent is not False
    return ["consecutive_failures", "failure_alerted"]


# ---------------------------------------------------------------------------
# PBS sync
# ---------------------------------------------------------------------------

def enqueue_pbs_sync(job, pbs_server):
    """Queue a PBS sync job on NetBox's default RQ queue."""
    try:
        import django_rq

        rq_job = django_rq.get_queue("default").enqueue(
            run_pbs_sync_job, job.id, pbs_server.pk, job_timeout=_RQ_JOB_TIMEOUT
        )
        job.details["rq_job_id"] = rq_job.id
        job.save(update_fields=["details"])
        return rq_job.id
    except Exception as exc:
        job.status = "failed"
        job.end_time = timezone.now()
        job.details["queue_error"] = str(exc)
        job.save(update_fields=["status", "end_time", "details"])
        raise


def run_pbs_sync_job(job_id, pbs_server_pk):
    """Run a PBS sync from a PbsServerConfig record."""
    import threading
    from .models import PbsServerConfig

    job = PveSyncJob.objects.get(pk=job_id)
    pbs = PbsServerConfig.objects.get(pk=pbs_server_pk)
    job.status = "running"
    job.save(update_fields=["status"])

    stop_hb = threading.Event()
    hb = threading.Thread(target=_heartbeat_thread, args=(job_id, stop_hb), daemon=True)
    hb.start()

    try:
        import os

        # Set environment variables expected by the PBS sync script
        os.environ["PBS_HOST"] = pbs.pbs_host
        os.environ["PBS_TOKEN_NAME"] = pbs.pbs_token_name
        os.environ["PBS_TOKEN_SECRET"] = pbs.pbs_token_secret
        os.environ["PBS_VERIFY_SSL"] = "true" if pbs.pbs_verify_ssl else "false"
        os.environ["PBS_NODE_NAME"] = pbs.pbs_node_name
        os.environ["PBS_NETBOX_SITE"] = pbs.netbox_site.name if pbs.netbox_site else ""
        os.environ["PBS_DEVICE_ID"] = str(pbs.netbox_device_id or "")
        os.environ["NB_API_URL"] = get_plugin_config("netbox_url", "")
        os.environ["NB_API_TOKEN"] = get_plugin_config("netbox_token", "")

        from pbs_sync import PBSToNetBoxSync

        syncer = PBSToNetBoxSync()
        device_id = syncer.sync()
        if device_id and pbs.netbox_device_id != device_id:
            pbs.netbox_device_id = device_id
            pbs.save(update_fields=["netbox_device"])

        # Write backup records to PveBackupStatus
        backup_updated, backup_skipped = None, None
        backup_found, backup_errors, backup_ambiguous = None, [], []
        try:
            backup_records, backup_errors = _fetch_pbs_snapshots(pbs)
            backup_found = len(backup_records)
            backup_updated, backup_skipped, backup_ambiguous = _apply_pbs_backup_status(
                backup_records,
                snapshot_lookup=lambda info: _fetch_pbs_latest_snapshot(pbs, info),
                server=pbs,
                # A datastore that could not be read must not wipe its VMs.
                prune=not backup_errors,
            )
            logger.info("PBS backup status: %d updated, %d no VM match", backup_updated, backup_skipped)
        except Exception as exc:
            logger.warning("PBS backup status sync failed (non-fatal): %s", exc)
            backup_errors.append(str(exc))

        overdue_alerted = None
        try:
            from .backup_alerts import send_pbs_overdue_alerts

            overdue_alerted = send_pbs_overdue_alerts()
        except Exception as exc:
            logger.warning("PBS backup-overdue alerts failed (non-fatal): %s", exc)

        job.refresh_from_db()
        job.status = "success"
        job.end_time = timezone.now()
        if backup_updated is not None:
            job.details["backup_updated"] = backup_updated
            job.details["backup_skipped"] = backup_skipped
        if backup_found is not None:
            job.details["backup_found"] = backup_found
        if backup_ambiguous:
            job.details["backup_ambiguous"] = backup_ambiguous
        if backup_errors:
            # Surfaced on the job page: a "successful" sync that could not read
            # the backups must not look like "nothing new".
            job.details["backup_errors"] = backup_errors
        if overdue_alerted is not None:
            job.details["backup_overdue_alerted"] = overdue_alerted
        job.details.pop("heartbeat", None)
        job.save()

        pbs.last_sync = job.end_time
        pbs.last_sync_status = "success"
        extra = _record_sync_outcome(pbs, "PBS", ok=True)
        pbs.save(update_fields=["last_sync", "last_sync_status", *extra])

        logger.info("PBS sync job %s completed for server %s", job.id, pbs.name)
        return {"status": "success", "job_id": job.id}

    except Exception as exc:
        logger.exception("PBS sync job %s failed for server %s", job.id, pbs.name)
        job.refresh_from_db()
        job.status = "failed"
        job.end_time = timezone.now()
        job.details["error"] = str(exc)
        job.details.pop("heartbeat", None)
        job.save(update_fields=["status", "end_time", "details"])

        pbs.last_sync = job.end_time
        pbs.last_sync_status = "failed"
        extra = _record_sync_outcome(pbs, "PBS", ok=False, error=exc)
        pbs.save(update_fields=["last_sync", "last_sync_status", *extra])

        return {"status": "failed", "job_id": job.id, "error": str(exc)}

    finally:
        stop_hb.set()
        for key in ["PBS_HOST", "PBS_TOKEN_NAME", "PBS_TOKEN_SECRET",
                    "PBS_VERIFY_SSL", "PBS_NODE_NAME", "PBS_NETBOX_SITE", "PBS_DEVICE_ID",
                    "NB_API_URL", "NB_API_TOKEN"]:
            os.environ.pop(key, None)


# ---------------------------------------------------------------------------
# Veeam sync
# ---------------------------------------------------------------------------

def enqueue_veeam_sync(job, veeam_server):
    """Queue a Veeam sync job on NetBox's default RQ queue."""
    try:
        import django_rq

        rq_job = django_rq.get_queue("default").enqueue(
            run_veeam_sync_job, job.id, veeam_server.pk, job_timeout=_RQ_JOB_TIMEOUT
        )
        job.details["rq_job_id"] = rq_job.id
        job.save(update_fields=["details"])
        return rq_job.id
    except Exception as exc:
        job.status = "failed"
        job.end_time = timezone.now()
        job.details["queue_error"] = str(exc)
        job.save(update_fields=["status", "end_time", "details"])
        raise


def run_veeam_sync_job(job_id, veeam_server_pk):
    """Read job results and restore points from a Veeam B&R server over WinRM."""
    import threading
    from .models import VeeamServerConfig
    from .models import find_netbox_host
    from .veeam import (
        VeeamWinRMClient,
        apply_veeam_backup_status,
        mark_jobs_not_run,
        notify_repository_alerts,
        summarize_jobs,
        summarize_server_info,
    )

    job = PveSyncJob.objects.get(pk=job_id)
    server = VeeamServerConfig.objects.get(pk=veeam_server_pk)
    job.status = "running"
    job.save(update_fields=["status"])

    stop_hb = threading.Event()
    hb = threading.Thread(target=_heartbeat_thread, args=(job_id, stop_hb), daemon=True)
    hb.start()

    try:
        data = VeeamWinRMClient(server).collect()
        counters = apply_veeam_backup_status(server, data)
        summary = summarize_jobs(data)
        mark_jobs_not_run(summary)
        server_info = summarize_server_info(data, previous=server.server_info)
        alerts = notify_repository_alerts(server, server_info)
        overdue_alerted = None
        try:
            from .backup_alerts import send_veeam_overdue_alerts

            overdue_alerted = send_veeam_overdue_alerts(server)
        except Exception as exc:
            logger.warning("Veeam backup-overdue alerts failed (non-fatal): %s", exc)

        job.refresh_from_db()
        job.status = "success"
        job.end_time = timezone.now()
        job.details.update(counters)
        job.details["veeam_jobs"] = len(summary)
        job.details["veeam_failed_jobs"] = [
            f"{j['name']} ({j['result']})" for j in summary if j["result"] in ("failed", "warning")
        ]
        job.details["veeam_alerts_sent"] = alerts
        if overdue_alerted is not None:
            job.details["backup_overdue_alerted"] = overdue_alerted
        job.details.pop("heartbeat", None)
        job.save()

        server.last_sync = job.end_time
        server.last_sync_status = "success"
        server.server_info = server_info
        server.job_summary = summary
        fields = ["last_sync", "last_sync_status", "server_info", "job_summary"]
        fields += _record_sync_outcome(server, "Veeam", ok=True)
        if not server.netbox_device_id and not server.netbox_vm_id:
            server.netbox_device, server.netbox_vm = find_netbox_host(server.host)
            fields += ["netbox_device", "netbox_vm"]
        server.save(update_fields=fields)

        logger.info("Veeam sync job %s completed for server %s", job.id, server.name)
        return {"status": "success", "job_id": job.id}

    except Exception as exc:
        logger.exception("Veeam sync job %s failed for server %s", job.id, server.name)
        job.refresh_from_db()
        job.status = "failed"
        job.end_time = timezone.now()
        job.details["error"] = str(exc)
        job.details.pop("heartbeat", None)
        job.save(update_fields=["status", "end_time", "details"])

        server.last_sync = job.end_time
        server.last_sync_status = "failed"
        extra = _record_sync_outcome(server, "Veeam", ok=False, error=exc)
        server.save(update_fields=["last_sync", "last_sync_status", *extra])

        return {"status": "failed", "job_id": job.id, "error": str(exc)}

    finally:
        stop_hb.set()


# ---------------------------------------------------------------------------
# PBS backup status helpers
# ---------------------------------------------------------------------------

# Listing a large datastore can take well over 30s on PBS (it walks every
# backup group on disk), so these calls need a generous timeout.
_PBS_LIST_TIMEOUT = 300


def _pbs_session(pbs):
    import urllib3
    import requests

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    session = requests.Session()
    session.headers.update({
        "Authorization": f"PBSAPIToken={pbs.pbs_token_name}:{pbs.pbs_token_secret}",
        "Accept": "application/json",
    })
    session.verify = pbs.pbs_verify_ssl
    return session


def _fetch_pbs_snapshots(pbs):
    """Query PBS API and return the latest backup per vmid across all datastores
    and namespaces.

    Uses the per-namespace ``groups`` listing (one row per VM, carrying its
    ``last-backup``) instead of listing every snapshot: the full snapshot
    listing of a big datastore is slow enough to time out, which used to leave
    the backup status silently stale.

    Returns:
        (records, errors)
        records: {(backup_type, vmid_str): {'last_backup': datetime, 'size': int,
                  'pve_backup_id': str, 'backup_path': str, 'store': str, 'ns': str}}
        errors: list of human-readable strings for datastores/namespaces that
                could not be read
    """
    session = _pbs_session(pbs)
    host = pbs.pbs_host.rstrip("/")
    errors = []

    # Get datastore list
    try:
        resp = session.get(f"{host}/api2/json/admin/datastore", timeout=30)
        if resp.status_code != 200:
            errors.append(f"無法列出 datastore: HTTP {resp.status_code} {resp.text[:200]}")
            return {}, errors
        datastores = resp.json().get("data", [])
    except Exception as exc:
        logger.warning("PBS: cannot list datastores: %s", exc)
        errors.append(f"無法列出 datastore: {exc}")
        return {}, errors

    best = {}  # (type, vmid) -> best snapshot info

    for ds in datastores:
        store = ds.get("store") or ds.get("name")
        if not store:
            continue

        # Backups may live in namespaces; the root namespace is "".
        namespaces = [""]
        try:
            resp = session.get(
                f"{host}/api2/json/admin/datastore/{store}/namespace",
                params={"max-depth": 7}, timeout=_PBS_LIST_TIMEOUT,
            )
            if resp.status_code == 200:
                namespaces = sorted(
                    {""} | {n.get("ns", "") for n in resp.json().get("data", [])}
                )
        except Exception as exc:
            logger.warning("PBS: cannot list namespaces for %s: %s", store, exc)

        for ns in namespaces:
            where = f"{store}" + (f" (ns={ns})" if ns else "")
            try:
                resp = session.get(
                    f"{host}/api2/json/admin/datastore/{store}/groups",
                    params={"ns": ns} if ns else None, timeout=_PBS_LIST_TIMEOUT,
                )
                if resp.status_code != 200:
                    logger.warning("PBS: cannot list groups for %s: HTTP %s %s",
                                   where, resp.status_code, resp.text[:200])
                    errors.append(f"{where}: HTTP {resp.status_code} {resp.text[:200]}")
                    continue
                groups = resp.json().get("data", [])
            except Exception as exc:
                logger.warning("PBS: cannot list groups for %s: %s", where, exc)
                errors.append(f"{where}: {exc}")
                continue

            for group in groups:
                btype = group.get("backup-type", "vm")
                vmid = str(group.get("backup-id", ""))
                if not vmid or btype not in ("vm", "ct"):
                    continue

                ts = group.get("last-backup", 0)
                if not ts:
                    continue
                backup_dt = datetime.datetime.fromtimestamp(ts, tz=dt_timezone.utc)

                key = (btype, vmid)
                existing = best.get(key)
                if existing is None or backup_dt > existing["last_backup"]:
                    path = f"{store}/{ns}/{btype}/{vmid}" if ns else f"{store}/{btype}/{vmid}"
                    best[key] = {
                        "last_backup": backup_dt,
                        "size": 0,
                        "pve_backup_id": f"{btype}/{vmid}",
                        "backup_path": path,
                        "store": store,
                        "ns": ns,
                    }

    logger.info("PBS: found latest backups for %d VMs/CTs", len(best))
    return best, errors


def _fetch_pbs_latest_snapshot(pbs, info):
    """Return {'size': int, 'comment': str} for the latest snapshot described by
    ``info``. The comment is the VM name PVE recorded when it took the backup.
    """
    result = {"size": 0, "comment": ""}
    btype, vmid = info["pve_backup_id"].split("/", 1)
    params = {"backup-type": btype, "backup-id": vmid}
    if info.get("ns"):
        params["ns"] = info["ns"]
    try:
        resp = _pbs_session(pbs).get(
            f"{pbs.pbs_host.rstrip('/')}/api2/json/admin/datastore/{info['store']}/snapshots",
            params=params, timeout=60,
        )
        if resp.status_code != 200:
            return result
        snapshots = resp.json().get("data", [])
    except Exception as exc:
        logger.debug("PBS: cannot fetch snapshot for %s: %s", info["pve_backup_id"], exc)
        return result
    if snapshots:
        latest = max(snapshots, key=lambda snap: snap.get("backup-time", 0))
        result["size"] = latest.get("size", 0) or 0
        result["comment"] = (latest.get("comment") or "").strip()
    return result


@pbs_config_scope()
def _apply_pbs_backup_status(backup_records, snapshot_lookup=None, server=None, prune=False):
    """Write PBS backup data into PveBackupStatus Django model records.

    PBS only knows the VMID, and VMIDs repeat across PVE clusters. Only VMs in
    the clusters ``server`` backs up (backup_clusters; none = all) are
    candidates. When several still share the VMID, the VM name stored in the snapshot comment
    decides which one the backup belongs to; if that cannot be decided the
    record is left alone rather than credited to the wrong VM.

    ``snapshot_lookup(info)`` returns {'size', 'comment'} for the latest
    snapshot. It is only called for ambiguous VMIDs and for records that change.

    With ``server`` set, that server's own copy is also kept in PbsBackupStatus;
    ``prune`` then drops rows of VMs the server no longer has.

    Returns:
        (updated: int, skipped: int, ambiguous: list[str])
    """
    from .models import PbsBackupStatus, PveBackupStatus
    from virtualization.models import VirtualMachine

    kept_vm_ids = set()
    updated = 0
    skipped = 0
    ambiguous = []
    # A backup on this server can only belong to a VM in a cluster it backs up.
    cluster_ids = server.backup_cluster_ids() if server is not None else set()

    for (btype, vmid), info in backup_records.items():
        pve_backup_id = info["pve_backup_id"]
        last_backup = info.get("last_backup")
        size = info.get("size", 0)
        snapshot = None

        existing = (
            PveBackupStatus.objects.filter(pve_backup_id=pve_backup_id)
            .select_related("vm")
            .first()
        )
        try:
            vm_qs = VirtualMachine.objects.filter(custom_field_data__vm_id=int(vmid))
            if cluster_ids:
                vm_qs = vm_qs.filter(cluster_id__in=cluster_ids)
            candidates = list(vm_qs)
        except Exception:
            candidates = []
        if not candidates and existing and (not cluster_ids or existing.vm.cluster_id in cluster_ids):
            candidates = [existing.vm]

        if not candidates:
            skipped += 1
            logger.debug("PBS: no NetBox VM for %s/%s — skipping", btype, vmid)
            continue

        if len(candidates) == 1:
            vm = candidates[0]
        else:
            snapshot = snapshot_lookup(info) if snapshot_lookup is not None else {}
            name = (snapshot.get("comment") or "").lower()
            # The PVE sync appends "-<vmid>" when the plain name is already taken.
            names = {name, f"{name}-{vmid}"}
            matches = [c for c in candidates if c.name.lower() in names] if name else []
            if len(matches) == 1:
                vm = matches[0]
            else:
                ambiguous.append(
                    f"{pve_backup_id} (PBS: {snapshot.get('comment') or '?'}; "
                    f"NetBox: {', '.join(sorted(c.name for c in candidates))})"
                )
                continue

        # The backup was previously credited to another VM with the same VMID.
        if existing and existing.vm_id != vm.pk:
            existing.pve_backup_id = None
            existing.last_backup = None
            existing.backup_size = None
            existing.backup_path = ""
            existing.backup_status = BackupStatusChoices.STATUS_UNKNOWN
            existing.save(update_fields=[
                "last_backup", "backup_size", "pve_backup_id", "backup_path", "backup_status",
            ])

        status_obj, _ = PveBackupStatus.objects.get_or_create(vm=vm)

        # Only update if this backup is newer than what is stored
        if last_backup and (status_obj.last_backup is None or last_backup > status_obj.last_backup):
            age_days = (timezone.now() - last_backup).days
            overdue_days = pbs_overdue_days_for_vm(vm)
            if not size and snapshot_lookup is not None:
                if snapshot is None:
                    snapshot = snapshot_lookup(info)
                size = snapshot.get("size", 0)
            status_obj.last_backup = last_backup
            status_obj.backup_size = size if size else status_obj.backup_size
            status_obj.pve_backup_id = pve_backup_id
            status_obj.backup_path = info.get("backup_path", "")
            status_obj.backup_status = (
                BackupStatusChoices.STATUS_SUCCESS
                if not overdue_days or age_days <= overdue_days
                else BackupStatusChoices.STATUS_FAILED
            )
            status_obj.save(update_fields=[
                "last_backup", "backup_size", "pve_backup_id", "backup_path", "backup_status",
            ])
            updated += 1

        if server is not None:
            kept_vm_ids.add(vm.pk)
            server_status, _ = PbsBackupStatus.objects.get_or_create(vm=vm, server=server)
            if server_status.last_backup != last_backup or server_status.pve_backup_id != pve_backup_id:
                if not size and status_obj.last_backup == last_backup:
                    size = status_obj.backup_size
                server_status.last_backup = last_backup
                server_status.pve_backup_id = pve_backup_id
                server_status.backup_path = info.get("backup_path", "")
                server_status.backup_size = size or None
                server_status.save()

    if server is not None and prune:
        PbsBackupStatus.objects.filter(server=server).exclude(vm_id__in=kept_vm_ids).delete()

    return updated, skipped, ambiguous
