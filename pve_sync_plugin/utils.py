"""
PVE Sync Plugin Utilities
辅助函数
"""

import os

from django.core.cache import cache


_SETTINGS_CACHE_KEY = "pve_sync_plugin:settings"
_SETTINGS_CACHE_TTL = 60  # seconds


def get_plugin_config(key, default=None):
    """
    从 NetBox 插件配置获取设置

    优先级:
    1. NetBox Web GUI settings stored in the plugin database table (cached)
    2. NetBox PLUGINS_CONFIG
    3. 环境变量
    4. 默认值
    """
    # 1. Plugin DB settings (with cache)
    try:
        settings = cache.get(_SETTINGS_CACHE_KEY)
        if settings is None:
            from .models import PvePluginSettings

            settings = PvePluginSettings.objects.filter(pk=1).first()
            if settings is not None:
                cache.set(_SETTINGS_CACHE_KEY, settings, _SETTINGS_CACHE_TTL)

        if settings is not None and hasattr(settings, key):
            value = getattr(settings, key)
            if isinstance(value, bool):
                return value
            if value not in (None, ""):
                return value
    except Exception:
        pass

    # 2. NetBox PLUGINS_CONFIG
    try:
        from netbox.plugins import get_plugin_config as netbox_get_plugin_config

        value = netbox_get_plugin_config("pve_sync_plugin", key)
        if value not in (None, ""):
            return value
    except Exception:
        pass

    # 3. 环境变量映射
    env_mapping = {
        'pve_api_host': 'PVE_API_HOST',
        'pve_api_user': 'PVE_API_USER',
        'pve_api_token': 'PVE_API_TOKEN',
        'pve_api_secret': 'PVE_API_SECRET',
        'pve_api_verify_ssl': 'PVE_API_VERIFY_SSL',
        'webhook_secret': 'WEBHOOK_SECRET',
        'netbox_url': 'NB_API_URL',
        'netbox_token': 'NB_API_TOKEN',
        'discord_bot_token': 'DISCORD_BOT_TOKEN',
        'discord_channel_id': 'DISCORD_CHANNEL_ID',
        'discord_channel_id_backup': 'DISCORD_CHANNEL_ID_BACKUP',
        'backup_watch_tag': 'BACKUP_WATCH_TAG',
        'backup_ignore_tag': 'BACKUP_IGNORE_TAG',
    }

    env_key = env_mapping.get(key)
    if env_key and os.environ.get(env_key):
        value = os.environ[env_key]
        if key == 'pve_api_verify_ssl':
            return value.lower() == 'true'
        return value

    return default


def clear_plugin_config_cache():
    """Invalidate the cached PvePluginSettings object.

    Call this after settings are saved from the Web UI or API
    to ensure subsequent reads pick up the new values.
    """
    cache.delete(_SETTINGS_CACHE_KEY)


# Defaults for the backup-monitoring thresholds editable on the Settings page.
BACKUP_THRESHOLD_DEFAULTS = {
    "backup_overdue_days_pbs_daily": 1,
    "backup_overdue_days_pbs": 7,
    "backup_overdue_days_pbs_monthly": 31,
    "backup_overdue_days_veeam": 7,
    "veeam_job_not_run_hours": 26,
    "veeam_repo_free_percent": 10,
    "sync_failure_alert_count": 2,
}

# A PBS-monitored VM's required backup cadence, by cadence tag field on
# PbsServerConfig (each server picks its own daily/weekly/monthly NetBox
# tags, any number of them) and the matching overdue-days setting (global).
# Checked in this order — a VM tagged for more than one cadence counts as the
# tightest one. Mirrors VEEAM_JOB_PERIODS, but the tags are admin-picked per
# PBS server (via a NetBox tag selector) rather than parsed from a name.
PBS_CADENCE_FIELDS = (
    ("backup_tags_daily", "backup_overdue_days_pbs_daily"),
    ("backup_tags_weekly", "backup_overdue_days_pbs"),
    ("backup_tags_monthly", "backup_overdue_days_pbs_monthly"),
)


