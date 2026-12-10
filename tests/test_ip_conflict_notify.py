"""IP-conflict alerts name the other holder of the IP, and notifications fan out
to Discord and Telegram (no PVE, NetBox or network needed)."""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import pve_sync  # noqa: E402


def make_sync(ip_records=()):
    sync = pve_sync.OptimizedPVEToNetBoxSync.__new__(pve_sync.OptimizedPVEToNetBoxSync)
    sync.cluster_name = 'center'
    sync.stats = defaultdict(int)
    sync.error_log = []
    sync.notify_on_sync = True
    sync.discord_bot_token = sync.discord_channel_id = None
    sync.telegram_bot_token = sync.telegram_chat_id = None
    other_vm = SimpleNamespace(id=42, serial='120', cluster=SimpleNamespace(name='406'),
                               status=SimpleNamespace(value='active'))
    sync.nb_cache = {'virtual_machines': {42: other_vm}}
    sync.nb_api = mock.Mock()
    sync.nb_api.ipam.ip_addresses.filter.return_value = list(ip_records)
    sync.sent = []
    sync.send_notification = lambda msg, force=False: sync.sent.append(msg) or True
    sync._record_ip_conflict = mock.Mock()
    return sync


def vm_ip(pk, iface_id, vm_id=42, vm_name='Docker-Jie', iface='net0'):
    iface_obj = SimpleNamespace(name=iface, virtual_machine=SimpleNamespace(id=vm_id, name=vm_name))
    return SimpleNamespace(id=pk, address='10.0.0.5/24', vrf=None,
                           assigned_object_type='virtualization.vminterface',
                           assigned_object_id=iface_id, assigned_object=iface_obj)


def test_holders_name_the_other_vm_and_skip_our_own_interface():
    sync = make_sync([vm_ip(7, iface_id=900), vm_ip(8, iface_id=1, vm_name='self')])
    holders = sync._describe_ip_holders('10.0.0.5/24', 'virtualization.vminterface', 1)
    sync.nb_api.ipam.ip_addresses.filter.assert_called_with(address='10.0.0.5')
    assert [h['name'] for h in holders] == ['Docker-Jie']
    text = holders[0]['text']
    assert 'VMID 120' in text and '406' in text and 'net0' in text
    assert holders[0]['url'].endswith('/ipam/ip-addresses/7/')


def test_device_holder():
    dev_ip = SimpleNamespace(id=9, address='10.0.0.5/24', vrf=None,
                             assigned_object_type='dcim.interface', assigned_object_id=3,
                             assigned_object=SimpleNamespace(name='vmbr0', device=SimpleNamespace(name='pve195')))
    holders = make_sync([dev_ip])._describe_ip_holders('10.0.0.5')
    assert holders[0]['name'] == 'pve195' and 'vmbr0' in holders[0]['text']


def test_conflict_alert_lists_both_sides():
    sync = make_sync()
    holders = [{'name': 'Docker-Jie', 'text': '<b>Docker-Jie</b>（406，VMID 120）', 'url': 'https://nb/ipam/ip-addresses/7/'}]
    sync.log_ip_conflict_error(
        'web01', '10.0.0.5/24',
        "The request failed with code 400 Bad Request: {'assigned_object': ['Cannot reassign IP address while "
        "it is designated as the primary IP for the parent object']}",
        vm_id='130', iface_name='net1', holders=holders)
    msg = sync.sent[0]
    assert 'IP 衝突：10.0.0.5' in msg
    assert 'web01' in msg and 'VMID 130' in msg and 'net1' in msg
    assert 'Docker-Jie' in msg and '主要 IP' in msg and 'https://nb/ipam/ip-addresses/7/' in msg
    assert 'Bad Request' not in msg and len(msg.strip().splitlines()) <= 8
    assert sync.error_log[0]['ip_address'] == '10.0.0.5/24 ↔ Docker-Jie'
    sync._record_ip_conflict.assert_called_once_with('web01', '130', '10.0.0.5/24', 'Docker-Jie')


def test_holder_lookup_failure_still_alerts():
    sync = make_sync()
    sync.nb_api.ipam.ip_addresses.filter.side_effect = RuntimeError('boom')
    assert sync._describe_ip_holders('10.0.0.5') == []
    sync.log_ip_conflict_error('web01', '10.0.0.5/24', 'err', holders=[])
    assert '找不到其他使用此 IP 的對象' in sync.sent[0]


