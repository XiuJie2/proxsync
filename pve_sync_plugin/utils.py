"""
PVE Sync Plugin Utilities
辅助函数
"""

import contextlib
import contextvars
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
        'telegram_bot_token': 'TELEGRAM_BOT_TOKEN',
        'telegram_chat_id': 'TELEGRAM_CHAT_ID',
        'telegram_chat_id_backup': 'TELEGRAM_CHAT_ID_BACKUP',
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


# Per-call cache of the enabled PBS servers and their cadence tags. Checking
# hundreds of VMs (Dashboard, backup lists, overdue alerts) would otherwise
# re-read every server's tags and clusters for each VM — thousands of queries.
# Only active inside ``pbs_config_scope()``, so config edits apply at once.
_pbs_scope = contextvars.ContextVar("pve_sync_pbs_scope", default=None)


@contextlib.contextmanager
def pbs_config_scope():
    """Read the PBS servers' tag/cluster selections once for the block."""
    if _pbs_scope.get() is not None:  # nested: reuse the outer cache
        yield
        return
    token = _pbs_scope.set({})
    try:
        yield
    finally:
        _pbs_scope.reset(token)


def _enabled_pbs_servers():
    from .models import PbsServerConfig

    scope = _pbs_scope.get()
    if scope is None:
        return list(PbsServerConfig.objects.filter(enabled=True))
    if "servers" not in scope:
        scope["servers"] = list(PbsServerConfig.objects.filter(enabled=True))
    return scope["servers"]


def _server_cadence_tags(server, tag_field):
    """(tag_ids, tag_names) of one server's selection for ``tag_field``,
    remembered on the server object (one query instead of two per call)."""
    scope = _pbs_scope.get()
    # In a scope, shared by every instance of the same server (list rows each
    # carry their own copy); otherwise kept on the instance.
    memo = scope.setdefault(("tags", server.pk), {}) if scope is not None else (
        server.__dict__.setdefault("_cadence_tags", {})
    )
    if tag_field not in memo:
        rows = list(getattr(server, tag_field).values_list("pk", "name"))
        memo[tag_field] = ({pk for pk, _ in rows}, [name for _, name in rows])
    return memo[tag_field]


def _vm_tag_ids(vm):
    """Tag PKs of ``vm``. In a scope, every VM's tags are read in one query
    the first time (cheaper than prefetching tags VM by VM)."""
    scope = _pbs_scope.get()
    if scope is None:
        return {t.pk for t in vm.tags.all()}
    if "vm_tags" not in scope:
        from django.contrib.contenttypes.models import ContentType
        from extras.models import TaggedItem
        from virtualization.models import VirtualMachine

        ct = ContentType.objects.get_for_model(VirtualMachine)
        vm_tags = {}
        for object_id, tag_id in TaggedItem.objects.filter(content_type=ct).values_list("object_id", "tag_id"):
            vm_tags.setdefault(object_id, set()).add(tag_id)
        scope["vm_tags"] = vm_tags
    return scope["vm_tags"].get(vm.pk, set())


def pbs_server_cluster_ids(server):
    """PKs of the clusters ``server`` checks, shared across instances in a scope."""
    scope = _pbs_scope.get()
    if scope is None:
        return set(server.backup_clusters.values_list("pk", flat=True))
    key = ("clusters", server.pk)
    if key not in scope:
        scope[key] = set(server.backup_clusters.values_list("pk", flat=True))
    return scope[key]


def _pbs_cadence_candidates(tag_field, server=None, vm=None):
    """(tag_ids, tag_names) pairs for ``tag_field`` to test a VM's tags
    against: one for ``server``'s own selection, or one per enabled PBS
    server's own non-empty selection when ``server`` is None. Kept per-server
    rather than unioned, because a VM must match one *whole* selection (every
    tag in it, not just one) and different servers can pick different tags
    for the same cadence. With ``vm``, servers that do not back up the VM's
    cluster (PbsServerConfig.backup_clusters) are left out."""
    servers = [server] if server is not None else _enabled_pbs_servers()
    candidates = []
    for s in servers:
        if vm is not None and not s.covers_vm(vm):
            continue
        tag_ids, names = _server_cadence_tags(s, tag_field)
        if names:
            candidates.append((tag_ids, names))
    return candidates


def pbs_cadence_tag_ids(tag_field, server=None):
    """PKs of every tag selected for ``tag_field`` (one of the M2M field
    names in PBS_CADENCE_FIELDS), across the relevant server(s). This is only
    a loose union — "is any cadence tag configured at all" — for broad
    prefilters (e.g. monitored_vms); the actual per-VM match is
    pbs_cadence_match, which requires a *whole* selection's tags together."""
    ids = set()
    for tag_ids, _names in _pbs_cadence_candidates(tag_field, server=server):
        ids |= tag_ids
    return ids


def pbs_cadence_match(vm, server=None):
    """(cadence_field, tag_names) for the tightest cadence (daily, then
    weekly, then monthly) whose entire tag selection ``vm`` carries — e.g. a
    server picking 0N + Online for "daily" means a VM needs both tags
    together, not just one of them, to be checked daily. With ``server``,
    only that PBS server's own selection counts; without it, every enabled
    server's own selection is checked and the first match wins.
    ``tag_names`` are the tags that actually matched, for display in alerts.
    (None, []) if nothing configured matches."""
    vm_tag_ids = _vm_tag_ids(vm)
    for tag_field, _ in PBS_CADENCE_FIELDS:
        for tag_ids, names in _pbs_cadence_candidates(tag_field, server=server, vm=vm):
            if tag_ids.issubset(vm_tag_ids):
                return tag_field, names
    return None, []