def pbs_cadence_tag_ids(tag_field, server=None):
    """PKs of the NetBox tags selected for ``tag_field`` (one of the M2M
    field names in PBS_CADENCE_FIELDS). With ``server`` (a PbsServerConfig),
    only that server's own tags count — the right scope for one server's own
    backup status; without it, the union across all enabled PBS servers (any
    one of them claiming the tag is enough for the VM-level alert, which
    isn't tied to a single server)."""
    if server is not None:
        return set(getattr(server, tag_field).values_list("pk", flat=True))

    from .models import PbsServerConfig

    return set(
        PbsServerConfig.objects.filter(enabled=True)
        .exclude(**{f"{tag_field}__isnull": True})
        .values_list(tag_field, flat=True)
    )


def pbs_cadence_field_for_vm(vm, server=None):
    """Which cadence tag field (backup_tags_daily/_weekly/_monthly) covers
    ``vm``, tightest cadence first; None if no configured tag matches. With
    ``server``, only that PBS server's own tags are considered."""
    for tag_field, _ in PBS_CADENCE_FIELDS:
        tag_ids = pbs_cadence_tag_ids(tag_field, server=server)
        if tag_ids and vm.tags.filter(pk__in=tag_ids).exists():
            return tag_field
    return None


def pbs_overdue_days_for_vm(vm, server=None):
    """Days without a PBS backup before ``vm`` counts as overdue, based on
    whether it carries a daily, weekly or monthly cadence tag (None = not
    checked, no configured tag matches). Pass ``server`` to scope the check
    to that one PBS server's own tags (e.g. for PbsBackupStatus.is_stale)."""
    field = pbs_cadence_field_for_vm(vm, server=server)
    if not field:
        return None
    days_key = dict(PBS_CADENCE_FIELDS)[field]
    return get_threshold(days_key)


def get_threshold(key):
    """Return an integer backup-monitoring threshold (0 = check disabled)."""
    default = BACKUP_THRESHOLD_DEFAULTS[key]
    try:
        return int(get_plugin_config(key, default))
    except (TypeError, ValueError):
        return default


# Veeam jobs are named after how often they run ("Everyday", "Backup Job
# everyDay", "Everymonth"); overdue and not-run checks follow the name.
VEEAM_JOB_PERIODS = ((r"every\s*day", 1), (r"every\s*month", 31))


def veeam_job_period_days(job_name):
    """Days between runs implied by a Veeam job name, or None when the name does not say."""
    import re

    for pattern, days in VEEAM_JOB_PERIODS:
        if re.search(pattern, job_name or "", re.IGNORECASE):
            return days
    return None


def veeam_overdue_days(job_name):
    """Days without a new restore point before a VM in this job is overdue (0 = not checked)."""
    default = get_threshold("backup_overdue_days_veeam")
    if not default:
        return 0
    return veeam_job_period_days(job_name) or default


def veeam_not_run_hours(job_name):
    """Hours without a run before this job counts as not run (0 = not checked).
    Jobs running less often than daily get their period plus one day."""
    hours = get_threshold("veeam_job_not_run_hours")
    period = veeam_job_period_days(job_name)
    if hours and period and period > 1:
        return (period + 1) * 24
    return hours


def send_backup_alert(text):
    """Send a backup-alert message to Discord (falls back to the general
    channel). Returns True when Discord accepted it, None when Discord is not
    configured. ``text`` may use the <b>/<code> tags the rest of the plugin
    builds alert messages with; they're converted to Discord markdown here."""
    import html
    import logging
    import re

    import requests

    token = get_plugin_config("discord_bot_token", "")
    channel_id = get_plugin_config("discord_channel_id_backup", "") or get_plugin_config("discord_channel_id", "")
    if not token or not channel_id:
        return None
    content = re.sub(r"<b>(.*?)</b>", r"**\1**", text, flags=re.DOTALL)
    content = re.sub(r"<code>(.*?)</code>", r"`\1`", content, flags=re.DOTALL)
    content = html.unescape(re.sub(r"<[^>]+>", "", content))
    if len(content) > 2000:
        content = content[:1990] + "\n…(截斷)"
    try:
        resp = requests.post(
            f"https://discord.com/api/v10/channels/{channel_id}/messages",
            json={"content": content},
            headers={"Authorization": f"Bot {token}"},
            timeout=10,
        )
        if resp.status_code == 200:
            return True
        logging.getLogger(__name__).warning("Discord alert failed: HTTP %s %s", resp.status_code, resp.text[:200])
    except Exception as exc:
        logging.getLogger(__name__).warning("Discord alert failed: %s", exc)
    return False