def fanout_sync(discord=True, telegram=True):
    sync = pve_sync.OptimizedPVEToNetBoxSync.__new__(pve_sync.OptimizedPVEToNetBoxSync)
    sync.notify_on_sync = True
    sync.discord_bot_token, sync.discord_channel_id = ('d-token', '123') if discord else (None, None)
    sync.telegram_bot_token, sync.telegram_chat_id = ('t-token', '-100') if telegram else (None, None)
    return sync


def response(code, text=''):
    return SimpleNamespace(status_code=code, text=text)


def test_notification_goes_to_both_channels():
    sync = fanout_sync()
    with mock.patch.object(pve_sync.requests, 'post', return_value=response(200)) as post:
        assert sync.send_notification('🚨 <b>T</b>\n\nbody') is True
    urls = [c.args[0] for c in post.call_args_list]
    assert any('discord.com' in u for u in urls) and any('api.telegram.org' in u for u in urls)


def test_telegram_only_and_none_configured():
    with mock.patch.object(pve_sync.requests, 'post', return_value=response(200)) as post:
        assert fanout_sync(discord=False).send_notification('x') is True
        assert post.call_count == 1 and 'telegram' in post.call_args.args[0]
    with mock.patch.object(pve_sync.requests, 'post') as post:
        assert fanout_sync(discord=False, telegram=False).send_notification('x') is False
        post.assert_not_called()


def test_telegram_falls_back_to_plain_text_on_bad_markup():
    replies = [response(400, "can't parse entities"), response(200)]
    with mock.patch.object(pve_sync.requests, 'post', side_effect=replies) as post:
        assert pve_sync._send_telegram('t', '1', '🚨 <b>VM a<b</b>') is True
    first, second = (c.kwargs['data'] for c in post.call_args_list)
    assert first['parse_mode'] == 'HTML' and 'parse_mode' not in second
    assert '<b>' not in second['text']


def test_throttle_counts_messages_not_channels():
    sync = fanout_sync()
    sync._notify_sent = sync._MAX_NOTIFY_PER_SYNC
    with mock.patch.object(pve_sync.requests, 'post', return_value=response(200)) as post:
        assert sync.send_notification('x') is False
        post.assert_not_called()
        assert sync.send_notification('summary', force=True) is True


def test_unknown_error_keeps_raw_detail():
    sync = make_sync()
    sync.log_ip_conflict_error('web01', '10.0.0.5/24', "400: {'vrf': ['Prefix not found']}", holders=[])
    assert '🔍 Prefix not found' in sync.sent[0]


def two_vm_sync(old_status='active'):
    sync = make_sync()
    sync.nb_cache['virtual_machines'][42].status = SimpleNamespace(value=old_status)
    sync._pve_cluster_label = lambda name: name
    sync.nb_api.virtualization.interfaces.get.return_value = SimpleNamespace(
        name='net1', enabled=True, virtual_machine=SimpleNamespace(id=42, name='Docker-Jie'))
    return sync


def test_both_vms_active_compact_alert_and_keeps_owner():
    sync = two_vm_sync()
    keep = sync._should_keep_existing_ip_owner(
        SimpleNamespace(id=7, assigned_object_id=900), '10.0.0.5/24', 'web01', True, True,
        new_owner_id='130', new_iface_name='net0')
    assert keep is True
    msg = sync.sent[0]
    assert 'IP 衝突：10.0.0.5（兩台都在使用）' in msg
    assert '<b>Docker-Jie</b>（406，VMID 120，net1）🟢 開機・網卡啟用 ← NetBox 目前記錄' in msg
    assert '<b>web01</b>（center，VMID 130，net0）' in msg
    assert '到 PVE 改掉其中一台的 IP' in msg and '/ipam/ip-addresses/7/' in msg
    assert len(msg.strip().splitlines()) == 7


def test_unknown_state_says_so():
    sync = two_vm_sync()
    sync._should_keep_existing_ip_owner(
        SimpleNamespace(id=7, assigned_object_id=900), '10.0.0.5/24', 'web01', None, True)
    assert '狀態無法確認' in sync.sent[0] and '❔ 狀態未知' in sync.sent[0]


def test_old_owner_off_moves_ip_silently():
    sync = two_vm_sync(old_status='offline')
    sync._clear_stale_primary_ip = mock.Mock()
    keep = sync._should_keep_existing_ip_owner(
        SimpleNamespace(id=7, assigned_object_id=900), '10.0.0.5/24', 'web01', True, True)
    assert keep is False and sync.sent == []
