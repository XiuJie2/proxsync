"""
proxsync: 同步 Proxmox VE 到 NetBox
優化版 - 使用預加載和快取來提高效能，包含 Discord / Telegram 通知
增強版 - 支援狀態持久化、節點監控、配置漂移檢測、增量同步
"""

import os
import re
import sys
import time
import json
import hashlib
import ipaddress
from datetime import datetime
from typing import Optional, Dict, Any, List, Tuple, Set
import urllib3
import pynetbox
from proxmoxer import ProxmoxAPI, ResourceException
from requests.exceptions import ReadTimeout, ConnectionError
import requests

try:
    from state_db import StateDB, compute_config_hash
    from config import get_config
    ENHANCED_MODE = True
except ImportError:
    def compute_config_hash(*args, **kwargs) -> str:
        return "fallback_hash"
    ENHANCED_MODE = False
    StateDB = None
    get_config = None


# Leading emoji on the title line -> embed side-bar color, so consecutive
# notifications are visually distinct even when Discord groups them together.
_DISCORD_EMBED_COLORS = (
    ("❌", 0xED4245), ("🚨", 0xED4245), ("🔴", 0xED4245),
    ("⚠️", 0xF5A623), ("✏️", 0xF5A623), ("📍", 0xF5A623),
    ("✅", 0x57F287), ("🟢", 0x57F287),
    ("🟠", 0xF5A623),
)
_DISCORD_DEFAULT_COLOR = 0x5865F2  # Discord blurple


def _html_to_discord_markdown(text: str) -> str:
    """Convert HTML-ish text (plain text plus <b>/<code> tags) into Discord
    markdown — Discord has no HTML parse mode."""
    import html as _html
    import re as _re

    content = _re.sub(r"<b>(.*?)</b>", r"**\1**", text, flags=_re.DOTALL)
    content = _re.sub(r"<code>(.*?)</code>", r"`\1`", content, flags=_re.DOTALL)
    return _html.unescape(_re.sub(r"<[^>]+>", "", content))


_TELEGRAM_MAX_LEN = 4096


def _send_telegram(token: str, chat_id: str, text: str) -> bool:
    """Send HTML-ish text (plain text plus <b>/<code> tags) to a Telegram chat.
    If Telegram rejects the markup (e.g. a VM name containing "<" or "&") the
    message is re-sent as plain text. The request URL holds the bot token, so
    errors are printed without it."""
    import html as _html
    import re as _re

    plain = _html.unescape(_re.sub(r"<[^>]+>", "", text)).strip()
    attempts = [
        {'chat_id': chat_id, 'text': text.strip(), 'parse_mode': 'HTML'},
        {'chat_id': chat_id, 'text': plain},
    ]
    if len(text.strip()) > _TELEGRAM_MAX_LEN:
        attempts = attempts[1:]  # can't cut HTML safely; send plain text
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    response = None
    for payload in attempts:
        if len(payload['text']) > _TELEGRAM_MAX_LEN:
            payload['text'] = payload['text'][:_TELEGRAM_MAX_LEN - 10] + "\n…(截斷)"
        try:
            response = requests.post(url, data=payload, timeout=10)
        except Exception as e:
            print(f"✗ 發送 Telegram 通知失敗: {type(e).__name__}")
            return False
        if response.status_code == 200:
            return True
        if response.status_code != 400 or 'parse_mode' not in payload:
            break
    print(f"✗ Telegram 通知發送失敗: {response.status_code} {response.text[:200]}")
    return False


def _build_discord_embed(text: str) -> dict:
    """Split a message built as "{emoji} <b>Title</b>\\n\\n body..." (the
    convention every notification in this file follows) into a Discord embed:
    title in its own card header with a colored side-bar, body as the
    description. Plain `content` messages sent back-to-back render with no
    gap in Discord and look like one wall of text; embeds stay visually
    separate even when several arrive at once."""
    import re as _re

    stripped = text.strip()
    parts = _re.split(r"\n\s*\n", stripped, maxsplit=1)
    header, body = (parts[0], parts[1]) if len(parts) == 2 else ("", stripped)
    title = _re.sub(r"<[^>]+>", "", header).strip() or "通知"
    if len(title) > 256:
        title = title[:253] + "..."

    description = _html_to_discord_markdown(body)
    if len(description) > 4096:
        description = description[:4086] + "\n…(截斷)"

    color = next((c for emoji, c in _DISCORD_EMBED_COLORS if emoji in title), _DISCORD_DEFAULT_COLOR)
    return {"title": title, "description": description, "color": color}


