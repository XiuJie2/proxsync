"""Every field the sync writes to NetBox must be part of the config hash.

When the hash is unchanged, process_virtual_machine() skips the VM (incremental
sync), so a field missing from the hash is never synced if it is the only change.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from state_db import compute_config_hash  # noqa: E402

from tests.test_vm_rename import CLUSTER, DEVICE, FakeVM, make_sync  # noqa: E402

BASE = {
    'name': 'web01', 'memory': 2048, 'cores': 2, 'sockets': 1, 'ostype': 'l26',
    'onboot': 1, 'agent': '1', 'machine': 'q35',
    'scsi0': 'local-lvm:vm-101-disk-0,size=32G',
    'net0': 'virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0',
}
NICS = [{'name': 'net0', 'mac_address': 'AA:BB:CC:DD:EE:FF', 'bridge': 'vmbr0', 'gateway': ''}]


def h(config=None, tags=('prod',), pool='web'):
    return compute_config_hash(config if config is not None else BASE, list(tags), NICS, pool=pool)


def test_same_input_same_hash_and_tag_order_ignored():
    assert h() == h()
    assert h(tags=('a', 'b')) == h(tags=('b', 'a'))


@pytest.mark.parametrize('change', [
    {'name': 'web01-renamed'},                                 # NetBox name
    {'onboot': 0},                                             # start_on_boot
    {'agent': '0'},                                            # custom field qemu_agent
    {'machine': 'pc-i440fx-8.1'},                              # custom field machine_type
    {'scsi0': 'local-lvm:vm-101-disk-0,size=64G'},             # disk resized
    {'scsi1': 'local-lvm:vm-101-disk-1,size=10G'},             # disk added
    {'efidisk0': 'local-lvm:vm-101-disk-2,size=4M'},           # efidisk added
])
def test_synced_fields_change_hash(change):
    assert h({**BASE, **change}) != h()


def test_disk_removed_changes_hash():
    config = dict(BASE)
    del config['scsi0']
    assert h(config) != h()


def test_lxc_hostname_rename_changes_hash():
    lxc = {'hostname': 'ct01', 'memory': 512, 'rootfs': 'local-lvm:vm-200-disk-0,size=8G'}
    assert h(lxc) != h({**lxc, 'hostname': 'ct01-renamed'})


def test_rootfs_resize_changes_hash():
    lxc = {'hostname': 'ct01', 'memory': 512, 'rootfs': 'local-lvm:vm-200-disk-0,size=8G'}
    assert h(lxc) != h({**lxc, 'rootfs': 'local-lvm:vm-200-disk-0,size=16G'})


def test_pool_change_changes_hash():
    assert h(pool='web') != h(pool='db')
    assert h(pool=None) == h(pool='')


def test_skip_branch_detects_ip_change():
    vm = FakeVM(1, 'web01', '101')
    sync = make_sync(vm)
    sync.process_vm_interfaces.return_value = (1, SimpleNamespace(id=9, address='10.0.0.5/24'), None)
    sync.detect_ip_change = mock.Mock()

    vm_data = {'vmid': 101, 'name': 'web01', 'type': 'lxc', 'node': 'pve1',
               'status': 'running', 'config': {'memory': 1024}}
    assert sync.process_virtual_machine(vm_data, DEVICE, CLUSTER) is True

    sync.detect_ip_change.assert_called_once_with(101, 'web01', '10.0.0.5/24', node_name='pve1')
