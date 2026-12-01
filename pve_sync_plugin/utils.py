"""
PVE Sync Plugin Utilities
辅助函数
"""

import os

from django.core.cache import cache
from django.db.models import Q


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
        'telegram_bot_token': 'TELEGRAM_BOT_TOKEN',
        'telegram_chat_id': 'TELEGRAM_CHAT_ID',
        'telegram_chat_id_backup': 'TELEGRAM_CHAT_ID_BACKUP',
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

# A PBS-monitored VM's required backup cadence, by tag field on PbsServerConfig
# (each server names its own daily/weekly/monthly tag) and the matching
# overdue-days setting (global). Checked in this order — a VM tagged for more
# than one cadence counts as the tightest one. Mirrors VEEAM_JOB_PERIODS, but
# the tags are admin-configured per PBS server rather than parsed from a name.
PBS_CADENCE_FIELDS = (
    ("backup_tag_daily", "backup_overdue_days_pbs_daily"),
    ("backup_tag_weekly", "backup_overdue_days_pbs"),
    ("backup_tag_monthly", "backup_overdue_days_pbs_monthly"),
)


def tags_match_q(tags, field="name__iexact"):
    """Q matching any of ``tags`` (case-insensitive) on ``field`` (a lookup
    path ending in a tag-name comparison, e.g. "name__iexact" directly on a
    TaggableManager queryset, or "tags__name__iexact" through a relation)."""
    q = Q(pk__in=[])
    for tag in tags:
        q |= Q(**{field: tag})
    return q


def pbs_cadence_tag_values(tag_field):
    """Distinct, non-blank values of ``tag_field`` (one of the field names in
    PBS_CADENCE_FIELDS) across enabled PBS servers — each server can name its
    own daily/weekly/monthly tag."""
    from .models import PbsServerConfig

    return set(
        PbsServerConfig.objects.filter(enabled=True)
        .exclude(**{tag_field: ""})
        .values_list(tag_field, flat=True)
    )


def pbs_cadence_field_for_vm(vm):
    """Which cadence tag field (backup_tag_daily/_weekly/_monthly) covers
    ``vm``, tightest cadence first; None if no configured tag matches."""
    for tag_field, _ in PBS_CADENCE_FIELDS:
        tags = pbs_cadence_tag_values(tag_field)
        if tags and vm.tags.filter(tags_match_q(tags)).exists():
            return tag_field
    return None


def pbs_overdue_days_for_vm(vm):
    """Days without a PBS backup before ``vm`` counts as overdue, based on
    whether it carries a daily, weekly or monthly cadence tag (None = not
    checked, no configured tag matches)."""
    field = pbs_cadence_field_for_vm(vm)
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
    """Send an HTML Telegram message to the backup-alert chat (falls back to the
    general chat). Returns True when Telegram accepted it, None when Telegram
    is not configured."""
    import logging

    import requests

    token = get_plugin_config("telegram_bot_token", "")
    chat_id = get_plugin_config("telegram_chat_id_backup", "") or get_plugin_config("telegram_chat_id", "")
    if not token or not chat_id:
        return None
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
        if resp.status_code == 200:
            return True
        logging.getLogger(__name__).warning("Telegram alert failed: HTTP %s", resp.status_code)
    except Exception as exc:
        logging.getLogger(__name__).warning("Telegram alert failed: %s", exc)
    return False
