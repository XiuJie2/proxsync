"""Each PBS server only checks VMs in the clusters it backs up (PbsServerConfig.backup_clusters)."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# pve_sync_plugin/__init__.py needs netbox.plugins; a stand-in is enough here.
if "netbox.plugins" not in sys.modules:
    _netbox = sys.modules.setdefault("netbox", types.ModuleType("netbox"))
    _plugins = types.ModuleType("netbox.plugins")
    _plugins.PluginConfig = type("PluginConfig", (), {})
    _plugins.get_plugin_config = lambda *args, **kwargs: None
    _netbox.plugins = _plugins
    sys.modules["netbox.plugins"] = _plugins

utils = pytest.importorskip("pve_sync_plugin.utils")

# The cadence helpers import PbsServerConfig to list the enabled servers.
ENABLED_SERVERS = []
_models = types.ModuleType("pve_sync_plugin.models")
_models.PbsServerConfig = SimpleNamespace(objects=SimpleNamespace(filter=lambda **kwargs: list(ENABLED_SERVERS)))
sys.modules["pve_sync_plugin.models"] = _models


class FakeTags:
    def __init__(self, tags):
        self.tags = tags  # [(pk, name)]

    def values_list(self, field, flat=False):
        return [pk if field == "pk" else name for pk, name in self.tags]


class FakeServer:
    """Has what the cadence helpers read from a PbsServerConfig."""

    def __init__(self, cluster_ids=(), daily=(), weekly=(), monthly=()):
        self.cluster_ids = set(cluster_ids)
        self.backup_tags_daily = FakeTags(list(daily))
        self.backup_tags_weekly = FakeTags(list(weekly))
        self.backup_tags_monthly = FakeTags(list(monthly))

    # Same rule as PbsServerConfig.covers_vm.
    def covers_vm(self, vm):
        return vm.cluster_id in self.cluster_ids


ON, ONLINE, BETA = (1, "0N"), (2, "Online"), (3, "Beta")


def make_vm(cluster_id, *tags):
    return SimpleNamespace(cluster_id=cluster_id, tags=FakeTags(list(tags)))


def test_server_without_clusters_checks_nothing():
    server = FakeServer(daily=[ON, ONLINE])
    assert utils.pbs_cadence_match(make_vm(10, ON, ONLINE), server) == (None, [])


def test_whole_tag_selection_is_required():
    server = FakeServer(cluster_ids={10}, daily=[ON, ONLINE])
    assert utils.pbs_cadence_match(make_vm(10, ON, ONLINE), server) == ("backup_tags_daily", ["0N", "Online"])
    assert utils.pbs_cadence_match(make_vm(10, ONLINE), server) == (None, [])


def test_vm_outside_server_clusters_is_not_checked():
    server = FakeServer(cluster_ids={10}, daily=[ON, ONLINE])
    assert utils.pbs_cadence_match(make_vm(10, ON, ONLINE), server)[0] == "backup_tags_daily"
    assert utils.pbs_cadence_match(make_vm(20, ON, ONLINE), server) == (None, [])


def test_all_servers_only_use_servers_covering_the_vm(monkeypatch):
    """Without a server, each enabled server's tags count only for VMs in its own clusters."""
    monkeypatch.setattr(sys.modules[__name__], "ENABLED_SERVERS", [])
    ENABLED_SERVERS.extend([
        FakeServer(cluster_ids={10}, daily=[ON, ONLINE]),
        FakeServer(cluster_ids={20}, weekly=[ON, BETA]),
    ])
    assert utils.pbs_cadence_match(make_vm(10, ON, ONLINE))[0] == "backup_tags_daily"
    assert utils.pbs_cadence_match(make_vm(20, ON, ONLINE)) == (None, [])
    assert utils.pbs_cadence_match(make_vm(20, ON, BETA))[0] == "backup_tags_weekly"
    assert utils.pbs_cadence_match(make_vm(10, ON, BETA)) == (None, [])