class OptimizedPVEToNetBoxSync:
    """優化的 PVE 到 NetBox 同步器"""

    def __init__(self, job_id=None):
        """初始化"""
        self.pve_api = None
        self.nb_api = None
        self.custom_fields_created = False
        self.job_id = job_id

        self.stats = {
            'nodes_offline': 0,
            'config_drifts_detected': 0,
            'tag_changes': 0,
            'resources_alert': 0,
            'node_mismatch_alerts': 0,
            'no_ip_alerts': 0,
            'ip_conflict_alerts': 0,
            'power_off_alerts': 0,
            'power_on_alerts': 0,
            'total_vms': 0,
            'success_vms': 0,
            'elapsed_time': 0
        }

        self.enhanced_mode = ENHANCED_MODE
        self.state_db = None
        self.config = None
        self.cluster_name = "default"
        self.monitoring_config = {}
        self.sync_config = {}
        self._newly_created_nodes: set = set()
        self._known_vmids: dict = {}  # populated at start of sync_pve_virtual_machines
        # [(vmid, message)] for deleted VMs, sent after the task logs are read
        self._deleted_vm_notices: list = []

        if self.enhanced_mode:
            try:
                self.config = get_config()
                clusters = self.config.get_cluster_configs()
                if clusters:
                    self.cluster_config = clusters[0]
                    self.cluster_name = self.cluster_config.get('name', 'default')
                    state_db_config = self.config.get_state_db_config()
                    self.state_db = StateDB(state_db_config.get('path', '/var/lib/pve-sync/state.db'))
                    self.monitoring_config = self.config.get_monitoring_config()
                    self.sync_config = self.config.get_sync_config()
                    print(f"✓ 增強模式已啟用: 集群={self.cluster_name}, 狀態DB={state_db_config.get('path')}")
                else:
                    print("⚠ 未找到集群配置，回退到基礎模式")
                    self.enhanced_mode = False
            except Exception as e:
                print(f"⚠ 增強模式初始化失敗: {e}，回退到基礎模式")
                self.enhanced_mode = False

        # Discord 配置
        if self.enhanced_mode and self.config:
            discord_config = self.config.get_discord_config()
            if discord_config:
                self.discord_bot_token = discord_config.get('bot_token')
                self.discord_channel_id = discord_config.get('channel_id')
                self.discord_channel_id_backup = discord_config.get('channel_id_backup') or self.discord_channel_id
            else:
                self.discord_bot_token = None
                self.discord_channel_id = None
                self.discord_channel_id_backup = None
        else:
            self.discord_bot_token = os.environ.get('DISCORD_BOT_TOKEN')
            self.discord_channel_id = os.environ.get('DISCORD_CHANNEL_ID')
            self.discord_channel_id_backup = os.environ.get('DISCORD_CHANNEL_ID_BACKUP') or self.discord_channel_id

        # Telegram 配置（可與 Discord 同時使用，通知兩邊都發）
        if self.enhanced_mode and self.config:
            telegram_config = self.config.get_telegram_config() if hasattr(self.config, 'get_telegram_config') else None
            self.telegram_bot_token = (telegram_config or {}).get('bot_token') or None
            self.telegram_chat_id = (telegram_config or {}).get('chat_id') or None
        else:
            self.telegram_bot_token = os.environ.get('TELEGRAM_BOT_TOKEN') or None
            self.telegram_chat_id = os.environ.get('TELEGRAM_CHAT_ID') or None

        # NetBox 快取
        self.nb_cache = {
            'devices': {},
            'virtual_machines': {},
            'virtual_machines_by_serial': {},
            'virtual_machines_by_name': {},
            'vm_interfaces': {},
            'device_interfaces': {},
            'mac_addresses': {},
            'prefixes': {},
            'ip_addresses': {},
            'vlans': {},
            'vm_disks': {},
            'tags': {},
            'platforms': {},
            'roles': {},
            'clusters': {},
            'sites': {},
            'manufacturers': {},
            'device_types': {},
            'device_roles': {},
            'cluster_types': {},
        }

        self.pve_cache = {
            'nodes': [],
            'vms_by_node': {},
            'pools': {},
            'node_networks': {},
            'failed_nodes': set(),  # nodes where VM API call failed — skip cleanup for these
        }

        self.error_log = []

    # ---------- 通知（Discord / Telegram） ----------
    # Max notifications per sync run; excess are counted and reported in the summary.
    _MAX_NOTIFY_PER_SYNC = 50

    def send_notification(self, message: str, force: bool = False) -> bool:
        """Send ``message`` to every configured channel (Discord and/or
        Telegram). Returns True when at least one channel accepted it."""
        if not getattr(self, 'notify_on_sync', True):
            return False
        discord_ready = bool(self.discord_bot_token and self.discord_channel_id)
        telegram_ready = bool(self.telegram_bot_token and self.telegram_chat_id)
        if not discord_ready and not telegram_ready:
            return False
        # Throttle: cap messages per sync run to avoid flooding on bulk changes.
        # force=True bypasses the cap — used for the end-of-sync summary so a
        # busy run (lots of per-VM alerts already hit the cap) still always
        # ends with a report, instead of the summary itself being silently
        # suppressed along with everything else.
        sent = getattr(self, '_notify_sent', 0)
        if not force and sent >= self._MAX_NOTIFY_PER_SYNC:
            self._notify_suppressed = getattr(self, '_notify_suppressed', 0) + 1
            return False
        delivered = False
        if discord_ready and self._send_discord(message):
            delivered = True
        if telegram_ready and _send_telegram(self.telegram_bot_token, self.telegram_chat_id, message):
            print("✓ Telegram 通知已發送")
            delivered = True
        if delivered:
            self._notify_sent = sent + 1
        return delivered

    def _send_discord(self, message: str) -> bool:
        try:
            url = f"https://discord.com/api/v10/channels/{self.discord_channel_id}/messages"
            headers = {'Authorization': f'Bot {self.discord_bot_token}'}
            payload = {'embeds': [_build_discord_embed(message)]}
            response = requests.post(url, json=payload, headers=headers, timeout=10)
            if response.status_code == 200:
                print(f"✓ Discord 通知已發送")
                return True
            print(f"✗ Discord 通知發送失敗: {response.status_code} {response.text[:200]}")
            return False
        except Exception as e:
            print(f"✗ 發送 Discord 通知失敗: {e}")
            return False

    def log_ip_conflict_error(self, vm_name: str, ip_address: str, error_message: str,
                              vm_id: Optional[str] = None, iface_name: Optional[str] = None,
                              holders: Optional[List[Dict[str, str]]] = None):
        """IP 指派失敗：用白話說明「哪台 VM 要用這個 IP」「NetBox 裡它屬於誰」「該怎麼處理」。"""
        holders = holders or []
        other = '、'.join(h['name'] for h in holders) or '未知'
        error_info = {
            'timestamp': time.strftime("%Y-%m-%d %H:%M:%S"),
            'vm_name': vm_name,
            'ip_address': f"{ip_address} ↔ {other}",
            'error': error_message
        }
        self.error_log.append(error_info)
        self.stats['ip_conflict_alerts'] = self.stats.get('ip_conflict_alerts', 0) + 1

        ip_host = ip_address.split('/')[0]
        me = '，'.join(p for p in (self.cluster_name, f"VMID {vm_id}" if vm_id else None, iface_name) if p)
        reason, action = self._ip_error_explain(error_message)
        if holders:
            owner_lines = "\n".join(f"NetBox 記錄屬於：{h['text']}" for h in holders)
            links = "\n".join(f"🔗 {h['url']}" for h in holders if h.get('url'))
        else:
            owner_lines = "NetBox 找不到其他使用此 IP 的對象"
            links = ""
        # 通知本身已帶發送時間，不另附；未知錯誤才附原始訊息供排查
        detail = "" if action else f"\n🔍 {self._ip_error_detail(error_message)}"
        message = f"""
🚨 <b>IP 衝突：{ip_host}</b>

<b>{vm_name}</b>（{me}）要使用此 IP
{owner_lines}
❌ {reason}
{('👉 ' + action) if action else '👉 確認哪一台的 IP 設錯並修正'}
{links}{detail}
"""
        self.send_notification(message)
        self._record_ip_conflict(vm_name, vm_id, ip_address, other)
        print(f"📧 已發送 IP 衝突通知: {vm_name} - {ip_address} ↔ {other}")

    @staticmethod
    def _ip_error_detail(error_message: str) -> str:
        """NetBox 400 錯誤只留真正的訊息，例如
        "... {'assigned_object': ['Cannot reassign ...']}" → "Cannot reassign ..."。"""
        found = re.findall(r"\[['\"](.+?)['\"]\]", error_message or '')
        return '；'.join(found) if found else (error_message or '未知錯誤')

    @staticmethod
    def _ip_error_explain(error_message: str):
        """回傳（結果, 處理方式）；無法辨識的錯誤處理方式為空字串。"""
        text = (error_message or '').lower()
        if 'primary ip' in text:
            return ("NetBox 未更新：此 IP 是對方的主要 IP，無法自動轉移",
                    "PVE 設錯就改 PVE；對方已不用此 IP，就到 NetBox 清掉它的 Primary IPv4")
        if 'duplicate' in text:
            return ("NetBox 未更新：已有相同 IP 的記錄，不允許重複",
                    "PVE 設錯就改 PVE；是多餘的舊記錄，就到 NetBox 刪除它")
        return ("NetBox 未更新此 IP", "")

    def _pve_cluster_label(self, netbox_cluster_name: Optional[str]) -> Optional[str]:
        """NetBox 叢集名稱 → 對應的 PVE 叢集設定名稱（例如 Proxmox Cluster → 中心PVE叢集），
        讓通知裡雙方都用同一種叢集名稱；找不到對應時沿用 NetBox 名稱。"""
        if not netbox_cluster_name:
            return None
        labels = getattr(self, '_pve_cluster_labels', None)
        if labels is None:
            labels = {}
            try:
                from pve_sync_plugin.models import PveClusterConfig
                for name, nb_name in PveClusterConfig.objects.exclude(netbox_cluster=None) \
                        .values_list('name', 'netbox_cluster__name'):
                    labels.setdefault(nb_name, name)
            except Exception:
                pass
            self._pve_cluster_labels = labels
        return labels.get(netbox_cluster_name, netbox_cluster_name)

    def _nb_ui_url(self, path: str) -> str:
        base = os.environ.get('NB_API_URL', '').rstrip('/')
        return f"{base}{path}" if base else path

    def _describe_ip_holders(self, ip_address: str, exclude_type: Optional[str] = None,
                             exclude_id: Optional[int] = None) -> List[Dict[str, str]]:
        """NetBox 中目前持有這個 IP（不論前綴長度）的物件，排除本次要指派的介面。
        回傳 [{'name': 簡稱, 'text': 一行說明}]，查詢失敗回傳空清單。"""
        host = ip_address.split('/')[0]
        holders = []
        try:
            records = list(self.nb_api.ipam.ip_addresses.filter(address=host))
        except Exception as e:
            print(f"      ⚠ 查詢 IP {host} 的擁有者失敗: {e}")
            return holders
        for rec in records:
            obj_type = getattr(rec, 'assigned_object_type', None)
            obj_id = getattr(rec, 'assigned_object_id', None)
            if exclude_type and obj_type == exclude_type and obj_id == exclude_id:
                continue
            iface = getattr(rec, 'assigned_object', None)
            iface_name = getattr(iface, 'name', None)
            vrf = getattr(getattr(rec, 'vrf', None), 'name', None)
            if obj_type == 'virtualization.vminterface' and getattr(iface, 'virtual_machine', None):
                nested = iface.virtual_machine
                cached = self.nb_cache['virtual_machines'].get(nested.id)
                serial = getattr(cached, 'serial', None)
                cluster = self._pve_cluster_label(getattr(getattr(cached, 'cluster', None), 'name', None))
                status = {'active': '開機中', 'offline': '已關機'}.get(
                    getattr(getattr(cached, 'status', None), 'value', None))
                name = nested.name
                desc = [cluster, f"VMID {serial}" if serial else None, iface_name, status]
                text = f"<b>{name}</b>（{'，'.join(d for d in desc if d)}）"
            elif obj_type == 'dcim.interface' and getattr(iface, 'device', None):
                name = iface.device.name
                text = f"實體主機 <b>{name}</b>（{iface_name}）" if iface_name else f"實體主機 <b>{name}</b>"
            else:
                name = f"IP 記錄 #{rec.id}"
                text = "未綁定機器的 IP 記錄"
            if vrf:
                text += f"（VRF {vrf}）"
            holders.append({'name': name, 'text': text,
                            'url': self._nb_ui_url(f'/ipam/ip-addresses/{rec.id}/')})
        return holders

    def _record_ip_conflict(self, vm_name: str, vm_id: Optional[str], ip_address: str, other: str):
        """寫一筆漂移事件，讓衝突在 NetBox 的漂移事件頁也查得到（同一 VM、同一 IP 一天內只記一次）。"""
        try:
            vmid = int(vm_id) if vm_id not in (None, '') else 0
        except (TypeError, ValueError):
            vmid = 0
        try:
            import datetime as _dt
            from django.utils import timezone
            from pve_sync_plugin.models import PveDriftEvent
            if PveDriftEvent.objects.filter(
                vmid=vmid, cluster_name=self.cluster_name, drift_type='ip_conflict',
                new_value=ip_address, created__gte=timezone.now() - _dt.timedelta(days=1),
            ).exists():
                return
        except Exception:
            pass
        self._write_drift_event(vm_name, vmid, 'ip_conflict', 'ip', other, ip_address, notified=True)

    def log_mac_conflict_error(self, vm_name: str, mac_address: str, error_message: str):
        error_info = {
            'timestamp': time.strftime("%Y-%m-%d %H:%M:%S"),
            'vm_name': vm_name,
            'ip_address': mac_address,
            'error': error_message
        }
        self.error_log.append(error_info)
        message = f"""
🚨 <b>PVE-NetBox 同步 MAC 位址衝突警告</b>

📅 時間: {error_info['timestamp']}
🖥️ 虛擬機: {vm_name}
🔌 MAC 位址: {mac_address}
❌ 錯誤: {error_message}

⚠️ 該網卡的 MAC 位址與另一台已同步的 VM 重複（通常是複製 VM 時未重新產生 MAC）
"""
        self.send_notification(message)
        print(f"📧 已發送 MAC 衝突通知: {vm_name} - {mac_address}")

    def log_vm_sync_error(self, vm_name: str, vm_id: int, error_message: str):
        error_info = {
            'timestamp': time.strftime("%Y-%m-%d %H:%M:%S"),
            'vm_name': vm_name,
            'ip_address': f"vmid {vm_id}",
            'error': error_message
        }
        self.error_log.append(error_info)
        message = f"""
🚨 <b>PVE-NetBox 同步 VM 失敗警告</b>

📅 時間: {error_info['timestamp']}
🖥️ 虛擬機: {vm_name} (vmid {vm_id})
🔀 叢集: {self.cluster_name}
❌ 錯誤: {error_message}

⚠️ 此 VM 本次同步未完成，下次同步會自動重試
"""
        self.send_notification(message)
        print(f"📧 已發送 VM 同步失敗通知: {vm_name} - {error_message}")

    def send_enhanced_summary(self):
        if not hasattr(self, 'stats'):
            return
        total_count = self.stats.get('total_vms', 0)
        success_count = self.stats.get('success_vms', 0)
        error_count = total_count - success_count
        success_rate = (success_count / total_count * 100) if total_count > 0 else 0
        elapsed = self.stats.get('elapsed_time', 0)
        message = f"""
📊 <b>PVE-NetBox 同步報告</b>

📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}
🏷️ 集群: {self.cluster_name}
⏱️ 耗時: {elapsed:.1f}秒

✅ 成功: {success_count} 台 VM
📊 總計: {total_count} 台 VM
❌ 失敗: {error_count} 台
📈 成功率: {success_rate:.1f}%

"""
        extras = []
        if self.stats.get('nodes_offline', 0) > 0:
            extras.append(f"🚨 節點離線: {self.stats['nodes_offline']}")
        if self.stats.get('config_drifts_detected', 0) > 0:
            extras.append(f"🔄 配置變更: {self.stats['config_drifts_detected']}")
        if self.stats.get('tag_changes', 0) > 0:
            extras.append(f"🏷️ 標籤變更: {self.stats['tag_changes']}")
        if self.stats.get('resources_alert', 0) > 0:
            extras.append(f"⚠️ 資源告警: {self.stats['resources_alert']}")
        if self.stats.get('node_mismatch_alerts', 0) > 0:
            extras.append(f"📍 節點放置異常: {self.stats['node_mismatch_alerts']}")
        if self.stats.get('no_ip_alerts', 0) > 0:
            extras.append(f"🌐 運行中但無 IP: {self.stats['no_ip_alerts']}")
        if self.stats.get('ip_conflict_alerts', 0) > 0:
            extras.append(f"🚨 IP 衝突: {self.stats['ip_conflict_alerts']}")
        if self.stats.get('power_off_alerts', 0) > 0:
            extras.append(f"⚠️ VM 意外關機: {self.stats['power_off_alerts']}")
        if self.stats.get('power_on_alerts', 0) > 0:
            extras.append(f"⚠️ VM 意外開機: {self.stats['power_on_alerts']}")
        if extras:
            message += "\n🔍 檢測發現:\n" + "\n".join(extras)
        if self.error_log:
            message += f"\n⚠️ <b>需處理的錯誤:</b>\n"
            for error in self.error_log[:5]:
                message += f"• {error['vm_name']} - {error['ip_address']}\n"
            if len(self.error_log) > 5:
                message += f"• ... 還有 {len(self.error_log) - 5} 個錯誤\n"
        suppressed = getattr(self, '_notify_suppressed', 0)
        if suppressed:
            message += f"\n📵 本輪通知已達上限，{suppressed} 則訊息被壓制（詳見 NetBox 漂移事件記錄）"
        # 最終報告一律強制發送，不受單次同步的通知上限影響 —— 否則變更量大時，
        # 逐台 VM 的告警把額度用完，反而讓使用者連本輪總結都收不到。
        self.send_notification(message, force=True)

    # ---------- API 連接 ----------
    def connect_pve(self) -> bool:
        max_retries = 3
        retry_delay = 5
        for attempt in range(max_retries):
            try:
                self.pve_api = ProxmoxAPI(
                    host=os.environ['PVE_API_HOST'],
                    user=os.environ['PVE_API_USER'],
                    token_name=os.environ['PVE_API_TOKEN'],
                    token_value=os.environ['PVE_API_SECRET'],
                    verify_ssl=os.getenv('PVE_API_VERIFY_SSL', 'false').lower() == 'true',
                    timeout=30,
                )
                self.pve_api.nodes.get()
                print("✓ PVE API 連接成功")
                return True
            except (ReadTimeout, ConnectionError) as e:
                print(f"PVE API 連接失敗 (嘗試 {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)
        raise RuntimeError(
            f"PVE API 無法連線 (host={os.environ.get('PVE_API_HOST')})，"
            f"已重試 {max_retries} 次仍失敗，請確認網路連線與防火牆設定"
        )

    def connect_netbox(self) -> bool:
        try:
            self.nb_api = pynetbox.api(
                url=os.environ['NB_API_URL'],
                token=os.environ['NB_API_TOKEN'],
            )
            self.nb_api.http_session.verify = False
            self.nb_api.http_session.timeout = 30
            count = self.nb_api.dcim.devices.count()
            print(f"✓ NetBox API 連接成功 (現有設備數: {count})")
            return True
        except Exception as e:
            print(f"✗ NetBox API 連接失敗: {e}")
            return False

    # ---------- NetBox 預加載 ----------
    def load_all_netbox_objects(self):
        print("\n預加載 NetBox 物件...")
        start_time = time.time()
        for device in self.nb_api.dcim.devices.all():
            self.nb_cache['devices'][device.name.lower()] = device
            dev_cluster_id = device.cluster.id if device.cluster else 'no-cluster'
            self.nb_cache['devices'][f"{device.name.lower()}::{dev_cluster_id}"] = device
        for vm in self.nb_api.virtualization.virtual_machines.all():
            self.nb_cache['virtual_machines'][vm.id] = vm
            if vm.serial:
                cluster_id = vm.cluster.id if vm.cluster else 'no-cluster'
                # Key includes cluster_id so same vmid from different PVE clusters
                # are stored separately and don't overwrite each other.
                serial_key = f"{vm.serial}::{cluster_id}"
                self.nb_cache['virtual_machines_by_serial'][serial_key] = vm
            cluster_id = vm.cluster.id if vm.cluster else 'no-cluster'
            key = f"{vm.name.lower()}::{cluster_id}"
            self.nb_cache['virtual_machines_by_name'][key] = vm
        for iface in self.nb_api.virtualization.interfaces.all():
            vm_id = iface.virtual_machine.id
            self.nb_cache['vm_interfaces'].setdefault(vm_id, {})[iface.name] = iface
        for iface in self.nb_api.dcim.interfaces.all():
            device_id = iface.device.id
            self.nb_cache['device_interfaces'].setdefault(device_id, {})[iface.name] = iface
        for mac in self.nb_api.dcim.mac_addresses.all():
            if mac.mac_address:
                self.nb_cache['mac_addresses'][mac.mac_address.lower()] = mac
        for prefix in self.nb_api.ipam.prefixes.all():
            self.nb_cache['prefixes'][prefix.prefix] = prefix
        for ip_addr in self.nb_api.ipam.ip_addresses.all():
            self.nb_cache['ip_addresses'][ip_addr.address] = ip_addr
        for vlan in self.nb_api.ipam.vlans.all():
            self.nb_cache['vlans'][str(vlan.vid)] = vlan
        for disk in self.nb_api.virtualization.virtual_disks.all():
            vm_id = disk.virtual_machine.id
            self.nb_cache['vm_disks'].setdefault(vm_id, {})[disk.name] = disk
        for tag in self.nb_api.extras.tags.all():
            self.nb_cache['tags'][tag.name] = tag
        for platform in self.nb_api.dcim.platforms.all():
            self.nb_cache['platforms'][platform.name.lower()] = platform
        for role in self.nb_api.dcim.device_roles.all():
            self.nb_cache['roles'][role.name.lower()] = role
            self.nb_cache['device_roles'][role.name.lower()] = role
        for cluster in self.nb_api.virtualization.clusters.all():
            self.nb_cache['clusters'][str(cluster.id)] = cluster
        for site in self.nb_api.dcim.sites.all():
            self.nb_cache['sites'][site.name.lower()] = site
        for manufacturer in self.nb_api.dcim.manufacturers.all():
            self.nb_cache['manufacturers'][manufacturer.name.lower()] = manufacturer
        for device_type in self.nb_api.dcim.device_types.all():
            self.nb_cache['device_types'][device_type.model.lower()] = device_type
        for cluster_type in self.nb_api.virtualization.cluster_types.all():
            self.nb_cache['cluster_types'][cluster_type.name.lower()] = cluster_type
        elapsed = time.time() - start_time
        print(f"✓ 預加載完成，耗時 {elapsed:.2f} 秒")
        print(f"  設備: {len(self.nb_cache['devices'])} 個")
        print(f"  虛擬機: {len(self.nb_cache['virtual_machines'])} 個")
        print(f"  標籤: {len(self.nb_cache['tags'])} 個")
        print(f"  角色: {len(self.nb_cache['roles'])} 個")

    # ---------- PVE 數據加載 ----------
    def load_pve_data(self):
        print("\n加載 PVE 數據...")
        start_time = time.time()
        try:
            self.pve_cache['nodes'] = self.pve_api.nodes.get()
        except Exception as e:
            print(f"  加載節點失敗: {e}")
            self.pve_cache['nodes'] = []
        try:
            pools = self.pve_api.pools.get()
            for pool in pools:
                pool_id = pool['poolid']
                try:
                    pool_detail = self.pve_api.pools(pool_id).get()
                    members = []
                    for member in pool_detail.get('members', []):
                        if 'vmid' in member:
                            members.append({
                                'vmid': member['vmid'],
                                'type': member.get('type', 'qemu'),
                                'name': member.get('name', '')
                            })
                    self.pve_cache['pools'][pool_id] = {
                        'name': pool_id,
                        'comment': pool.get('comment', ''),
                        'members': members
                    }
                except Exception as e:
                    print(f"    獲取 pool {pool_id} 詳細資訊失敗: {e}")
        except Exception as e:
            print(f"  加載 Pools 失敗: {e}")
        for node in self.pve_cache['nodes']:
            node_name = node['node']
            try:
                qemu_vms = self.pve_api.nodes(node_name).qemu.get()
                lxc_vms = self.pve_api.nodes(node_name).lxc.get()
                all_vms = []
                for vm in qemu_vms:
                    vm['type'] = 'qemu'
                    vm['node'] = node_name
                    all_vms.append(vm)
                for vm in lxc_vms:
                    vm['type'] = 'lxc'
                    vm['node'] = node_name
                    all_vms.append(vm)
                self.pve_cache['vms_by_node'][node_name] = all_vms
                for vm in all_vms:
                    try:
                        if vm['type'] == 'qemu':
                            vm['config'] = self.pve_api.nodes(node_name).qemu(vm['vmid']).config.get()
                        else:
                            vm['config'] = self.pve_api.nodes(node_name).lxc(vm['vmid']).config.get()
                    except Exception:
                        pass
            except Exception as e:
                print(f"  加載節點 {node_name} 的虛擬機失敗: {e}")
                self.pve_cache['vms_by_node'][node_name] = []
                self.pve_cache['failed_nodes'].add(node_name.lower())
        elapsed = time.time() - start_time
        print(f"✓ PVE 數據加載完成，耗時 {elapsed:.2f} 秒")
        print(f"  節點: {len(self.pve_cache['nodes'])} 個")
        print(f"  Pools: {len(self.pve_cache['pools'])} 個")
        total_vms = sum(len(vms) for vms in self.pve_cache['vms_by_node'].values())
        print(f"  虛擬機: {total_vms} 個")

    # ---------- Custom Fields ----------
    def check_required_custom_fields(self):
        print("\n檢查 custom fields...")
        try:
            existing_fields = list(self.nb_api.extras.custom_fields.all())
            existing_names = [field.name for field in existing_fields]
            required_fields = [
                {'name': 'ha', 'label': 'Failover', 'type': 'boolean', 'content_types': ['virtualization.virtualmachine']},
                {'name': 'qemu_agent', 'label': 'QemuAgent', 'type': 'boolean', 'content_types': ['virtualization.virtualmachine']},
                {'name': 'search_domain', 'label': 'Search Domain', 'type': 'text', 'content_types': ['virtualization.virtualmachine']},
                {'name': 'vm_id', 'label': 'VM ID', 'type': 'integer', 'content_types': ['virtualization.virtualmachine']},
                {'name': 'replicated', 'label': 'Replicated', 'type': 'boolean', 'content_types': ['virtualization.virtualmachine']},
                {'name': 'machine_type', 'label': '機型', 'type': 'text', 'content_types': ['virtualization.virtualmachine']},
                {'name': 'host_cpu_cores', 'label': 'Host CPU Cores', 'type': 'integer', 'content_types': ['dcim.device']},
                {'name': 'host_memory', 'label': 'Host Memory', 'type': 'text', 'content_types': ['dcim.device']},
                {'name': 'host_disk_size', 'label': 'Host Disk Size', 'type': 'text', 'content_types': ['dcim.device']},
                {'name': 'host_disk_free', 'label': 'Host Disk Free', 'type': 'text', 'content_types': ['dcim.device']},
            ]
            missing_fields = [f for f in required_fields if f['name'] not in existing_names]
            if missing_fields:
                print(f"⚠ 缺少 {len(missing_fields)} 個 custom fields，相關欄位將略過（同步繼續）:")
                for field in missing_fields:
                    print(f"  - {field['name']} ({field['type']})")
                missing_list = "\n".join([f"- {f['name']}" for f in missing_fields])
                self.send_notification(
                    f"⚠️ <b>NetBox Custom Fields 缺失</b>\n\n以下欄位不存在，同步將略過這些欄位：\n\n{missing_list}\n\nNetBox 路徑: Extensions → Custom Fields"
                )
                self.custom_fields_created = False
            else:
                print("✓ 所有必要的 custom fields 都已存在")
                self.custom_fields_created = True
            return True
        except Exception as e:
            print(f"⚠ 檢查 custom fields 失敗: {e}，custom field 同步將略過")
            self.custom_fields_created = False
            return True

    # ---------- 輔助函數 ----------
    def get_vm_pool(self, vm_id: int, vm_type: str) -> Optional[str]:
        for pool_id, pool_info in self.pve_cache['pools'].items():
            for member in pool_info['members']:
                if member['vmid'] == vm_id and member['type'] == vm_type:
                    return pool_id
        return None

    def get_or_create_vm_role(self, role_name: str) -> Optional[int]:
        if not role_name:
            return None
        role_key = role_name.lower()
        if role_key in self.nb_cache['roles']:
            return self.nb_cache['roles'][role_key].id
        try:
            roles = list(self.nb_api.dcim.device_roles.filter(name=role_name))
            if roles:
                role = roles[0]
                self.nb_cache['roles'][role_key] = role
                return role.id
            slug = role_name.lower().replace(' ', '-').replace('(', '').replace(')', '').replace('/', '-')[:50]
            color_hash = hashlib.md5(role_name.encode()).hexdigest()[:6]
            role = self.nb_api.dcim.device_roles.create(
                name=role_name, slug=slug, color=color_hash, vm_role=True,
                description=f"Proxmox Pool: {role_name}"
            )
            self.nb_cache['roles'][role_key] = role
            return role.id
        except Exception as e:
            print(f"  建立虛擬機角色失敗 {role_name}: {e}")
            return None

    def get_or_create_site(self, site_name: str = "Main Datacenter") -> Optional[int]:
        site_key = site_name.lower()
        if site_key in self.nb_cache['sites']:
            return self.nb_cache['sites'][site_key].id
        try:
            sites = list(self.nb_api.dcim.sites.filter(name=site_name))
            if sites:
                site = sites[0]
                self.nb_cache['sites'][site_key] = site
                return site.id
            site = self.nb_api.dcim.sites.create(
                name=site_name, slug=site_name.lower().replace(' ', '-'), status='active'
            )
            self.nb_cache['sites'][site_key] = site
            return site.id
        except Exception as e:
            print(f"處理站點失敗: {e}")
            return None

    def get_or_create_manufacturer(self, name: str = "Generic") -> Optional[int]:
        key = name.lower()
        if key in self.nb_cache['manufacturers']:
            return self.nb_cache['manufacturers'][key].id
        try:
            manufacturers = list(self.nb_api.dcim.manufacturers.filter(name=name))
            if manufacturers:
                manufacturer = manufacturers[0]
                self.nb_cache['manufacturers'][key] = manufacturer
                return manufacturer.id
            slug = name.lower().replace(' ', '-').replace('/', '-')[:50]
            manufacturer = self.nb_api.dcim.manufacturers.create(name=name, slug=slug)
            self.nb_cache['manufacturers'][key] = manufacturer
            return manufacturer.id
        except Exception as e:
            print(f"  建立廠商失敗 {name}: {e}")
            return None

    def get_or_create_device_type(self, model_name: str = "Standard Server") -> Optional[int]:
        key = model_name.lower()
        if key in self.nb_cache['device_types']:
            return self.nb_cache['device_types'][key].id
        try:
            device_types = list(self.nb_api.dcim.device_types.filter(model=model_name))
            if device_types:
                device_type = device_types[0]
                self.nb_cache['device_types'][key] = device_type
                return device_type.id
            manufacturer_id = self.get_or_create_manufacturer("Generic")
            if not manufacturer_id:
                return None
            slug = model_name.lower().replace(' ', '-').replace('/', '-')[:50]
            device_type = self.nb_api.dcim.device_types.create(
                model=model_name, slug=slug, manufacturer=manufacturer_id,
                u_height=1, is_full_depth=False
            )
            self.nb_cache['device_types'][key] = device_type
            return device_type.id
        except Exception as e:
            print(f"  建立設備類型失敗 {model_name}: {e}")
            return None

    def get_or_create_device_role(self, role_name: str = "PVE") -> Optional[int]:
        key = role_name.lower()
        if key in self.nb_cache['device_roles']:
            return self.nb_cache['device_roles'][key].id
        try:
            roles = list(self.nb_api.dcim.device_roles.filter(name=role_name))
            if roles:
                role = roles[0]
                self.nb_cache['device_roles'][key] = role
                return role.id
            slug = role_name.lower().replace(' ', '-').replace('/', '-')[:50]
            role = self.nb_api.dcim.device_roles.create(
                name=role_name, slug=slug, color="c0c0c0", vm_role=False
            )
            self.nb_cache['device_roles'][key] = role
            return role.id
        except Exception as e:
            print(f"  建立設備角色失敗 {role_name}: {e}")
            return None

    def get_or_create_cluster_type(self, cluster_type_name: str = "Proxmox") -> Optional[int]:
        key = cluster_type_name.lower()
        if key in self.nb_cache['cluster_types']:
            return self.nb_cache['cluster_types'][key].id
        try:
            types = list(self.nb_api.virtualization.cluster_types.filter(name=cluster_type_name))
            if types:
                ct = types[0]
                self.nb_cache['cluster_types'][key] = ct
                return ct.id
            ct = self.nb_api.virtualization.cluster_types.create(
                name=cluster_type_name, slug=cluster_type_name.lower().replace(' ', '-'),
                description="Proxmox Virtual Environment Cluster"
            )
            self.nb_cache['cluster_types'][key] = ct
            return ct.id
        except Exception as e:
            print(f"處理集群類型失敗: {e}")
            return None

    def get_or_create_cluster(self, cluster_name: str, site_id: int, cluster_type_id: int) -> Optional[Dict]:
        try:
            clusters = list(self.nb_api.virtualization.clusters.filter(name=cluster_name))
            if clusters:
                cluster = clusters[0]
                return {'id': cluster.id, 'name': cluster.name}
            cluster = self.nb_api.virtualization.clusters.create(
                name=cluster_name, slug=cluster_name.lower().replace(' ', '-'),
                site=site_id, type=cluster_type_id
            )
            self.nb_cache['clusters'][str(cluster.id)] = cluster
            return {'id': cluster.id, 'name': cluster.name}
        except Exception as e:
            print(f"處理集群失敗: {e}")
            return None

    def check_qemu_agent(self, config: Dict[str, Any]) -> bool:
        if 'agent' in config:
            agent_value = str(config['agent']).strip()
            agent_parts = [part.strip() for part in agent_value.split(',')]
            for part in agent_parts:
                if part == '1' or part == 'enabled=1' or 'fstrim_cloned_disks=1' in part:
                    return True
        return False

    def parse_network_config(self, config_value: str) -> Dict:
        result = {}
        for item in config_value.split(','):
            if '=' in item:
                key, value = item.split('=', 1)
                result[key] = value
        return result

    def get_unique_vm_name(self, vm_name: str, vm_id: str, cluster_id: int) -> str:
        key = f"{vm_name.lower()}::{cluster_id}"
        existing_vm = self.nb_cache['virtual_machines_by_name'].get(key)
        if existing_vm:
            if existing_vm.serial and str(existing_vm.serial) == vm_id:
                return vm_name
            unique_name = f"{vm_name}-{vm_id}"
            print(f"  名稱衝突: {vm_name} 已存在，使用新名稱: {unique_name}")
            return unique_name
        for vm in self.nb_cache['virtual_machines_by_serial'].values():
            if vm.serial and str(vm.serial) == vm_id and vm.cluster and vm.cluster.id == cluster_id:
                if vm.name != vm_name:
                    new_key = f"{vm_name.lower()}::{cluster_id}"
                    if new_key not in self.nb_cache['virtual_machines_by_name']:
                        return vm_name
                    else:
                        unique_name = f"{vm_name}-{vm_id}"
                        print(f"  名稱衝突，使用新名稱: {unique_name}")
                        return unique_name
                return vm_name
        return vm_name

    # ---------- 節點硬體資訊 ----------
    def fetch_node_hardware_info(self, node_name: str) -> Dict[str, Any]:
        try:
            status = self.pve_api.nodes(node_name).status.get()
            cpuinfo = status.get('cpuinfo', {})
            memory = status.get('memory', {})
            rootfs = status.get('rootfs', {}) or status.get('root', {})
            disk_total = rootfs.get('total', 0)
            disk_used = rootfs.get('used', 0)
            disk_free = rootfs.get('avail', disk_total - disk_used)
            return {
                'cpu_cores': cpuinfo.get('cpus', 0),
                'memory_total': memory.get('total', 0),
                'disk_total': disk_total,
                'disk_free': disk_free,
            }
        except Exception as e:
            print(f"    獲取節點硬體資訊失敗 {node_name}: {e}")
            return {}

    # ---------- 設備介面獲取/建立 ----------
    def get_or_create_device_interface(self, device_id: int, iface_name: str, iface_type: str = 'eth',
                                       mac_address: str = None, enabled: bool = True) -> Optional[Any]:
        device_interfaces = self.nb_cache['device_interfaces'].get(device_id, {})
        if iface_name in device_interfaces:
            return device_interfaces[iface_name]
        try:
            iface_data = {
                'device': device_id, 'name': iface_name, 'enabled': enabled, 'type': iface_type
            }
            if mac_address:
                iface_data['mac_address'] = mac_address
            iface = self.nb_api.dcim.interfaces.create(**iface_data)
            self.nb_cache['device_interfaces'].setdefault(device_id, {})[iface_name] = iface
            return iface
        except Exception as e:
            print(f"      建立底層介面失敗 {iface_name}: {e}")
            return None

    # ---------- IP 分配（改進版） ----------
    def assign_ip_to_interface(self, interface, ip_address: str, dns_name: str = None,
                                is_vm_interface: bool = False, owner_name: str = None,
                                vm_running: Optional[bool] = None,
                                owner_id: Optional[str] = None,
                                interface_enabled: Optional[bool] = None) -> Optional[Any]:
        try:
            if '/' not in ip_address:
                ip_with_prefix = f"{ip_address}/24"
            else:
                ip_with_prefix = ip_address

            assigned_object_type = 'virtualization.vminterface' if is_vm_interface else 'dcim.interface'

            # 檢查是否已存在
            existing_ip = self.nb_cache['ip_addresses'].get(ip_with_prefix)
            if not existing_ip:
                # 嘗試查找可能存在的同IP但不同前綴的位址
                ip_only = ip_with_prefix.split('/')[0]
                for addr, ip_obj in self.nb_cache['ip_addresses'].items():
                    if addr.startswith(ip_only + '/'):
                        existing_ip = ip_obj
                        break

            if existing_ip:
                already_here = (existing_ip.assigned_object_id == interface.id
                                and existing_ip.assigned_object_type == assigned_object_type)
                if (not already_here and is_vm_interface
                        and existing_ip.assigned_object_type == 'virtualization.vminterface'):
                    # 兩台 VM 可能都設定了同一組 IP —— 依雙方開機狀態 + 網卡是否
                    # 啟用決定歸屬，而不是誰先同步到就直接搶走。
                    if self._should_keep_existing_ip_owner(existing_ip, ip_with_prefix,
                                                           owner_name, vm_running,
                                                           interface_enabled,
                                                           new_owner_id=owner_id,
                                                           new_iface_name=getattr(interface, 'name', None)):
                        return None

                # 更新已存在的IP
                existing_ip.address = ip_with_prefix  # 更新前綴長度
                existing_ip.assigned_object_type = assigned_object_type
                existing_ip.assigned_object_id = interface.id
                if dns_name:
                    existing_ip.dns_name = dns_name
                existing_ip.save()
                # 更新快取
                self.nb_cache['ip_addresses'][ip_with_prefix] = existing_ip
                return existing_ip

            # 建立新IP
            ip_data = {
                'address': ip_with_prefix,
                'assigned_object_type': assigned_object_type,
                'assigned_object_id': interface.id,
                'status': 'active'
            }
            if dns_name:
                ip_data['dns_name'] = dns_name

            ip_obj = self.nb_api.ipam.ip_addresses.create(**ip_data)
            self.nb_cache['ip_addresses'][ip_with_prefix] = ip_obj
            return ip_obj

        except Exception as e:
            error_msg = str(e)
            print(f"      分配 IP 位址失敗 {ip_address}: {error_msg}")
            # Any IP assignment failure needs a human to look at it, not just the
            # one specific "reassign primary IP" error — otherwise conflicts with a
            # different underlying cause (VRF/prefix validation, overlapping range,
            # etc.) fail silently with nothing but a stdout line.
            owner = owner_name or "Unknown"
            owner_id_resolved = owner_id
            if owner == "Unknown" or not owner_id_resolved:
                try:
                    if is_vm_interface:
                        vm_info = self.nb_api.virtualization.interfaces.get(interface.id)
                        if vm_info and vm_info.virtual_machine:
                            if owner == "Unknown":
                                owner = vm_info.virtual_machine.name
                            if not owner_id_resolved:
                                owner_id_resolved = getattr(vm_info.virtual_machine, 'serial', None)
                    else:
                        dev_info = self.nb_api.dcim.interfaces.get(interface.id)
                        if dev_info and dev_info.device and owner == "Unknown":
                            owner = dev_info.device.name
                except Exception:
                    pass
            holders = self._describe_ip_holders(
                ip_address,
                exclude_type='virtualization.vminterface' if is_vm_interface else 'dcim.interface',
                exclude_id=getattr(interface, 'id', None),
            )
            self.log_ip_conflict_error(owner, ip_address, error_msg, vm_id=owner_id_resolved,
                                       iface_name=getattr(interface, 'name', None), holders=holders)
            return None

    def _should_keep_existing_ip_owner(self, existing_ip, ip_with_prefix: str,
                                       new_owner_name: Optional[str],
                                       new_vm_running: Optional[bool],
                                       new_interface_enabled: Optional[bool] = None,
                                       new_owner_id: Optional[str] = None,
                                       new_iface_name: Optional[str] = None) -> bool:
        """兩台 VM 都設定了同一組 IP 時，依雙方「開機狀態 + 網卡是否啟用」決定歸屬。

        一台 VM 要能真的在網路上用這個 IP，必須同時滿足：開機中，且用來設定
        這個 IP 的那張網卡沒有被關閉（PVE 的 link_down）。兩者缺一視同未在使用：

        - 雙方皆「開機且網卡啟用」：真衝突，無法自動判斷該給誰，發 Discord
          通知交由人工處理，保留原指派（回傳 True）。
        - 恰有一方「開機且網卡啟用」：IP 歸那一台。若目前擁有者正是那一台，
          保留不搬動；否則交回 False 讓呼叫端把 IP 轉移過去。
        - 雙方皆非「開機且網卡啟用」：沒有立即的網路衝突，保留原指派，靜默不處理。
        - 任一方狀態無法確認：保守起見視同衝突，通知後保留原指派。

        回傳 True 代表「不要搬動，保留原本的指派」。
        """
        old_vm_name = 'Unknown'
        old_running = None
        old_iface_enabled = None
        old_vm_cached = None
        old_iface_name = None
        try:
            old_iface = self.nb_api.virtualization.interfaces.get(existing_ip.assigned_object_id)
            old_iface_enabled = getattr(old_iface, 'enabled', None) if old_iface else None
            old_iface_name = getattr(old_iface, 'name', None) if old_iface else None
            old_vm = getattr(old_iface, 'virtual_machine', None) if old_iface else None
            if old_vm:
                old_vm_name = old_vm.name
                old_vm_cached = self.nb_cache['virtual_machines'].get(old_vm.id)
                old_status = getattr(getattr(old_vm_cached, 'status', None), 'value', None)
                old_running = (old_status == 'active')
        except Exception as e:
            print(f"  ⚠ 無法確認 IP {ip_with_prefix} 原擁有者狀態: {e}")

        new_owner_name = new_owner_name or 'Unknown'

        def combine(running, iface_enabled):
            if running is None or iface_enabled is None:
                return None
            return running and iface_enabled

        old_active = combine(old_running, old_iface_enabled)
        new_active = combine(new_vm_running, new_interface_enabled)

        if old_active is None or new_active is None or (old_active and new_active):
            state = lambda r, e: (
                '❔ 狀態未知' if r is None or e is None
                else ('🟢 開機・網卡啟用' if (r and e) else ('🟢 開機・網卡已停用' if r else '🔴 關機'))
            )
            def where(cluster, vmid, iface):
                return '，'.join(p for p in (cluster, f"VMID {vmid}" if vmid else None, iface) if p)

            old_where = where(self._pve_cluster_label(getattr(getattr(old_vm_cached, 'cluster', None), 'name', None)),
                              getattr(old_vm_cached, 'serial', None), old_iface_name)
            new_where = where(self.cluster_name, new_owner_id, new_iface_name)
            ip_host = ip_with_prefix.split('/')[0]
            both_active = bool(old_active and new_active)
            if both_active:
                title = f"IP 衝突：{ip_host}（兩台都在使用）"
                reason = "網路上兩台同時使用此 IP，NetBox 暫時保留給原記錄"
                action = "到 PVE 改掉其中一台的 IP"
            else:
                title = f"IP 衝突：{ip_host}（狀態無法確認）"
                reason = "無法確認是否兩台都在使用此 IP，NetBox 暫時保留給原記錄"
                action = "確認兩台是否都在使用此 IP；是的話到 PVE 改掉其中一台的 IP"
            msg = (
                f"🚨 <b>{title}</b>\n\n"
                f"<b>{old_vm_name}</b>（{old_where}）{state(old_running, old_iface_enabled)} ← NetBox 目前記錄\n"
                f"<b>{new_owner_name}</b>（{new_where}）{state(new_vm_running, new_interface_enabled)}\n"
                f"❌ {reason}\n"
                f"👉 {action}\n"
                f"🔗 {self._nb_ui_url(f'/ipam/ip-addresses/{existing_ip.id}/')}"
            )
            self.send_notification(msg)
            self.stats['ip_conflict_alerts'] = self.stats.get('ip_conflict_alerts', 0) + 1
            self.error_log.append({
                'timestamp': time.strftime("%Y-%m-%d %H:%M:%S"),
                'vm_name': new_owner_name,
                'ip_address': f"{ip_with_prefix} ↔ {old_vm_name}",
                'error': 'two VMs configured with the same IP',
            })
            self._record_ip_conflict(new_owner_name, new_owner_id, ip_with_prefix, old_vm_name)
            return True

        if new_active and not old_active:
            # NetBox 不允許在 IP 仍被設為某物件的 Primary IP 時重新指派它的
            # assigned_object（會丟 400：Cannot reassign IP address while it
            # is designated as the primary IP for the parent object）。這在
            # clone 情境特別常見：新 clone 出來的 VM 開機、舊機關機但兩者
            # IP 相同，若不先清掉舊 VM 的 primary_ip4/6 參照，重新指派一定
            # 會被擋下、整個落入「無法處理」的衝突通知分支。
            if old_vm_cached is not None:
                self._clear_stale_primary_ip(old_vm_cached, existing_ip)
            print(f"  🔁 IP {ip_with_prefix} 原屬 {old_vm_name}（未在使用），轉移給 {new_owner_name}（開機且網卡啟用）")
            return False

        # old_active and not new_active：IP 應留給正在使用中的原擁有者
        return True

    def _clear_stale_primary_ip(self, vm_obj, ip_obj) -> None:
        """若 vm_obj 的 primary_ip4/6 仍指向 ip_obj，先清掉再讓呼叫端重新指派。"""
        try:
            changed = False
            for field in ('primary_ip4', 'primary_ip6'):
                current = getattr(vm_obj, field, None)
                if current is not None and getattr(current, 'id', None) == ip_obj.id:
                    setattr(vm_obj, field, None)
                    changed = True
            if changed:
                vm_obj.save()
        except Exception as e:
            print(f"  ⚠ 清除舊 VM 的 Primary IP 參照失敗: {e}")

    # ---------- 節點網路介面同步 ----------
    def sync_node_network_interfaces(self, device, node_name: str, network_data: List[Dict]):
        print(f"    正在同步節點網路介面: {node_name}")
        device_id = device.id
        device_interfaces = self.nb_cache['device_interfaces'].get(device_id, {})
        for iface_data in network_data:
            iface_name = iface_data.get('iface')
            if not iface_name:
                continue
            iface_type = iface_data.get('type', '').lower()
            if iface_type not in ['eth', 'bridge', 'bond']:
                continue
            mac_address = iface_data.get('address', '').lower() or None
            enabled = iface_data.get('active', 0) == 1
            nb_iface_data = {
                'device': device_id, 'name': iface_name, 'mac_address': mac_address, 'enabled': enabled
            }
            if iface_type == 'eth':
                nb_iface_data['type'] = '1000base-t'
            elif iface_type == 'bridge':
                nb_iface_data['type'] = 'bridge'
                bridge_ports = iface_data.get('bridge_ports', '')
                if bridge_ports:
                    first_port = bridge_ports.split(',')[0].strip()
                    port_iface = self.get_or_create_device_interface(
                        device_id, first_port, iface_type='eth', mac_address=None, enabled=True
                    )
                    if port_iface:
                        nb_iface_data['bridge'] = port_iface.id
            elif iface_type == 'bond':
                nb_iface_data['type'] = 'bond'
            gateway = iface_data.get('gateway')
            if gateway:
                nb_iface_data['gateway'] = gateway
            if iface_name in device_interfaces:
                nb_iface = device_interfaces[iface_name]
                for key, value in nb_iface_data.items():
                    if key != 'device':
                        setattr(nb_iface, key, value)
                try:
                    nb_iface.save()
                except Exception as e:
                    print(f"      更新設備介面失敗 {iface_name}: {e}")
                    continue
            else:
                try:
                    nb_iface = self.nb_api.dcim.interfaces.create(**nb_iface_data)
                    self.nb_cache['device_interfaces'].setdefault(device_id, {})[iface_name] = nb_iface
                except Exception as e:
                    print(f"      建立設備介面失敗 {iface_name}: {e}")
                    continue
            cidr = iface_data.get('cidr')
            if cidr:
                self.assign_ip_to_interface(nb_iface, cidr, dns_name=f"{node_name}.local",
                                            is_vm_interface=False, owner_name=device.name)

    # ---------- 節點同步 ----------
    def sync_pve_nodes_to_netbox(self) -> Tuple[bool, Dict[str, Any], Dict]:
        print("\n開始同步 PVE 節點...")
        settings = self.cluster_config.get('settings', {}) if self.cluster_config else {}
        site_name = settings.get('site_name', 'Main Datacenter')
        cluster_type_name = settings.get('cluster_type', 'Proxmox')
        netbox_cluster_name = settings.get('cluster_name', 'Proxmox Cluster')

        site_id = self.get_or_create_site(site_name)
        if not site_id:
            print("✗ 無法獲取或建立站點")
            return False, {}, {}
        cluster_type_id = self.get_or_create_cluster_type(cluster_type_name)
        if not cluster_type_id:
            print("✗ 無法獲取或建立集群類型")
            return False, {}, {}
        cluster = self.get_or_create_cluster(netbox_cluster_name, site_id, cluster_type_id)
        if not cluster:
            print("✗ 無法獲取或建立集群")
            return False, {}, {}
        print(f"  使用集群: {cluster['name']} (ID: {cluster['id']})")
        default_device_role = self.sync_config.get('default_node_role', 'PVE')
        default_device_type = self.sync_config.get('default_node_type', 'Standard Server')
        devices = {}
        success_count = 0
        for node in self.pve_cache['nodes']:
            pve_node_name = node['node']   # original PVE node name (used as devices dict key)
            node_name = pve_node_name      # may be overridden below if name collision
            node_status = node.get('status', 'unknown')
            # Prefer cluster-scoped lookup so same-named nodes in different clusters
            # don't collide (e.g. both clusters having a node named 'pve').
            # Also check the collision-fallback name ({node}-{cluster_name}) in case a
            # previous sync had to rename due to a (name, site) uniqueness conflict.
            collision_name = f"{node_name}-{self.cluster_name}".lower()
            device = (
                self.nb_cache['devices'].get(f"{node_name.lower()}::{cluster['id']}")
                or self.nb_cache['devices'].get(f"{collision_name}::{cluster['id']}")
                or self.nb_cache['devices'].get(node_name.lower())
            )
            # Reject match if it belongs to a different cluster
            if device and getattr(getattr(device, 'cluster', None), 'id', None) != cluster['id']:
                device = None
            if not device:
                print(f"  → 設備 {node_name} 不存在，嘗試自動建立...")
                device_role_id = self.get_or_create_device_role(default_device_role)
                if not device_role_id:
                    print(f"  ✗ 無法取得設備角色，跳過節點 {node_name}")
                    continue
                device_type_id = self.get_or_create_device_type(default_device_type)
                if not device_type_id:
                    print(f"  ✗ 無法取得設備類型，跳過節點 {node_name}")
                    continue
                try:
                    device = self.nb_api.dcim.devices.create(
                        name=node_name,
                        role=device_role_id,
                        device_type=device_type_id,
                        site=site_id,
                        status='active' if node_status == 'online' else 'offline',
                        cluster=cluster['id'],
                    )
                except Exception as e:
                    # Fallback: pynetbox may fail on NetBox 4.6+ 'location' bug;
                    # use Django ORM directly which bypasses the API validation quirk.
                    try:
                        from dcim.models import Device
                        create_name = node_name
                        try:
                            device_orm = Device.objects.create(
                                name=create_name,
                                role_id=device_role_id,
                                device_type_id=device_type_id,
                                site_id=site_id,
                                status='active' if node_status == 'online' else 'offline',
                                cluster_id=cluster['id'],
                            )
                        except Exception:
                            # (name, site) unique constraint — suffix with cluster name
                            create_name = f"{node_name}-{self.cluster_name}"
                            device_orm = Device.objects.create(
                                name=create_name,
                                role_id=device_role_id,
                                device_type_id=device_type_id,
                                site_id=site_id,
                                status='active' if node_status == 'online' else 'offline',
                                cluster_id=cluster['id'],
                            )
                            print(f"  ⚠ 名稱衝突，改用: {create_name}")
                        # Fetch back via API so we get a pynetbox object
                        device = self.nb_api.dcim.devices.get(device_orm.pk)
                        node_name = create_name  # update local var so cache uses correct key
                    except Exception as e2:
                        print(f"  ✗ 建立設備失敗 {node_name}: {e} / {e2}")
                        continue
                self.nb_cache['devices'][node_name.lower()] = device
                self.nb_cache['devices'][f"{node_name.lower()}::{cluster['id']}"] = device
                self._newly_created_nodes.add(node_name.lower())
                print(f"  ✓ 成功建立設備: {node_name} (ID: {device.id})")
            # 更新設備狀態（跳過剛建立的節點；正確比對 pynetbox Status 物件）
            if node_name.lower() not in self._newly_created_nodes:
                try:
                    old_val = getattr(device.status, 'value', str(device.status))
                    new_val = 'active' if node_status == 'online' else 'offline'
                    if old_val != new_val:
                        device.status = new_val
                        device.save()
                        print(f"  設備狀態更新: {node_name} {old_val} → {new_val}")
                except Exception as e:
                    print(f"  更新設備狀態失敗: {e}")
            # 同步硬體資訊
            hw_info = self.fetch_node_hardware_info(node_name)
            if hw_info:
                try:
                    comments = device.comments or ""
                    sync_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    hw_line = f"\n### 硬體資訊 (最後同步: {sync_time})\n- CPU核心: {hw_info['cpu_cores']}\n- 記憶體: {hw_info['memory_total'] / (1024**3):.1f} GB\n- 磁碟總容量: {hw_info['disk_total'] / (1024**3):.1f} GB\n- 磁碟可用: {hw_info['disk_free'] / (1024**3):.1f} GB"
                    if "### 硬體資訊" in comments:
                        parts = comments.split("### 硬體資訊")
                        comments = parts[0] + hw_line
                    else:
                        comments += hw_line
                    device.comments = comments
                    if self.custom_fields_created:
                        cf = dict(device.custom_fields or {})
                        cf.update({
                            'host_cpu_cores': hw_info['cpu_cores'],
                            'host_memory': f"{hw_info['memory_total'] / (1024**3):.1f} GB",
                            'host_disk_size': f"{hw_info['disk_total'] / (1024**3):.1f} GB",
                            'host_disk_free': f"{hw_info['disk_free'] / (1024**3):.1f} GB",
                        })
                        device.custom_fields = cf
                    device.save()
                except Exception as e:
                    print(f"  更新設備硬體資訊失敗 {node_name}: {e}")
            # 同步網路介面
            try:
                network_data = self.pve_api.nodes(pve_node_name).network.get()
                if network_data:
                    self.sync_node_network_interfaces(device, pve_node_name, network_data)
            except Exception as e:
                print(f"  獲取節點網路資訊失敗: {e}")
            # Always key by original PVE node name so VM sync can look up the device
            devices[pve_node_name.lower()] = device
            success_count += 1
        print(f"  節點同步完成: {success_count}/{len(self.pve_cache['nodes'])} 個節點")
        if success_count > 0:
            return True, devices, cluster
        else:
            return False, {}, {}

    # ---------- VM Agent 網路 ----------
    def get_vm_agent_network_info(self, node_name: str, vm_id: int, vm_type: str = 'qemu') -> Tuple[Dict[str, List[Dict]], Dict[str, str]]:
        try:
            if vm_type == 'qemu':
                interfaces = self.pve_api.nodes(node_name).qemu(vm_id).agent('network-get-interfaces').get()
            else:
                return {}, {}
            interface_data = {}
            mac_to_interface = {}
            for iface in interfaces.get('result', []):
                if 'name' in iface and 'hardware-address' in iface:
                    iface_name = iface['name']
                    mac_address = iface['hardware-address'].lower()
                    mac_to_interface[mac_address] = iface_name
                    interface_data[iface_name] = iface.get('ip-addresses', [])
            return interface_data, mac_to_interface
        except ResourceException as e:
            if "is not running" in str(e):
                pass
        except Exception:
            pass
        return {}, {}

    # ---------- MAC 位址設定（NetBox 4.6+ 使用獨立 MACAddress 物件） ----------
    def set_vm_interface_mac(self, vm_interface, mac_address: str, vm_name: str = None):
        """Create/update a dcim.MACAddress for the VMInterface and set it as primary.

        Two different PVE VMs can legitimately report the same hardware-address
        (e.g. a clone whose NIC MAC was never regenerated). NetBox refuses to
        move a MACAddress that is another object's primary MAC, so failures here
        are caught and reported instead of raised — a MAC conflict must never
        block syncing the interface's IP address.
        """
        try:
            mac_lower = mac_address.lower()
            existing_mac = self.nb_cache['mac_addresses'].get(mac_lower)
            if existing_mac:
                # Already exists — ensure it's assigned to this interface and set as primary
                if getattr(existing_mac, 'assigned_object_id', None) != vm_interface.id:
                    existing_mac.assigned_object_type = 'virtualization.vminterface'
                    existing_mac.assigned_object_id = vm_interface.id
                    existing_mac.save()
                # Set primary_mac_address on the interface if not already set
                current_primary = getattr(vm_interface, 'primary_mac_address', None)
                if not current_primary or (hasattr(current_primary, 'id') and current_primary.id != existing_mac.id):
                    vm_interface.primary_mac_address = existing_mac.id
                    vm_interface.save()
            else:
                # Create new MACAddress assigned to this VMInterface
                mac_obj = self.nb_api.dcim.mac_addresses.create(
                    mac_address=mac_address,
                    assigned_object_type='virtualization.vminterface',
                    assigned_object_id=vm_interface.id,
                )
                self.nb_cache['mac_addresses'][mac_lower] = mac_obj
                # Set it as primary
                vm_interface.primary_mac_address = mac_obj.id
                vm_interface.save()
        except Exception as e:
            print(f"      設定 MAC 位址失敗 {mac_address}: {e}")
            self.log_mac_conflict_error(vm_name or "Unknown", mac_address, str(e))

    # ---------- VM 介面處理 ----------
    def process_vm_interfaces(self, vm, vm_config: Dict, agent_interfaces: Dict, mac_to_interface: Dict,
                              device, vm_status: str = '') -> Tuple[int, Optional[Any], List[Dict]]:
        interface_count = 0
        primary_ip = None
        primary_ip_value = None
        interfaces_data = []
        for config_key, config_value in vm_config.items():
            if not config_key.startswith('net'):
                continue
            interface_count += 1
            try:
                config = self.parse_network_config(config_value)
                mac_address = None
                for model in ['virtio', 'e1000', 'vmxnet3', 'rtl8139']:
                    if model in config:
                        mac_address = config[model]
                        break
                # link_down=1 in PVE config means the vNIC cable is disconnected
                enabled = config.get('link_down', '0') != '1'
                vm_interfaces = self.nb_cache['vm_interfaces'].get(vm.id, {})
                bridge_name = config.get('bridge', '')
                # Create the bridge interface on the node device so it's visible in the node's interface list.
                # VMInterface.bridge is a self-referential FK (VMInterface→VMInterface) so we must NOT
                # pass the dcim.Interface id here — just create the node bridge and leave VM bridge unset.
                if bridge_name:
                    self.get_or_create_device_interface(
                        device.id, bridge_name, iface_type='bridge', mac_address=None, enabled=True
                    )
                if config_key in vm_interfaces:
                    vm_interface = vm_interfaces[config_key]
                    enabled_changed = vm_interface.enabled != enabled
                    if enabled_changed:
                        vm_interface.enabled = enabled
                    if mac_address:
                        self.set_vm_interface_mac(vm_interface, mac_address, vm_name=vm.name)
                        # set_vm_interface_mac only saves the interface in some branches;
                        # ensure the enabled change is always persisted
                        if enabled_changed:
                            vm_interface.save()
                    else:
                        vm_interface.save()
                else:
                    iface_create_data = {
                        'virtual_machine': vm.id, 'name': config_key, 'enabled': enabled
                    }
                    vm_interface = self.nb_api.virtualization.interfaces.create(**iface_create_data)
                    self.nb_cache['vm_interfaces'].setdefault(vm.id, {})[config_key] = vm_interface
                    if mac_address:
                        self.set_vm_interface_mac(vm_interface, mac_address, vm_name=vm.name)
                iface_data = {
                    'name': config_key, 'mac_address': mac_address or '', 'bridge': bridge_name
                }
                interfaces_data.append(iface_data)
                agent_iface_name = mac_to_interface.get(mac_address.lower()) if mac_address else None
                if agent_iface_name and agent_iface_name in agent_interfaces:
                    ip_addresses = agent_interfaces[agent_iface_name]
                    for ip_info in ip_addresses:
                        if ip_info['ip-address-type'] == 'ipv4' and not ip_info['ip-address'].startswith('127.'):
                            ip_addr = ip_info['ip-address']
                            prefix_len = ip_info['prefix']
                            full_addr = f"{ip_addr}/{prefix_len}"
                            ip_obj = self.assign_ip_to_interface(
                                vm_interface, full_addr, f"{vm.name}.local",
                                is_vm_interface=True, owner_name=vm.name,
                                vm_running=(vm_status == 'running'),
                                owner_id=getattr(vm, 'serial', None),
                                interface_enabled=enabled
                            )
                            if ip_obj:
                                # 一台 VM 可能同時有多個 IPv4（如 172.17.*.* 與 172.20.*.*），
                                # 若每次同步時憑介面/回應順序挑第一個當 Primary IPv4，順序不保證
                                # 穩定就會造成 Primary IPv4 在同步之間漂移、觸發假的 IP 變更通知。
                                # 固定規則：永遠選數值最小的 IPv4 當 Primary，確保結果穩定可重現。
                                try:
                                    ip_value = int(ipaddress.IPv4Address(ip_addr))
                                except ValueError:
                                    ip_value = None
                                if primary_ip is None or (
                                    ip_value is not None and (primary_ip_value is None or ip_value < primary_ip_value)
                                ):
                                    primary_ip = ip_obj
                                    primary_ip_value = ip_value
            except Exception as e:
                print(f"    處理介面失敗 {config_key}: {e}")
        return interface_count, primary_ip, interfaces_data

    # ---------- VM 磁碟處理 ----------
    def process_vm_disks(self, vm, vm_config: Dict) -> Tuple[int, int]:
        disk_count = 0
        disk_size = 0
        for config_key, config_value in vm_config.items():
            if config_key.startswith(('scsi', 'virtio', 'sata', 'ide', 'efidisk', 'rootfs')):
                if 'media=cdrom' not in str(config_value):
                    success, size_mb = self.create_virtual_disk(vm, config_key, config_value)
                    if success:
                        disk_count += 1
                        disk_size += size_mb
        return disk_count, disk_size

    def create_virtual_disk(self, vm, disk_name: str, disk_config: str) -> Tuple[bool, int]:
        try:
            config = self.parse_network_config(disk_config)
            size_str = config.get('size', '0')
            size_mb = 0
            try:
                if size_str.endswith('G'):
                    size_mb = int(size_str[:-1]) * 1024
                elif size_str.endswith('T'):
                    size_mb = int(size_str[:-1]) * 1024 * 1024
                elif size_str.endswith('M'):
                    size_mb = int(size_str[:-1])
                elif size_str.endswith('K'):
                    size_mb = int(size_str[:-1]) // 1024
                else:
                    size_mb = int(size_str) // (1024 * 1024)
            except (ValueError, AttributeError):
                pass
            if size_mb <= 0:
                return False, 0
            vm_disks = self.nb_cache['vm_disks'].get(vm.id, {})
            if disk_name in vm_disks:
                disk = vm_disks[disk_name]
                disk.size = size_mb
                disk.save()
            else:
                disk = self.nb_api.virtualization.virtual_disks.create(
                    virtual_machine=vm.id, name=disk_name, size=size_mb,
                    description=f"Proxmox disk: {disk_name}"
                )
                self.nb_cache['vm_disks'].setdefault(vm.id, {})[disk_name] = disk
            return True, size_mb
        except Exception as e:
            print(f"    建立虛擬磁碟失敗 {disk_name}: {e}")
            return False, 0

    # ---------- 增量同步相關 ----------

    def _parse_disk_summary(self, vm_config: Dict[str, Any]) -> Dict[str, str]:
        """從 vm_config 提取磁碟 key → size 對應表。"""
        import re
        disks = {}
        for key, value in vm_config.items():
            if key.startswith(('scsi', 'virtio', 'ide', 'sata', 'efidisk', 'tpmstate')):
                val_str = str(value)
                m = re.search(r'size=([^,]+)', val_str)
                disks[key] = m.group(1) if m else val_str[:80]
        return disks

    @staticmethod
    def _norm_desc(s) -> str:
        """Normalize description: unify line endings, strip whitespace."""
        return (s or '').replace('\r\n', '\n').replace('\r', '\n').strip()

    @staticmethod
    def _parse_expected_node(description: str) -> Optional[str]:
        """從 VM 描述 (Notes) 解析使用者標記的預期節點。

        支援格式如 "node: 181"、"node：181"（半形/全形冒號皆可，
        且不區分大小寫，Node/NODE/node 皆可）、或中文標記
        "預設放在PVE205" / "預設放在: PVE205"（冒號可省略），
        必須獨佔一行。找不到則回傳 None。
        """
        import re
        if not description:
            return None
        m = re.search(r'(?im)^\s*(?:node\s*[:：]\s*|預設放在\s*[:：]?\s*)(\S+)\s*$', description)
        return m.group(1).strip() if m else None

    def _node_recent_tasks(self, node_name: str, max_age_seconds: int = 7200) -> List[Dict]:
        """Recent PVE tasks on ``node_name``, cached per sync run so every
        drift/change notification that wants an operator doesn't re-fetch
        the same task list from the PVE API once per VM."""
        if not node_name:
            return []
        cache = getattr(self, '_recent_tasks_cache', None)
        if cache is None:
            cache = self._recent_tasks_cache = {}
        if node_name in cache:
            return cache[node_name]
        try:
            since_ts = int(time.time()) - max_age_seconds
            tasks = self.pve_api.nodes(node_name).tasks.get(since=since_ts, limit=200)
        except Exception as exc:
            print(f"  ⚠️ 無法取得節點 {node_name} 操作記錄以標示操作者: {exc}")
            tasks = []
        cache[node_name] = tasks
        return tasks

    def _lookup_operator(self, vmid: int, node_name: Optional[str] = None,
                         task_types: Optional[set] = None, max_age_seconds: int = 7200) -> Optional[str]:
        """Best-effort: the PVE user who most recently ran a matching
        (status OK) task against this VM, so a detected change (migration,
        config/rename/tag/power-state drift, ...) can be attributed to
        whoever triggered it in Proxmox. Checks ``node_name`` first (cheap,
        cached); if nothing matches there — e.g. a migration logged on the
        source node instead of the destination — falls back to every other
        known node. Returns None when nothing matches at all (changed via an
        API token, or outside the time window); callers should then omit the
        operator line rather than guess."""
        def _match(nodes):
            candidates = []
            for node in nodes:
                for t in self._node_recent_tasks(node, max_age_seconds):
                    if str(t.get('id', '')) != str(vmid):
                        continue
                    if t.get('status') != 'OK':
                        continue
                    if task_types and t.get('type') not in task_types:
                        continue
                    candidates.append(t)
            return candidates

        candidates = _match([node_name]) if node_name else []
        if not candidates:
            other_nodes = [n for n in self.pve_cache.get('vms_by_node', {}) if n != node_name]
            candidates = _match(other_nodes)
        if not candidates:
            return None
        candidates.sort(key=lambda t: t.get('endtime') or t.get('starttime') or 0, reverse=True)
        return candidates[0].get('user')

    @staticmethod
    def _operator_line(operator: Optional[str]) -> str:
        """"👤 操作者: ..." line for a notification, or "" when no operator
        could be determined (omitted rather than shown as "unknown")."""
        return f"👤 操作者: <code>{operator}</code>\n" if operator else ""

    def _write_drift_event(self, vm_name: str, vmid: int, drift_type: str,
                           field_name: str, old_value: str, new_value: str,
                           notified: bool = False):
        """Write a PveDriftEvent record via Django ORM. No-op outside Django context."""
        try:
            from pve_sync_plugin.models import PveDriftEvent
            kwargs = dict(
                vm_name=vm_name,
                vmid=vmid,
                cluster_name=self.cluster_name,
                drift_type=drift_type,
                field_name=field_name,
                old_value=str(old_value),
                new_value=str(new_value),
                notified_telegram=notified,
            )
            if self.job_id:
                kwargs['sync_job_id'] = self.job_id
            PveDriftEvent.objects.create(**kwargs)
        except Exception as e:
            print(f"  ⚠ 無法寫入漂移事件記錄: {e}")

    def detect_new_vm(self, vm_id: int, vm_name: str, node_name: str, last_config=None):
        """若此 vmid 在先前同步中不存在（但叢集有先前記錄），視為新增 VM。"""
        if not self.enhanced_mode or not self.state_db:
            return
        if not self._known_vmids:
            return  # 首次同步，無先前記錄，不觸發
        if last_config:
            return  # 已有記錄，不是新增
        print(f"🆕 VM {vm_name} 新增偵測 (ID: {vm_id}, 節點: {node_name})")
        self.stats['config_drifts_detected'] += 1
        operator = self._lookup_operator(vm_id, node_name, task_types={"qmcreate", "qmclone", "qmrestore"})
        new_msg = (
            f"🆕 <b>VM 新增偵測</b>\n\n"
            f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vm_id})\n"
            f"{self._operator_line(operator)}"
            f"🔀 叢集: {self.cluster_name}\n"
            f"📌 節點: <code>{node_name}</code>\n"
            f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}"
        )
        self.send_notification(new_msg)
        self._write_drift_event(vm_name, vm_id, 'vm_created', 'vmid', '', str(vm_id), notified=True)

    def detect_deleted_vms(self, seen_vmids: set, cluster_id: int = None):
        """偵測並清理 NetBox 中已從 PVE 刪除的 VM（含 IP）。"""

        # ── 1. 舊有：drift 通知（依賴 state_db）──
        if self.enhanced_mode and self.state_db and self._known_vmids:
            deleted_vmids = set(self._known_vmids.keys()) - seen_vmids
            for vmid in deleted_vmids:
                info = self._known_vmids[vmid]
                vm_name = info.get('vm_name') or f"VM-{vmid}"
                node_name = info.get('node') or 'unknown'
                try:
                    from pve_sync_plugin.models import PveDriftEvent
                    if PveDriftEvent.objects.filter(
                        vmid=vmid, cluster_name=self.cluster_name, drift_type='vm_deleted'
                    ).exists():
                        continue
                except Exception:
                    pass
                print(f"🗑️ VM {vm_name} 刪除偵測 (ID: {vmid}, 上次節點: {node_name})")
                self.stats['config_drifts_detected'] += 1
                operator = self._lookup_operator(vmid, info.get('node'), task_types={"qmdestroy"})
                del_msg = (
                    f"🗑️ <b>VM 刪除偵測</b>\n\n"
                    f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vmid})\n"
                    f"{self._operator_line(operator)}"
                    f"🔀 叢集: {self.cluster_name}\n"
                    f"📌 上次節點: <code>{node_name}</code>\n"
                    f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                    f"⚠️ 此 VM 已從 Proxmox 中移除。"
                )
                self._deleted_vm_notices.append((vmid, del_msg))
                self._write_drift_event(vm_name, vmid, 'vm_deleted', 'vmid', str(vmid), '', notified=True)

        # ── 2. 主動清理：刪除 NetBox 中已不存在於 PVE 的 VM 及其 IP ──
        if not cluster_id:
            return

        failed_nodes = self.pve_cache.get('failed_nodes', set())
        if failed_nodes:
            print(f"⚠️ 節點 API 失敗，跳過其 VM 清理: {failed_nodes}")

        try:
            from django.contrib.contenttypes.models import ContentType
            from virtualization.models import VirtualMachine, VMInterface
            from ipam.models import IPAddress

            seen_serials = {str(v) for v in seen_vmids}
            stale_vms = list(
                VirtualMachine.objects
                .filter(cluster_id=cluster_id)
                .exclude(serial='')
                .exclude(serial__isnull=True)
                .exclude(serial__in=seen_serials)
                .select_related('device')
            )

            if not stale_vms:
                return

            from pve_sync_plugin.models import PveDriftEvent

            vm_ct = ContentType.objects.get_for_model(VMInterface)
            for vm in stale_vms:
                device_name = vm.device.name.lower() if vm.device else None
                if device_name and device_name in failed_nodes:
                    print(f"  ⏭️ 跳過 {vm.name} (VMID {vm.serial})：節點 {vm.device.name} API 失敗")
                    continue

                vm_name_str = vm.name
                vmid_int = int(vm.serial)

                iface_ids = list(
                    VMInterface.objects.filter(virtual_machine=vm).values_list('id', flat=True)
                )
                ip_deleted = 0
                if iface_ids:
                    ip_deleted, _ = IPAddress.objects.filter(
                        assigned_object_type=vm_ct,
                        assigned_object_id__in=iface_ids,
                    ).delete()

                vm.delete()
                print(f"  🗑️ 已刪除 VM {vm_name_str} (VMID {vmid_int}) 及 {ip_deleted} 個 IP")
                self.stats['config_drifts_detected'] += 1

                # 寫入漂移事件（避免與 section 1 重複）
                already_logged = PveDriftEvent.objects.filter(
                    vmid=vmid_int,
                    cluster_name=self.cluster_name,
                    drift_type='vm_deleted',
                ).exists()
                if not already_logged:
                    self._write_drift_event(
                        vm_name_str, vmid_int, 'vm_deleted', 'vmid',
                        str(vmid_int), '', notified=False,
                    )
                    del_msg = (
                        f"🗑️ <b>VM 已從 NetBox 清除</b>\n\n"
                        f"🖥️ 名稱: <b>{vm_name_str}</b> (VMID: {vmid_int})\n"
                        f"🔀 叢集: {self.cluster_name}\n"
                        f"🧹 已清除 IP 記錄: {ip_deleted} 個\n"
                        f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                        f"⚠️ 此 VM 已從 Proxmox 刪除，NetBox 記錄已自動移除。"
                    )
                    self._deleted_vm_notices.append((vmid_int, del_msg))

        except Exception as exc:
            import traceback
            print(f"⚠️ 清理孤兒 VM 失敗: {exc}")
            traceback.print_exc()

    def _send_deleted_vm_notices(self):
        """Send the deletions found by this sync, except VMs whose deletion
        task was already announced (with its operator) by sync_vm_tasks."""
        notices, self._deleted_vm_notices = self._deleted_vm_notices, []
        if not notices:
            return
        announced = set()
        try:
            import datetime as _dt
            from django.utils import timezone
            from pve_sync_plugin.models import PveVmTaskLog

            announced = set(
                PveVmTaskLog.objects.filter(
                    cluster_name=self.cluster_name,
                    task_type="qmdestroy",
                    vmid__in=[vmid for vmid, _ in notices],
                    notified_telegram=True,
                    start_time__gte=timezone.now() - _dt.timedelta(days=2),
                ).values_list("vmid", flat=True)
            )
        except Exception as exc:
            print(f"  ⚠️ 無法查詢 VM 刪除操作記錄: {exc}")
        for vmid, msg in notices:
            if vmid in announced:
                print(f"  ℹ️ VMID {vmid} 的刪除已由操作記錄通知，不重複發送")
                continue
            self.send_notification(msg)

    def _apply_log_retention(self):
        """依 PvePluginSettings.log_retention_days 清理過期記錄。"""
        try:
            import datetime as _dt
            from django.utils import timezone
            from pve_sync_plugin.models import PveDriftEvent, PvePluginSettings, PveVmTaskLog
            days = PvePluginSettings.load().log_retention_days
            if not days:
                return
            cutoff = timezone.now() - _dt.timedelta(days=days)
            d_del, _ = PveDriftEvent.objects.filter(created__lt=cutoff).delete()
            t_del, _ = PveVmTaskLog.objects.filter(start_time__lt=cutoff).delete()
            if d_del or t_del:
                print(f"  🧹 Log 清理：刪除 {d_del} 筆漂移事件、{t_del} 筆操作記錄（>{days} 天）")
        except Exception as exc:
            print(f"  ⚠️ Log 清理失敗: {exc}")
        # Also clean up state_db vm_config_history (keep latest row per VM, remove old history)
        if self.state_db:
            try:
                from pve_sync_plugin.models import PvePluginSettings
                days = PvePluginSettings.load().log_retention_days
                if days:
                    h_del = self.state_db.cleanup_old_history(self.cluster_name, days)
                    if h_del:
                        print(f"  🧹 state_db 清理：刪除 {h_del} 筆舊配置歷史（>{days} 天）")
            except Exception as exc:
                print(f"  ⚠️ state_db 歷史清理失敗: {exc}")

    def sync_vm_tasks(self, netbox_cluster_id=None):
        """從 PVE 各節點抓取 VM 操作記錄（建立/刪除/Clone/遷移）並同步到 NetBox。"""
        import calendar
        import datetime as _dt
        try:
            from django.utils import timezone
            from pve_sync_plugin.models import PveVmTaskLog
        except ImportError:
            return

        _utc = _dt.timezone.utc
        VM_TASK_TYPES = {
            "qmcreate", "qmdestroy", "qmclone", "qmmigrate", "qmrestore",
            "qmstart", "qmstop", "qmshutdown", "qmreboot",
        }
        NOTIFY_TYPES  = {"qmdestroy", "qmclone", "qmrestore", "qmshutdown", "qmstop"}
        TASK_LABELS   = {
            "qmcreate":   "🆕 VM 建立",
            "qmdestroy":  "🗑️ VM 刪除",
            "qmclone":    "📋 VM Clone",
            "qmmigrate":  "🔀 VM 遷移",
            "qmrestore":  "♻️ VM 還原",
            "qmstart":    "▶️ VM 開機",
            "qmstop":     "⏹️ VM 強制關機",
            "qmshutdown": "🔽 VM 正常關機",
            "qmreboot":   "🔄 VM 重新開機",
        }

        # vmid → vm_name，只取本叢集的 VM：不同叢集可能有相同 VMID，
        # 混用會把別的叢集的 VM 名稱套到這裡的操作記錄上。
        # 先用 NetBox 中屬於本叢集的 VM（含 PVE 上已刪除者），再以 PVE 現況覆蓋。
        vmid_to_name: dict = {}
        if netbox_cluster_id is not None:
            suffix = f"::{netbox_cluster_id}"
            for key, vm in self.nb_cache.get("virtual_machines_by_serial", {}).items():
                if not key.endswith(suffix):
                    continue
                try:
                    vmid_to_name[int(vm.serial)] = vm.name
                except (ValueError, TypeError, AttributeError):
                    pass
        for vms in self.pve_cache.get("vms_by_node", {}).values():
            for pve_vm in vms:
                try:
                    if pve_vm.get("name"):
                        vmid_to_name[int(pve_vm["vmid"])] = pve_vm["name"]
                except (KeyError, ValueError, TypeError):
                    pass

        # 只通知最近 2 小時內的操作（避免首次匯入時大量通知）
        notify_cutoff = time.time() - 7200

        # 從上次已存記錄的最新時間起算（+1 秒避免邊界重複）；首次則抓 30 天
        latest = PveVmTaskLog.objects.filter(
            cluster_name=self.cluster_name
        ).order_by("-start_time").values_list("start_time", flat=True).first()
        if latest:
            since_ts = int(calendar.timegm(latest.utctimetuple())) + 1
        else:
            since_ts = int(time.time()) - 30 * 86400

        # Pre-fetch existing UPIDs in the window → O(1) lookup instead of N+1 queries
        since_dt = _dt.datetime.fromtimestamp(since_ts, tz=_utc)
        existing_upids: set = set(
            PveVmTaskLog.objects
            .filter(cluster_name=self.cluster_name, start_time__gte=since_dt)
            .values_list("upid", flat=True)
        )
        new_upids: set = set()  # UPIDs inserted this run (avoid duplicates within same run)
        new_count = 0

        for node_name in self.pve_cache.get("vms_by_node", {}):
            try:
                tasks = self.pve_api.nodes(node_name).tasks.get(since=since_ts, limit=1000)
            except Exception as exc:
                print(f"  ⚠️ 無法取得節點 {node_name} 的操作記錄: {exc}")
                continue

            for task in tasks:
                if task.get("type") not in VM_TASK_TYPES:
                    continue

                upid = task.get("upid", "")
                if not upid:
                    continue

                vmid_str = task.get("id", "")
                try:
                    vmid = int(vmid_str)
                except (ValueError, TypeError):
                    continue

                # UPID 去重（使用預先撈取的集合，避免 N+1 查詢）
                if upid in existing_upids or upid in new_upids:
                    continue

                task_type = task.get("type")
                operator  = task.get("user", "unknown")
                start_ts  = task.get("starttime")
                end_ts    = task.get("endtime")
                status    = task.get("status", "") or ""
                vm_name   = vmid_to_name.get(vmid, f"VM-{vmid}")

                start_dt = _dt.datetime.fromtimestamp(start_ts, tz=_utc) if start_ts else timezone.now()
                end_dt   = _dt.datetime.fromtimestamp(end_ts,   tz=_utc) if end_ts   else None

                log = PveVmTaskLog.objects.create(
                    upid=upid,
                    vmid=vmid,
                    vm_name=vm_name,
                    cluster_name=self.cluster_name,
                    node=node_name,
                    task_type=task_type,
                    operator=operator,
                    start_time=start_dt,
                    end_time=end_dt,
                    status=status,
                    notified_telegram=False,
                )
                new_upids.add(upid)
                new_count += 1

                # Discord 通知（僅近期且已完成的操作）
                should_notify = (
                    task_type in NOTIFY_TYPES
                    and status == "OK"
                    and start_ts and start_ts >= notify_cutoff
                )
                if should_notify:
                    label = TASK_LABELS.get(task_type, task_type)
                    msg = (
                        f"{label}\n\n"
                        f"🖥️ VM: <b>{vm_name}</b> (VMID: {vmid})\n"
                        f"👤 操作者: <code>{operator}</code>\n"
                        f"📌 節點: <code>{node_name}</code>\n"
                        f"🔀 叢集: {self.cluster_name}\n"
                        f"📅 時間: {timezone.localtime(start_dt).strftime('%Y-%m-%d %H:%M:%S')}"
                    )
                    self.send_notification(msg)
                    log.notified_telegram = True
                    log.save(update_fields=["notified_telegram"])

        if new_count > 0:
            print(f"  📋 新增 {new_count} 筆 VM 操作記錄")

    def detect_config_drift(self, vm_id: int, vm_name: str, vm_config: Dict[str, Any],
                            current_tags: List[str], network_interfaces: List[Dict] = None,
                            current_node: str = None, last_config=None) -> List[Dict]:
        if not self.enhanced_mode or not self.state_db:
            return []
        drifts = []
        if last_config is None:
            last_config = self.state_db.get_last_vm_config(vm_id, self.cluster_name)
        if not last_config:
            return drifts
        current_memory = int(vm_config.get('memory', 0))
        current_vcpus = int(vm_config.get('vcpus',
                           int(vm_config.get('cores', 1)) * int(vm_config.get('sockets', 1))))
        old_memory = last_config.get('memory', 0)
        old_vcpus = last_config.get('vcpus', 0)
        if current_memory != old_memory:
            drifts.append({'field': 'memory', 'old': old_memory, 'new': current_memory, 'unit': 'MB'})
        if current_vcpus != old_vcpus:
            drifts.append({'field': 'vcpus', 'old': old_vcpus, 'new': current_vcpus, 'unit': 'core'})

        # VM 更名偵測
        old_name = last_config.get('vm_name')
        if old_name and old_name != vm_name:
            print(f"✏️  VM 更名偵測: {old_name} → {vm_name} (ID: {vm_id})")
            self.stats['config_drifts_detected'] += 1
            operator = self._lookup_operator(vm_id, current_node)
            rename_msg = (
                f"✏️ <b>VM 更名偵測</b>\n\n"
                f"🖥️ 原名稱: <b>{old_name}</b> → <b>{vm_name}</b>\n"
                f"🔢 ID: {vm_id}\n"
                f"{self._operator_line(operator)}"
                f"🔀 叢集: {self.cluster_name}\n"
                f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}"
            )
            self.send_notification(rename_msg)
            self._write_drift_event(vm_name, vm_id, 'vm_renamed', 'name', old_name, vm_name, notified=True)

        # VM 遷移偵測（節點變更）
        old_node = last_config.get('node')
        if old_node and current_node and old_node != current_node:
            print(f"🚚 VM {vm_name} 遷移偵測: {old_node} → {current_node}")
            self.stats['config_drifts_detected'] += 1
            operator = self._lookup_operator(vm_id, current_node, task_types={"qmmigrate"})
            migration_msg = (
                f"🚚 <b>VM 遷移偵測</b>\n\n"
                f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vm_id})\n"
                f"{self._operator_line(operator)}"
                f"🔀 叢集: {self.cluster_name}\n"
                f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                f"📤 來源節點: <code>{old_node}</code>\n"
                f"📥 目標節點: <code>{current_node}</code>"
            )
            self.send_notification(migration_msg)
            self._write_drift_event(vm_name, vm_id, 'migration', 'node', old_node, current_node, notified=True)

        # 磁碟配置變更偵測
        current_disks = self._parse_disk_summary(vm_config)
        old_disks = last_config.get('disk_summary') or {}
        if old_disks:  # 只在有先前記錄時比對
            added_disks = {k: v for k, v in current_disks.items() if k not in old_disks}
            removed_disks = {k: v for k, v in old_disks.items() if k not in current_disks}
            resized_disks = {
                k: (old_disks[k], current_disks[k])
                for k in current_disks
                if k in old_disks and old_disks[k] != current_disks[k]
            }
            if added_disks or removed_disks or resized_disks:
                self.stats['config_drifts_detected'] += 1
                detail = ""
                for k, v in added_disks.items():
                    detail += f"➕ 新增磁碟: <code>{k}</code> ({v})\n"
                for k, v in removed_disks.items():
                    detail += f"➖ 移除磁碟: <code>{k}</code> (原 {v})\n"
                for k, (old_v, new_v) in resized_disks.items():
                    detail += f"🔄 磁碟調整: <code>{k}</code>  {old_v} → {new_v}\n"
                print(f"💾 VM {vm_name} 磁碟配置變更")
                operator = self._lookup_operator(vm_id, current_node)
                disk_msg = (
                    f"💾 <b>VM 磁碟配置變更</b>\n\n"
                    f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vm_id})\n"
                    f"{self._operator_line(operator)}"
                    f"🔀 叢集: {self.cluster_name}\n"
                    f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                    f"{detail}"
                )
                self.send_notification(disk_msg)
                for k, v in added_disks.items():
                    self._write_drift_event(vm_name, vm_id, 'disk_change', k, '', v, notified=True)
                for k, v in removed_disks.items():
                    self._write_drift_event(vm_name, vm_id, 'disk_change', k, v, '', notified=True)
                for k, (old_v, new_v) in resized_disks.items():
                    self._write_drift_event(vm_name, vm_id, 'disk_change', k, old_v, new_v, notified=True)

        # VM 描述變更偵測
        current_desc = self._norm_desc(vm_config.get('description'))[:500].strip()
        old_desc = self._norm_desc(last_config.get('description'))[:500].strip()
        if old_desc and old_desc != current_desc:
            self.stats['config_drifts_detected'] += 1
            print(f"📝 VM {vm_name} 描述變更")
            desc_preview = current_desc[:100] + ('…' if len(current_desc) > 100 else '')
            operator = self._lookup_operator(vm_id, current_node)
            desc_msg = (
                f"📝 <b>VM 描述變更</b>\n\n"
                f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vm_id})\n"
                f"{self._operator_line(operator)}"
                f"🔀 叢集: {self.cluster_name}\n"
                f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                f"📄 新描述: <code>{desc_preview}</code>"
            )
            self.send_notification(desc_msg)
            self._write_drift_event(vm_name, vm_id, 'description_change', 'description',
                                    old_desc[:200], current_desc[:200], notified=True)

        if drifts:
            self.stats['config_drifts_detected'] += len(drifts)
            print(f"🔄 VM {vm_name} 硬體配置漂移: {len(drifts)} 處變更")
            detail_lines = ""
            for drift in drifts:
                detail_lines += f"• {drift['field']}: {drift['old']} → {drift['new']} {drift.get('unit', '')}\n"
            operator = self._lookup_operator(vm_id, current_node)
            hw_msg = (
                f"🔄 <b>VM 硬體配置變更</b>\n\n"
                f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vm_id})\n"
                f"{self._operator_line(operator)}"
                f"🔀 叢集: {self.cluster_name}\n"
                f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                f"{detail_lines}\n請確認是否為預期變更。"
            )
            self.send_notification(hw_msg)
            for drift in drifts:
                self._write_drift_event(
                    vm_name, vm_id, 'hardware', drift['field'],
                    f"{drift['old']} {drift.get('unit', '')}".strip(),
                    f"{drift['new']} {drift.get('unit', '')}".strip(),
                    notified=True,
                )
        return drifts

    def should_sync_vm(self, vm_id: int, vm_config: Dict[str, Any], tags: List[str],
                       network_interfaces: List[Dict] = None, last_config=None,
                       pool: Optional[str] = None) -> bool:
        if not self.sync_config.get('incremental', True):
            return True
        if self.sync_config.get('force_full_sync', False):
            return True
        current_hash = compute_config_hash(vm_config, tags, network_interfaces, pool=pool)
        if not self.state_db:
            return True
        if last_config is None:
            last_config = self.state_db.get_last_vm_config(vm_id, self.cluster_name)
        if not last_config:
            return True
        if current_hash != last_config.get('config_hash'):
            return True
        return False

    def detect_tag_changes(self, vm_id: int, vm_name: str, current_tags: List[str],
                           node_name: str = None, last_config=None) -> List[Dict]:
        if not self.enhanced_mode or not self.state_db:
            return []
        if last_config is None:
            last_config = self.state_db.get_last_vm_config(vm_id, self.cluster_name)
        if not last_config:
            return []
        old_tags = set(last_config.get('tags', []))
        new_tags = set(current_tags)
        added = new_tags - old_tags
        removed = old_tags - new_tags
        changes = []
        for tag in added:
            changes.append({'type': 'added', 'tag': tag})
            self.stats['tag_changes'] += 1
            print(f"🏷️  VM {vm_name} 新增標籤: {tag}")
        for tag in removed:
            changes.append({'type': 'removed', 'tag': tag})
            self.stats['tag_changes'] += 1
            print(f"🏷️  VM {vm_name} 移除標籤: {tag}")
        if changes:
            added_list = [c['tag'] for c in changes if c['type'] == 'added']
            removed_list = [c['tag'] for c in changes if c['type'] == 'removed']
            detail = ""
            if added_list:
                detail += f"➕ 新增標籤: <code>{', '.join(added_list)}</code>\n"
            if removed_list:
                detail += f"➖ 移除標籤: <code>{', '.join(removed_list)}</code>\n"
            operator = self._lookup_operator(vm_id, node_name)
            tag_msg = (
                f"🏷️ <b>VM 標籤變更</b>\n\n"
                f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vm_id})\n"
                f"{self._operator_line(operator)}"
                f"🔀 叢集: {self.cluster_name}\n"
                f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                f"{detail}\n請確認是否為預期變更。"
            )
            notified = self.send_notification(tag_msg)
            for c in changes:
                if c['type'] == 'added':
                    self._write_drift_event(vm_name, vm_id, 'tag_change', 'tags', '', c['tag'], notified=notified)
                else:
                    self._write_drift_event(vm_name, vm_id, 'tag_change', 'tags', c['tag'], '', notified=notified)
        return changes

    def detect_ip_change(self, vm_id: int, vm_name: str, current_ip: str, node_name: str = None):
        """Compare current primary IP to state_db snapshot; notify and record if changed."""
        if not self.enhanced_mode or not self.state_db:
            return
        last_config = self.state_db.get_last_vm_config(vm_id, self.cluster_name)
        if not last_config:
            return
        old_ip = last_config.get('primary_ip') or ''
        if not old_ip or old_ip == current_ip:
            return
        print(f"🌐 VM {vm_name} IP 變更: {old_ip} → {current_ip}")
        self.stats['config_drifts_detected'] += 1
        operator = self._lookup_operator(vm_id, node_name)
        ip_msg = (
            f"🌐 <b>VM IP 位址變更</b>\n\n"
            f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vm_id})\n"
            f"{self._operator_line(operator)}"
            f"🔀 叢集: {self.cluster_name}\n"
            f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"🔄 舊 IP: <code>{old_ip}</code>\n"
            f"🔄 新 IP: <code>{current_ip}</code>\n\n"
            f"請確認是否為預期變更。"
        )
        self.send_notification(ip_msg)
        self._write_drift_event(vm_name, vm_id, 'ip_change', 'primary_ip', old_ip, current_ip, notified=True)

    def check_agent_ip_missing(self, vm_id: str, vm_name: str, vm_type: str, is_template: bool,
                               vm_status: str, qemu_agent_enabled: bool, ip_str: str):
        """VM 已在執行中，卻完全取不到 IP —— 多半是 QEMU Guest Agent 未啟用/未安裝。

        每次同步皆檢查（非一次性事件），只要問題未解決就會持續提醒。
        """
        if vm_type != 'qemu' or is_template or vm_status != 'running' or ip_str:
            return
        print(f"🌐 VM {vm_name} 運行中但無法取得 IP")
        self.stats['no_ip_alerts'] = self.stats.get('no_ip_alerts', 0) + 1
        if qemu_agent_enabled:
            detail = (
                "⚠️ QEMU Guest Agent 已在設定中啟用，但仍無法取得 IP，"
                "請確認 VM 內部的 qemu-guest-agent 服務是否已安裝並執行中。"
            )
        else:
            detail = (
                "⚠️ 此 VM 尚未啟用 QEMU Guest Agent（Options → QEMU Guest Agent），"
                "請啟用後於 VM 內安裝對應套件（qemu-guest-agent）。"
            )
        msg = (
            f"🌐 <b>VM 運行中但無法取得 IP</b>\n\n"
            f"🖥️ 名稱: <b>{vm_name}</b> (ID: {vm_id})\n"
            f"🔀 叢集: {self.cluster_name}\n"
            f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"{detail}"
        )
        self.send_notification(msg)
        self._write_drift_event(vm_name, int(vm_id), 'agent_ip_missing', 'primary_ip', '', '', notified=True)

    def check_provisioning_plan(self, vm_id: str, vm_name: str, vm_type: str,
                                qemu_agent_enabled: bool, ip_str: str):
        """驗證此 VM 是否符合「VM 佈建」規劃頁上尚在「規劃中」的記錄。

        檢查項目：VM 已建立（能跑到這裡就代表已建立）、QEMU Guest Agent 是否
        配置好、IP 是否能取得、IP 是否與規劃的 Management/Internet IP 一致。
        全部通過才自動將規劃記錄標記為「完成」；未通過則維持「規劃中」並
        每次同步持續提醒，直到問題解決或使用者手動調整規劃記錄為止。
        僅在 NetBox（Django）環境下執行，standalone 執行時靜默跳過。
        """
        try:
            from pve_sync_plugin.models import VmProvisioningLog
        except Exception:
            return
        try:
            vmid_int = int(vm_id)
        except (TypeError, ValueError):
            return
        try:
            log = VmProvisioningLog.objects.filter(
                status='planning', vmid=vmid_int, cluster_name=self.cluster_name
            ).first()
        except Exception as e:
            print(f"  ⚠ 無法查詢佈建規劃記錄: {e}")
            return
        if not log:
            return

        problems = []
        if vm_type == 'qemu' and not qemu_agent_enabled:
            problems.append('QEMU Guest Agent 尚未啟用')
        if not ip_str:
            problems.append('尚未取得 IP')
        else:
            # 兩邊都可能帶 CIDR 前綴（NetBox 的 IPAddress.address 如
            # 172.17.201.7/24，規劃記錄的 IP 位址預設 /16），且前綴不必然
            # 相同，只比對主機位址本身，避免因前綴不同而誤判不符。
            ip_only = ip_str.split('/')[0]
            planned_ips = {ip.strip().split('/')[0] for ip in (log.management_ip, log.internet_ip) if ip and ip.strip()}
            if planned_ips and ip_only not in planned_ips:
                problems.append(f"IP 與規劃不符（規劃: {', '.join(sorted(planned_ips))}，實際: {ip_only}）")

        if not problems:
            log.status = 'completed'
            log.save(update_fields=['status'])
            print(f"✅ VM {vm_name} 已符合佈建規劃，規劃記錄 #{log.pk} 自動標記為完成")
            msg = (
                f"✅ <b>VM 佈建規劃驗證通過</b>\n\n"
                f"🖥️ 名稱: <b>{vm_name}</b> (VMID: {vm_id})\n"
                f"🔀 叢集: {self.cluster_name}\n"
                f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                f"🌐 IP: <code>{ip_str}</code>\n"
                f"📋 規劃記錄 #{log.pk} 已自動標記為「完成」"
            )
            self.send_notification(msg)
            self._write_drift_event(vm_name, vmid_int, 'provisioning_completed', 'status',
                                    'planning', 'completed', notified=True)
        else:
            print(f"⚠️ VM {vm_name} 尚未符合佈建規劃: {'; '.join(problems)}")
            msg = (
                f"⚠️ <b>VM 佈建規劃驗證未通過</b>\n\n"
                f"🖥️ 名稱: <b>{vm_name}</b> (VMID: {vm_id})\n"
                f"🔀 叢集: {self.cluster_name}\n"
                f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                + "\n".join(f"❌ {p}" for p in problems) +
                f"\n\n📋 規劃記錄 #{log.pk}（狀態維持「規劃中」）"
            )
            self.send_notification(msg)

    # ---------- 虛擬機處理主邏輯 ----------
    def process_virtual_machine(self, vm_data: Dict, device, cluster: Dict, force: bool = False) -> bool:
        vm_id = str(vm_data['vmid'])
        original_vm_name = vm_data['name']
        vm_type = vm_data.get('type', 'qemu')
        node_name = vm_data['node']
        vm_name = self.get_unique_vm_name(original_vm_name, vm_id, cluster['id'])
        print(f"處理虛擬機: {original_vm_name} (ID: {vm_id}, 類型: {vm_type.upper()}) -> {vm_name}")
        try:
            if 'config' in vm_data:
                vm_config = vm_data['config']
            else:
                if vm_type == 'qemu':
                    vm_config = self.pve_api.nodes(node_name).qemu(vm_data['vmid']).config.get()
                else:
                    vm_config = self.pve_api.nodes(node_name).lxc(vm_data['vmid']).config.get()
        except Exception as e:
            error_msg = str(e)
            print(f"  獲取 VM 配置失敗: {error_msg}")
            self.log_vm_sync_error(original_vm_name, int(vm_id), f"無法取得 PVE 配置: {error_msg}")
            return False
        is_template = vm_data.get('is_template', False) or vm_config.get('template', 0) == 1
        boot_choice = 'on' if vm_config.get('onboot', 0) == 1 else 'off'
        tag_ids = []
        tag_names = []
        if 'tags' in vm_config and vm_config['tags']:
            tag_list = vm_config['tags'].split(';')
            for tag_name in tag_list:
                tag_name = tag_name.strip()
                if tag_name:
                    tag_names.append(tag_name)
                    if tag_name in self.nb_cache['tags']:
                        tag_ids.append(self.nb_cache['tags'][tag_name].id)
                    else:
                        try:
                            slug = tag_name.lower().replace(' ', '-').replace('/', '-')
                            tag = self.nb_api.extras.tags.create(
                                name=tag_name, slug=slug[:50], description=f"Proxmox tag: {tag_name}"
                            )
                            self.nb_cache['tags'][tag_name] = tag
                            tag_ids.append(tag.id)
                        except Exception as e:
                            print(f"  建立標籤失敗 {tag_name}: {e}")
        # Read last_config once; share with detect_new_vm / detect_tag_changes /
        # detect_config_drift / should_sync_vm to avoid repeated SQLite round-trips.
        last_config = (
            self.state_db.get_last_vm_config(int(vm_id), self.cluster_name)
            if (self.enhanced_mode and self.state_db) else None
        )
        if self.enhanced_mode:
            self.detect_new_vm(int(vm_id), original_vm_name, node_name, last_config=last_config)
        if self.enhanced_mode and tag_names:
            self.detect_tag_changes(int(vm_id), original_vm_name, tag_names, node_name=node_name, last_config=last_config)
        vm_status = vm_data.get('status', '')
        if tag_names and vm_status in ('running', 'stopped'):
            first_tag = tag_names[0].lower()
            node_name = vm_data.get('node', 'unknown')
            if first_tag == '0n' and vm_status == 'stopped':
                operator = self._lookup_operator(int(vm_id), node_name, task_types={"qmstop", "qmshutdown"})
                message = f"""
⚠️ <b>虛擬機意外關機</b>

🖥️ 名稱: <b>{original_vm_name}</b> (ID: {vm_id})
{self._operator_line(operator)}📌 節點: {node_name}
🏷️ 期望狀態: <code>ON</code>
🔴 目前狀態: <b>stopped</b>

❌ 虛擬機應處於開機狀態，請立即檢查。
"""
                self.stats['power_off_alerts'] += 1
                self.send_notification(message)
            elif first_tag == '0ff' and vm_status == 'running':
                operator = self._lookup_operator(int(vm_id), node_name, task_types={"qmstart", "qmreboot"})
                message = f"""
⚠️ <b>虛擬機意外開機</b>

🖥️ 名稱: <b>{original_vm_name}</b> (ID: {vm_id})
{self._operator_line(operator)}📌 節點: {node_name}
🏷️ 期望狀態: <code>OFF</code>
🟢 目前狀態: <b>running</b>

⚠️ 虛擬機應處於關機狀態，請確認開機原因。
"""
                self.stats['power_on_alerts'] += 1
                self.send_notification(message)

        # 節點放置檢查：VM 描述 (Notes) 內若標記 "node: <預期節點>" 或
        # "預設放在<預期節點>"，而目前實際所在節點與其不符，則提醒
        # （每次同步皆檢查，非一次性事件）。
        expected_node = self._parse_expected_node(vm_config.get('description', ''))
        if expected_node and expected_node.lower() != node_name.lower():
            print(f"📍 VM {original_vm_name} 節點不符期望: 目前={node_name}, 期望={expected_node}")
            self.stats['node_mismatch_alerts'] += 1
            operator = self._lookup_operator(int(vm_id), node_name, task_types={"qmmigrate"})
            node_mismatch_msg = (
                f"📍 <b>VM 節點與 Notes 標記不符</b>\n\n"
                f"🖥️ 名稱: <b>{original_vm_name}</b> (ID: {vm_id})\n"
                f"{self._operator_line(operator)}"
                f"🔀 叢集: {self.cluster_name}\n"
                f"📅 時間: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                f"📌 目前節點: <code>{node_name}</code>\n"
                f"📋 Notes 標記節點: <code>{expected_node}</code>\n\n"
                f"⚠️ 請確認此 VM 是否應遷回指定節點。"
            )
            self.send_notification(node_mismatch_msg)
            self._write_drift_event(original_vm_name, int(vm_id), 'node_mismatch', 'node',
                                    node_name, expected_node, notified=True)

        role_id = None
        vm_pool = self.get_vm_pool(vm_data['vmid'], vm_type)
        if vm_pool:
            role_id = self.get_or_create_vm_role(vm_pool)
            print(f"  使用 PVE Pool 作為角色: {vm_pool}")
        else:
            role_id = self.get_or_create_vm_role('Virtual Machine' if vm_type == 'qemu' else 'Container')
        agent_interfaces = {}
        mac_to_interface = {}
        if vm_type == 'qemu' and not is_template and vm_data.get('status') == 'running':
            agent_interfaces, mac_to_interface = self.get_vm_agent_network_info(node_name, vm_data['vmid'], vm_type)
        platform_id = None
        ostype = vm_config.get('ostype')
        if ostype:
            platform_key = ostype.lower()
            if platform_key in self.nb_cache['platforms']:
                platform_id = self.nb_cache['platforms'][platform_key].id
            else:
                try:
                    platform = self.nb_api.dcim.platforms.create(
                        name=ostype, slug=ostype.lower().replace(' ', '-').replace('/', '-')[:50],
                        description=f"Proxmox OS Type: {ostype}"
                    )
                    self.nb_cache['platforms'][platform_key] = platform
                    platform_id = platform.id
                except Exception as e:
                    print(f"  建立平台失敗 {ostype}: {e}")
        if 'vcpus' in vm_config:
            vcpus = int(vm_config['vcpus'])
        else:
            cores = int(vm_config.get('cores', 1))
            sockets = int(vm_config.get('sockets', 1))
            vcpus = cores * sockets
        if is_template:
            status = 'staged'
        elif vm_data.get('status') == 'running':
            status = 'active'
        else:
            status = 'offline'
        qemu_agent_enabled = False
        if vm_type == 'qemu' and 'agent' in vm_config:
            qemu_agent_enabled = self.check_qemu_agent(vm_config)
        network_interfaces = []
        for key, value in vm_config.items():
            if key.startswith('net'):
                net_cfg = self.parse_network_config(value)
                network_interfaces.append({
                    'name': key,
                    'mac_address': net_cfg.get('virtio') or net_cfg.get('e1000') or net_cfg.get('vmxnet3') or net_cfg.get('rtl8139') or '',
                    'bridge': net_cfg.get('bridge', ''),
                    'gateway': ''
                })
        if self.enhanced_mode:
            self.detect_config_drift(int(vm_id), original_vm_name, vm_config, tag_names,
                                     network_interfaces, current_node=node_name, last_config=last_config)
            cached_vm = self.nb_cache['virtual_machines_by_serial'].get(f"{vm_id}::{cluster['id']}")
            # 注意：這裡故意不會因為 cached_vm.name != vm_name 就強制 force=True。
            # vm_name 是 get_unique_vm_name() 依「目前」cache 狀態算出的同名消歧結果，
            # 若兩個 PVE 叢集誤同步到同一個 NetBox 叢集（vmid 相同但其實是不同 VM），
            # 強制改名反而會撞上對方當下佔用的名稱，產生 "name must be unique per
            # cluster" 400 錯誤且每次同步都重複發生。這種跨叢集衝突該在叢集設定層
            # 解決（PveClusterConfigForm 已禁止兩個 PVE 叢集共用同一個 NetBox 叢集），
            # 而不是在這裡硬改名字。
            if not force and not self.should_sync_vm(int(vm_id), vm_config, tag_names, network_interfaces,
                                                     last_config=last_config, pool=vm_pool):
                if cached_vm is None:
                    # VM 在 NetBox 中不存在（例如隨節點被連帶刪除），
                    # 但 state_db 仍有舊 hash 導致增量跳過。強制往下完整同步。
                    print(f"  ⚠️  VM {original_vm_name} 不在 NetBox 中，忽略增量記錄強制建立")
                else:
                    # VM 存在；確保 device 關聯、cluster 關聯、電源狀態都是最新的
                    current_device_id = getattr(getattr(cached_vm, 'device', None), 'id', None)
                    current_cluster_id = getattr(getattr(cached_vm, 'cluster', None), 'id', None)
                    current_status = getattr(getattr(cached_vm, 'status', None), 'value', None) \
                                     or str(getattr(cached_vm, 'status', ''))
                    fix = {}
                    if current_device_id != device.id:
                        fix['device'] = device.id
                    if current_cluster_id != cluster['id']:
                        fix['cluster'] = cluster['id']
                    if current_status != status:
                        fix['status'] = status
                    if fix:
                        try:
                            cached_vm.update(fix)
                            if 'cluster' in fix:
                                print(f"  ✓ VM {original_vm_name} 叢集關聯已修正: → {cluster['name']}")
                            if 'device' in fix:
                                print(f"  ✓ VM {original_vm_name} 設備關聯已修正: → {device.name}")
                            if 'status' in fix:
                                print(f"  ✓ VM {original_vm_name} 電源狀態更新: {current_status} → {status}")
                        except Exception as e:
                            print(f"  ✗ 更新 VM {original_vm_name} 關聯失敗: {e}")
                    # VM 名稱不在 config hash 內，PVE 上只改名時 hash 不變、會走到這個跳過分支，
                    # 所以名稱要在這裡另外比對。vm_name 已由 get_unique_vm_name() 處理同叢集撞名。
                    # 與上面的 fix 分開更新：改名失敗（例如撞名 400）不影響 device/cluster/status 修正。
                    if cached_vm.name != vm_name:
                        old_name = cached_vm.name
                        try:
                            cached_vm.update({'name': vm_name})
                            by_name = self.nb_cache['virtual_machines_by_name']
                            old_key = f"{old_name.lower()}::{cluster['id']}"
                            if by_name.get(old_key) is cached_vm:
                                del by_name[old_key]
                            by_name[f"{vm_name.lower()}::{cluster['id']}"] = cached_vm
                            print(f"  ✓ VM 名稱更新: {old_name} → {vm_name}")
                        except Exception as e:
                            print(f"  ✗ 更新 VM 名稱失敗 {old_name} → {vm_name}: {e}")
                    # MAC/IP 衝突檢查不受增量同步影響：即使 PVE 配置沒變，仍要每次
                    # 重新檢查介面的 MAC/IP 位址，衝突就再次通知，而不是只在第一次配置
                    # 變更時才發現。process_vm_interfaces 本身是冪等的（已存在的 MAC/IP
                    # 不會重複建立），所以在跳過分支呼叫它不會產生多餘的 NetBox 寫入。
                    _, skip_primary_ip, _ = self.process_vm_interfaces(
                        cached_vm, vm_config, agent_interfaces, mac_to_interface, device,
                        vm_status=vm_status
                    )
                    if skip_primary_ip:
                        try:
                            current_primary_ip4_id = getattr(getattr(cached_vm, 'primary_ip4', None), 'id', None)
                            if current_primary_ip4_id != skip_primary_ip.id:
                                cached_vm.primary_ip4 = skip_primary_ip.id
                                cached_vm.save()
                        except Exception as e:
                            print(f"  設定 VM 主 IP 失敗: {e}")
                    print(f"  ℹ️  VM {original_vm_name} 無配置變更，跳過同步")
                    cur_ip = getattr(skip_primary_ip, 'address', None) \
                        or getattr(getattr(cached_vm, 'primary_ip4', None), 'address', None) or ''
                    self.check_agent_ip_missing(vm_id, original_vm_name, vm_type, is_template,
                                                vm_status, qemu_agent_enabled, cur_ip)
                    self.check_provisioning_plan(vm_id, original_vm_name, vm_type, qemu_agent_enabled, cur_ip)
                    # IP 常在設定沒變時改變（DHCP / guest agent），會走到這個跳過分支；
                    # 不在這裡偵測的話，下面的 snapshot 會直接覆蓋舊 IP，變更通知就永遠不會發。
                    if self.enhanced_mode and cur_ip:
                        self.detect_ip_change(int(vm_id), original_vm_name, cur_ip, node_name=node_name)
                    if self.state_db:
                        try:
                            config_hash = compute_config_hash(vm_config, tag_names, network_interfaces, pool=vm_pool)
                            memory = int(vm_config.get('memory', 0))
                            vcpus_save = int(vm_config.get('vcpus', vcpus))
                            self.state_db.save_vm_config_snapshot(
                                vm_id=int(vm_id), cluster_name=self.cluster_name, config_hash=config_hash,
                                memory=memory, vcpus=vcpus_save, tags=tag_names,
                                node=node_name, primary_ip=cur_ip, vm_name=original_vm_name,
                                description=self._norm_desc(vm_config.get('description'))[:500].strip(),
                                disk_summary=json.dumps(self._parse_disk_summary(vm_config)),
                            )
                        except Exception as _snap_err:
                            print(f"  ⚠ 跳過快照更新失敗: {_snap_err}")
                    return True
                # cached_vm is None → 繼續往下完整建立此 VM
        custom_fields = {}
        if self.custom_fields_created:
            # 清理衝突的 vm_id
            conflicting_vms = []
            for nb_vm in self.nb_cache['virtual_machines'].values():
                # 不同叢集本來就可能使用相同 VMID，只有本叢集內的才算衝突。
                if getattr(getattr(nb_vm, 'cluster', None), 'id', None) != cluster['id']:
                    continue
                if hasattr(nb_vm, 'custom_fields') and nb_vm.custom_fields:
                    existing_vm_id = nb_vm.custom_fields.get('vm_id')
                    if existing_vm_id == vm_data['vmid']:
                        is_same_vm = False
                        if nb_vm.serial and str(nb_vm.serial) == vm_id:
                            is_same_vm = True
                        elif nb_vm.name == vm_name or nb_vm.name == original_vm_name:
                            is_same_vm = True
                        if not is_same_vm:
                            conflicting_vms.append(nb_vm)
            if conflicting_vms:
                print(f"  警告: 發現 {len(conflicting_vms)} 個其他虛擬機使用了相同的 vm_id ({vm_id}):")
                for conflict_vm in conflicting_vms:
                    print(f"    - {conflict_vm.name} (ID: {conflict_vm.id})")
                for conflict_vm in conflicting_vms:
                    try:
                        current_custom_fields = conflict_vm.custom_fields.copy() if conflict_vm.custom_fields else {}
                        if 'vm_id' in current_custom_fields:
                            del current_custom_fields['vm_id']
                            conflict_vm.custom_fields = current_custom_fields
                            conflict_vm.save()
                            print(f"    已從虛擬機 {conflict_vm.name} 中清除 vm_id")
                    except Exception as e:
                        print(f"    清除虛擬機 {conflict_vm.name} 的 vm_id 失敗: {e}")
            custom_fields = {
                'vm_id': vm_data['vmid'],
                'qemu_agent': qemu_agent_enabled,
                'ha': False,
                'replicated': False,
                'machine_type': vm_config.get('machine', '')
            }
        try:
            existing_vm = None
            serial_key = f"{vm_id}::{cluster['id']}"
            if serial_key in self.nb_cache['virtual_machines_by_serial']:
                existing_vm = self.nb_cache['virtual_machines_by_serial'][serial_key]
            if existing_vm is None:
                key = f"{vm_name.lower()}::{cluster['id']}"
                if key in self.nb_cache['virtual_machines_by_name']:
                    existing_vm = self.nb_cache['virtual_machines_by_name'][key]
            if existing_vm:
                print(f"  更新現有虛擬機: {existing_vm.name}")
                update_data = {
                    'name': vm_name, 'cluster': cluster['id'], 'device': device.id, 'role': role_id,
                    'vcpus': vcpus, 'memory': int(vm_config.get('memory', 0)), 'status': status,
                    'description': self._norm_desc(vm_config.get('description'))[:200], 'platform': platform_id,
                    'start_on_boot': boot_choice
                }
                if tag_ids:
                    update_data['tags'] = tag_ids
                if custom_fields:
                    update_data['custom_fields'] = custom_fields
                old_name = existing_vm.name  # update() 會改掉 existing_vm.name，先記下舊名
                existing_vm.update(update_data)
                vm_obj = existing_vm
                if old_name != vm_name:
                    print(f"  ✓ VM 名稱更新: {old_name} → {vm_name}")
                    old_key = f"{old_name.lower()}::{cluster['id']}"
                    if old_key in self.nb_cache['virtual_machines_by_name']:
                        del self.nb_cache['virtual_machines_by_name'][old_key]
                    new_key = f"{vm_name.lower()}::{cluster['id']}"
                    self.nb_cache['virtual_machines_by_name'][new_key] = existing_vm
            else:
                vm_data_dict = {
                    'serial': vm_id, 'name': vm_name, 'cluster': cluster['id'], 'device': device.id,
                    'role': role_id, 'vcpus': vcpus, 'memory': int(vm_config.get('memory', 0)),
                    'status': status, 'description': self._norm_desc(vm_config.get('description'))[:200],
                    'platform': platform_id, 'start_on_boot': boot_choice
                }
                if tag_ids:
                    vm_data_dict['tags'] = tag_ids
                if custom_fields:
                    vm_data_dict['custom_fields'] = custom_fields
                vm_obj = self.nb_api.virtualization.virtual_machines.create(**vm_data_dict)
                self.nb_cache['virtual_machines'][vm_obj.id] = vm_obj
                self.nb_cache['virtual_machines_by_serial'][f"{vm_id}::{cluster['id']}"] = vm_obj
                key = f"{vm_name.lower()}::{cluster['id']}"
                self.nb_cache['virtual_machines_by_name'][key] = vm_obj
                print(f"  建立虛擬機: {vm_name}")
            # 處理介面（傳入device）
            interface_count, primary_ip, interfaces_data = self.process_vm_interfaces(
                vm_obj, vm_config, agent_interfaces, mac_to_interface, device,
                vm_status=vm_status
            )
            disk_count, disk_size = self.process_vm_disks(vm_obj, vm_config)
            primary_ip_str = ''
            if primary_ip:
                try:
                    vm_obj.primary_ip4 = primary_ip.id
                    vm_obj.save()
                    primary_ip_str = getattr(primary_ip, 'address', '') or ''
                except Exception as e:
                    print(f"  設定 VM 主 IP 失敗: {e}")
            if self.enhanced_mode and primary_ip_str:
                self.detect_ip_change(int(vm_id), original_vm_name, primary_ip_str, node_name=node_name)
            self.check_agent_ip_missing(vm_id, original_vm_name, vm_type, is_template,
                                        vm_status, qemu_agent_enabled, primary_ip_str)
            self.check_provisioning_plan(vm_id, original_vm_name, vm_type, qemu_agent_enabled, primary_ip_str)
            print(f"  標籤: {len(tag_ids)}個, 介面: {interface_count}個, 磁碟: {disk_count}個, 大小: {disk_size}MB")
            if self.enhanced_mode and self.state_db:
                config_hash = compute_config_hash(vm_config, tag_names, network_interfaces, pool=vm_pool)
                memory = int(vm_config.get('memory', 0))
                vcpus_save = int(vm_config.get('vcpus', vcpus))
                self.state_db.save_vm_config_snapshot(
                    vm_id=int(vm_id), cluster_name=self.cluster_name, config_hash=config_hash,
                    memory=memory, vcpus=vcpus_save, tags=tag_names,
                    node=node_name, primary_ip=primary_ip_str, vm_name=original_vm_name,
                    description=self._norm_desc(vm_config.get('description'))[:500].strip(),
                    disk_summary=json.dumps(self._parse_disk_summary(vm_config)),
                )
            return True
        except Exception as e:
            error_msg = str(e)
            print(f"  處理虛擬機失敗: {error_msg}")
            self.log_vm_sync_error(original_vm_name, int(vm_id), error_msg)
            # 即使 NetBox 同步失敗，仍需更新 snapshot 的非 hash 欄位（vm_name, node,
            # disk_summary, description, tags, memory, vcpus），並保留舊 config_hash，
            # 使下一輪不重複發送漂移通知，同時 should_sync_vm() 仍會返回 True 繼續重試。
            if self.enhanced_mode and self.state_db:
                try:
                    _lc = self.state_db.get_last_vm_config(int(vm_id), self.cluster_name)
                    if _lc:
                        _ip = locals().get('primary_ip_str') or _lc.get('primary_ip') or ''
                        self.state_db.save_vm_config_snapshot(
                            vm_id=int(vm_id),
                            cluster_name=self.cluster_name,
                            config_hash=_lc.get('config_hash'),
                            memory=int(vm_config.get('memory', 0)),
                            vcpus=int(vm_config.get('vcpus', vcpus)),
                            tags=tag_names,
                            node=node_name,
                            primary_ip=_ip,
                            vm_name=original_vm_name,
                            description=self._norm_desc(vm_config.get('description'))[:500].strip(),
                            disk_summary=json.dumps(self._parse_disk_summary(vm_config)),
                        )
                except Exception:
                    pass
            return False

    # ---------- 批量同步VM ----------
    def sync_pve_virtual_machines(self, devices: Dict[str, Any], cluster: Dict) -> Tuple[bool, int, int]:
        print("\n開始同步虛擬機...")
        success_count = 0
        total_count = 0
        # 載入先前已知 vmid，用於偵測新增/刪除
        if self.enhanced_mode and self.state_db:
            self._known_vmids = self.state_db.get_known_vmids(self.cluster_name)
        seen_vmids: set = set()
        for node_name, vms in self.pve_cache['vms_by_node'].items():
            print(f"\n處理節點 {node_name} 的虛擬機:")
            print(f"  發現 {len(vms)} 個虛擬機")
            device = devices.get(node_name.lower())
            if not device:
                print(f"  ✗ 找不到對應的設備: {node_name}")
                continue
            node_is_new = node_name.lower() in self._newly_created_nodes
            if node_is_new:
                print(f"  ℹ️  節點 {node_name} 為新建，強制全量同步所有 VM")
            for vm in vms:
                total_count += 1
                vm['node'] = node_name
                seen_vmids.add(int(vm['vmid']))
                if self.process_virtual_machine(vm, device, cluster, force=node_is_new):
                    success_count += 1
        # 偵測並清理本次同步消失的 VM（已從 PVE 刪除）
        self.detect_deleted_vms(seen_vmids, cluster_id=cluster['id'])
        print(f"\n虛擬機同步完成: {success_count}/{total_count} 個虛擬機")
        return success_count > 0, success_count, total_count

    # ---------- 主同步 ----------
    def sync(self):
        print("開始優化的 PVE 到 NetBox 同步")
        print("=" * 50)
        if self.enhanced_mode and self.state_db:
            self.sync_log_id = self.state_db.start_sync_log(self.cluster_name)
        # Load notify_on_sync from PveClusterConfig (DB setting takes precedence over default True)
        self.notify_on_sync = True
        try:
            from pve_sync_plugin.models import PveClusterConfig
            cfg = PveClusterConfig.objects.filter(name=self.cluster_name).first()
            if cfg is not None:
                self.notify_on_sync = cfg.notify_on_sync
        except Exception:
            pass
        # Reset per-sync notification counters
        self._notify_sent = 0
        self._notify_suppressed = 0
        sync_mode = "增量" if self.sync_config.get('incremental', True) else "全量"
        start_message = f"""
🔄 <b>PVE-NetBox 同步開始</b>

📅 時間: {time.strftime("%Y-%m-%d %H:%M:%S")}
🚀 集群: {self.cluster_name}
⏳ 模式: {sync_mode}
"""
        self.send_notification(start_message)
        start_time = time.time()
        self.connect_pve()
        if not self.connect_netbox():
            return
        self.load_all_netbox_objects()
        if not self.check_required_custom_fields():
            print("\n同步中止。")
            return
        self.load_pve_data()
        self.show_summary()
        nodes_success, devices, cluster = self.sync_pve_nodes_to_netbox()
        if nodes_success and devices and cluster:
            print("\n" + "=" * 50)
            print("✓ 節點同步成功")
            vms_success, success_count, total_count = self.sync_pve_virtual_machines(devices, cluster)
            print("\n同步 VM 操作記錄...")
            try:
                self.sync_vm_tasks(cluster['id'])
            finally:
                self._send_deleted_vm_notices()
            self._apply_log_retention()
            elapsed = time.time() - start_time
            self.stats['elapsed_time'] = elapsed
            self.stats['total_vms'] = total_count
            self.stats['success_vms'] = success_count
            if self.enhanced_mode and self.state_db and hasattr(self, 'sync_log_id'):
                status = 'success' if vms_success else 'partial'
                self.state_db.update_sync_log(self.sync_log_id, success_count, total_count, status)
            self.send_enhanced_summary()
            if vms_success:
                print("✓ 虛擬機同步成功")
            else:
                print("⚠ 虛擬機同步部分失敗")
        else:
            elapsed = time.time() - start_time
            print(f"\n同步失敗，總耗時: {elapsed:.2f} 秒")
            print("✗ 節點同步失敗")
            failure_message = f"""
❌ <b>PVE-NetBox 同步失敗</b>

📅 時間: {time.strftime("%Y-%m-%d %H:%M:%S")}
⏱️ 耗時: {elapsed:.2f} 秒
❌ 原因: 節點同步失敗
"""
            self.send_notification(failure_message)

    def show_summary(self):
        print("\n" + "="*50)
        print("同步摘要")
        print("="*50)
        print(f"PVE 節點: {len(self.pve_cache['nodes'])} 個")
        print(f"PVE Pools: {len(self.pve_cache['pools'])} 個")
        total_vms = sum(len(vms) for vms in self.pve_cache['vms_by_node'].values())
        qemu_count = 0
        lxc_count = 0
        for node_name, vms in self.pve_cache['vms_by_node'].items():
            for vm in vms:
                if vm.get('type') == 'qemu':
                    qemu_count += 1
                elif vm.get('type') == 'lxc':
                    lxc_count += 1
        print(f"PVE 虛擬機: {total_vms} 個 (QEMU: {qemu_count}, LXC: {lxc_count})")
        print(f"\nNetBox 快取統計:")
        print(f"  設備: {len(self.nb_cache['devices'])} 個")
        print(f"  虛擬機: {len(self.nb_cache['virtual_machines'])} 個")
        print(f"  標籤: {len(self.nb_cache['tags'])} 個")
        print(f"  角色: {len(self.nb_cache['roles'])} 個")
        print(f"  IP位址: {len(self.nb_cache['ip_addresses'])} 個")
        print("="*50)


def main():
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    required_env_vars = [
        'PVE_API_HOST', 'PVE_API_USER', 'PVE_API_TOKEN', 'PVE_API_SECRET',
        'NB_API_URL', 'NB_API_TOKEN',
    ]  # Discord / Telegram 通知設定皆為選填
    missing_vars = [var for var in required_env_vars if var not in os.environ]
    if missing_vars:
        print(f"✗ 缺少必要環境變數: {', '.join(missing_vars)}")
        print("請設定以下環境變數:")
        for var in required_env_vars:
            print(f"  export {var}=value")
        sys.exit(1)
    sync = OptimizedPVEToNetBoxSync()
    sync.sync()


if __name__ == '__main__':
    main()
