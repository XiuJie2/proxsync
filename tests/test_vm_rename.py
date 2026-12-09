"""VM renamed in PVE must be renamed in NetBox, even when the config hash is unchanged.

The config hash does not include the VM name, so a rename-only change takes the
incremental "skip" branch of process_virtual_machine(). These tests drive that
branch with fake NetBox records (no PVE or NetBox needed).
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import pve_sync  # noqa: E402

CLUSTER = {'id': 7, 'name': 'Proxmox Cluster'}
DEVICE = SimpleNamespace(id=5, name='pve1')


class FakeVM:
    """Minimal stand-in for a pynetbox VirtualMachine record."""

    def __init__(self, pk, name, serial, status='active', fail_rename=False):
        self.id = pk
        self.name = name
        self.serial = serial
        self.cluster = SimpleNamespace(id=CLUSTER['id'])
        self.device = SimpleNamespace(id=DEVICE.id)
        self.status = SimpleNamespace(value=status)
        self.primary_ip4 = None
        self.fail_rename = fail_rename
        self.updates = []

    def update(self, data):
        if self.fail_rename and 'name' in data:
            raise RuntimeError('400 name must be unique per cluster')
        self.updates.append(dict(data))
        if 'name' in data:
            self.name = data['name']
        if 'status' in data:
            self.status = SimpleNamespace(value=data['status'])


def make_sync(*vms):
    sync = pve_sync.OptimizedPVEToNetBoxSync.__new__(pve_sync.OptimizedPVEToNetBoxSync)
    sync.enhanced_mode = True
    sync.cluster_name = 'center'
    sync.sync_config = {'incremental': True}
    sync.stats = defaultdict(int)
    sync.state_db = mock.Mock()
    sync.state_db.get_last_vm_config.return_value = {'config_hash': 'same'}
    sync.nb_cache = defaultdict(dict)
    for vm in vms:
        sync.nb_cache['virtual_machines'][vm.id] = vm
        sync.nb_cache['virtual_machines_by_serial'][f"{vm.serial}::{CLUSTER['id']}"] = vm
        sync.nb_cache['virtual_machines_by_name'][f"{vm.name.lower()}::{CLUSTER['id']}"] = vm
    # Everything around the skip branch is stubbed out; should_sync_vm=False forces the skip.
    for name, value in {
        'should_sync_vm': False,
        'get_vm_pool': None,
        'get_or_create_vm_role': 1,
        'process_vm_interfaces': (None, None, None),
    }.items():
        setattr(sync, name, mock.Mock(return_value=value))
    for name in ('detect_new_vm', 'detect_tag_changes', 'detect_config_drift',
                 'check_agent_ip_missing', 'check_provisioning_plan', 'send_discord_notification'):
        setattr(sync, name, mock.Mock())
    return sync


def run(sync, vmid, pve_name, status='running'):
    vm_data = {'vmid': vmid, 'name': pve_name, 'type': 'lxc', 'node': 'pve1',
               'status': status, 'config': {'memory': 1024, 'cores': 1}}
    return sync.process_virtual_machine(vm_data, DEVICE, CLUSTER)


def by_name(sync):
    return sync.nb_cache['virtual_machines_by_name']


def test_rename_only_updates_netbox_name():
    vm = FakeVM(1, 'old-name', '101')
    sync = make_sync(vm)

    assert run(sync, 101, 'new-name') is True

    assert vm.name == 'new-name'
    assert {'name': 'new-name'} in vm.updates
    assert by_name(sync)[f"new-name::{CLUSTER['id']}"] is vm
    assert f"old-name::{CLUSTER['id']}" not in by_name(sync)


def test_unchanged_name_makes_no_rename_call():
    vm = FakeVM(1, 'same-name', '101')
    sync = make_sync(vm)

    run(sync, 101, 'same-name')

    assert all('name' not in u for u in vm.updates)


def test_rename_to_taken_name_uses_vmid_suffix():
    vm = FakeVM(1, 'old-name', '101')
    other = FakeVM(2, 'new-name', '202')
    sync = make_sync(vm, other)

    run(sync, 101, 'new-name')

    assert vm.name == 'new-name-101'
    assert other.name == 'new-name'


def test_rename_failure_does_not_block_status_fix():
    vm = FakeVM(1, 'old-name', '101', status='offline', fail_rename=True)
    sync = make_sync(vm)

    assert run(sync, 101, 'new-name', status='running') is True

    assert vm.status.value == 'active'          # status fix still applied
    assert vm.name == 'old-name'                # rename failed, no exception raised
    assert by_name(sync)[f"old-name::{CLUSTER['id']}"] is vm


@pytest.mark.parametrize('pve_name', ['new-name', 'NEW-NAME'])
def test_rename_is_case_sensitive(pve_name):
    vm = FakeVM(1, 'new-name', '101')
    sync = make_sync(vm)

    run(sync, 101, pve_name)

    assert vm.name == pve_name