def pbs_cadence_field_for_vm(vm, server=None):
    """Which cadence tag field (backup_tags_daily/_weekly/_monthly) covers
    ``vm`` — see pbs_cadence_match for the matching rule (a VM must carry
    *every* tag in a server's selection, not just one of them). None if
    nothing configured matches."""
    return pbs_cadence_match(vm, server=server)[0]


def pbs_overdue_days_for_vm(vm, server=None):
    """Days without a PBS backup before ``vm`` counts as overdue, based on
    whether it carries a daily, weekly or monthly cadence tag selection in
    full (None = not checked, no configured selection matches). Pass
    ``server`` to scope the check to that one PBS server's own tags (e.g. for
    PbsBackupStatus.is_stale)."""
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


# Leading emoji on the title line -> embed side-bar color, so consecutive
# alerts are visually distinct even when Discord groups them together.
_DISCORD_EMBED_COLORS = (
    ("❌", 0xED4245), ("🚨", 0xED4245), ("🔴", 0xED4245),
    ("⚠️", 0xF5A623),
    ("✅", 0x57F287), ("🟢", 0x57F287),
    ("🟠", 0xF5A623),
)
_DISCORD_DEFAULT_COLOR = 0x5865F2  # Discord blurple


def _build_discord_embed(text):
    """Split a message built as "{emoji} <b>Title</b>\\n\\n body..." (the
    convention every alert in this plugin follows) into a Discord embed:
    title in its own card header with a colored side-bar, body as the
    description. Plain `content` messages sent back-to-back render with no
    gap in Discord and look like one wall of text; embeds stay visually
    separate even when several arrive at once."""
    import html
    import re

    stripped = text.strip()
    parts = re.split(r"\n\s*\n", stripped, maxsplit=1)
    header, body = (parts[0], parts[1]) if len(parts) == 2 else ("", stripped)
    title = re.sub(r"<[^>]+>", "", header).strip() or "通知"
    if len(title) > 256:
        title = title[:253] + "..."

    description = re.sub(r"<b>(.*?)</b>", r"**\1**", body, flags=re.DOTALL)
    description = re.sub(r"<code>(.*?)</code>", r"`\1`", description, flags=re.DOTALL)
    description = html.unescape(re.sub(r"<[^>]+>", "", description))
    if len(description) > 4096:
        description = description[:4086] + "\n…(截斷)"

    color = next((c for emoji, c in _DISCORD_EMBED_COLORS if emoji in title), _DISCORD_DEFAULT_COLOR)
    return {"title": title, "description": description, "color": color}


_TELEGRAM_MAX_LEN = 4096


def send_telegram_message(token, chat_id, text):
    """Send ``text`` (plain text with <b>/<code> tags) to a Telegram chat.

    Sent with HTML parse mode; if Telegram rejects the markup (a VM name with
    "<" or "&" in it, say) the message is re-sent as plain text, so an odd
    name never swallows an alert. Returns True when Telegram accepted it.
    Errors are logged without the URL, which contains the bot token.
    """
    import html
    import logging
    import re

    import requests

    log = logging.getLogger(__name__)
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    plain = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
    attempts = [
        {"chat_id": chat_id, "text": text.strip(), "parse_mode": "HTML"},
        {"chat_id": chat_id, "text": plain},
    ]
    if len(text.strip()) > _TELEGRAM_MAX_LEN:
        attempts = attempts[1:]  # can't cut HTML safely; send plain text
    for payload in attempts:
        if len(payload["text"]) > _TELEGRAM_MAX_LEN:
            payload["text"] = payload["text"][: _TELEGRAM_MAX_LEN - 10] + "\n…(截斷)"
        try:
            resp = requests.post(url, data=payload, timeout=10)
        except Exception as exc:
            log.warning("Telegram alert failed: %s", type(exc).__name__)
            return False
        if resp.status_code == 200:
            return True
        if resp.status_code != 400 or "parse_mode" not in payload:
            break
    log.warning("Telegram alert failed: HTTP %s %s", resp.status_code, resp.text[:200])
    return False


def send_backup_alert(text):
    """Send a backup-alert message to every configured channel: Discord and
    Telegram, each on its backup channel/chat if set, else the general one.

    Returns True when at least one channel accepted it, None when no channel
    is configured, False when every configured channel failed. ``text`` may
    use the <b>/<code> tags the rest of the plugin builds alert messages with.
    """
    import logging

    import requests

    results = []

    token = get_plugin_config("discord_bot_token", "")
    channel_id = get_plugin_config("discord_channel_id_backup", "") or get_plugin_config("discord_channel_id", "")
    if token and channel_id:
        ok = False
        try:
            resp = requests.post(
                f"https://discord.com/api/v10/channels/{channel_id}/messages",
                json={"embeds": [_build_discord_embed(text)]},
                headers={"Authorization": f"Bot {token}"},
                timeout=10,
            )
            ok = resp.status_code == 200
            if not ok:
                logging.getLogger(__name__).warning(
                    "Discord alert failed: HTTP %s %s", resp.status_code, resp.text[:200]
                )
        except Exception as exc:
            logging.getLogger(__name__).warning("Discord alert failed: %s", exc)
        results.append(ok)

    tg_token = get_plugin_config("telegram_bot_token", "")
    tg_chat = get_plugin_config("telegram_chat_id_backup", "") or get_plugin_config("telegram_chat_id", "")
    if tg_token and tg_chat:
        results.append(send_telegram_message(tg_token, tg_chat, text))

    if not results:
        return None
    return any(results)
