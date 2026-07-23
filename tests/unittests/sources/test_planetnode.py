# This file is part of cloud-init. See LICENSE file for license information.

import json
from unittest import mock

import pytest
import responses

from cloudinit import settings
from cloudinit.sources import DataSourcePlanetNode as ds_mod

INSTANCE_UUID = "11111111-2222-3333-4444-555555555555"
IMDS_BASE = "http://169.254.169.254"
TOKEN = "test-token"

SEED_NETWORK_V1 = {
    "version": 1,
    "config": [
        {
            "type": "physical",
            "name": "eth0",
            "mac_address": "aa:bb:cc:dd:ee:ff",
            "subnets": [
                {
                    "type": "static",
                    "address": "203.0.113.10/32",
                    "gateway": "203.0.113.1",
                }
            ],
        }
    ],
}

SEED_META = {
    "instance-id": "seed-iid",
    "local-hostname": "seed-host",
}


def _imds_get_url(path):
    return IMDS_BASE + path


class TestHelpers:
    def test_prefix_from_subnet_cidr(self):
        assert ds_mod._prefix_from_subnet({"address": "203.0.113.10/32"}) == (
            "203.0.113.10",
            32,
        )

    def test_prefix_from_subnet_netmask(self):
        assert ds_mod._prefix_from_subnet(
            {
                "address": "192.0.2.10",
                "netmask": "255.255.255.0",
            }
        ) == ("192.0.2.10", 24)

    def test_broadcast_for_slash32(self):
        assert ds_mod._broadcast_for("203.0.113.10", 32) == "203.0.113.10"


class TestDataSourcePlanetNode:
    @pytest.fixture
    def ds(self, paths, tmp_path):
        distro = mock.MagicMock()
        distro.get_tmp_exec_path = str(tmp_path)
        return ds_mod.DataSourcePlanetNode(settings.CFG_BUILTIN, distro, paths)

    @pytest.fixture
    def seed_dir(self, tmp_path):
        seed = tmp_path / "seed"
        seed.mkdir()
        (seed / "meta-data").write_text(
            "instance-id: seed-iid\nlocal-hostname: seed-host\n",
            encoding="utf-8",
        )
        (seed / "user-data").write_text(
            "#cloud-config\npackages: [htop]\n", encoding="utf-8"
        )
        (seed / "network-config").write_text(
            """version: 1
config:
- type: physical
  name: eth0
  mac_address: aa:bb:cc:dd:ee:ff
  subnets:
  - type: static
    address: 203.0.113.10/32
    gateway: 203.0.113.1
""",
            encoding="utf-8",
        )
        return seed

    def test_ds_detect_true(self):
        with mock.patch(
            "cloudinit.sources.DataSourcePlanetNode.dmi.read_dmi_data",
            return_value="PlanetNode",
        ):
            assert ds_mod.DataSourcePlanetNode.ds_detect() is True

    def test_ds_detect_false(self):
        with mock.patch(
            "cloudinit.sources.DataSourcePlanetNode.dmi.read_dmi_data",
            return_value="QEMU",
        ):
            assert ds_mod.DataSourcePlanetNode.ds_detect() is False

    def test_not_on_planetnode_returns_false(self, ds):
        with mock.patch.object(ds, "ds_detect", return_value=False):
            assert ds.get_data() is False

    def test_parse_seed_dir(self, seed_dir):
        seed = ds_mod.DataSourcePlanetNode._parse_seed_dir(str(seed_dir))
        assert seed["meta-data"]["instance-id"] == "seed-iid"
        assert "packages" in seed["user-data"]
        assert seed["network-config"]["version"] == 1

    def test_ephemeral_params_slash32(self, ds, seed_dir):
        ds._network_config = SEED_NETWORK_V1
        with mock.patch(
            "cloudinit.sources.DataSourcePlanetNode.cloudinit_net"
            ".get_interfaces_by_mac",
            return_value={"aa:bb:cc:dd:ee:ff": "eth0"},
        ), mock.patch(
            "cloudinit.sources.DataSourcePlanetNode.netinfo.netdev_info",
            return_value={},
        ):
            params = ds._ephemeral_params(4)

        assert params["interface"] == "eth0"
        assert params["ip"] == "203.0.113.10"
        assert params["prefix_or_mask"] == 32
        assert params["broadcast"] == "203.0.113.10"
        assert params["router"] == "203.0.113.1"

    @responses.activate
    def test_imds_precedence_over_seed(self, ds, seed_dir):
        responses.add(
            responses.PUT,
            _imds_get_url("/latest/api/token"),
            body=json.dumps({"token": TOKEN}),
            status=200,
        )
        responses.add(
            responses.GET,
            _imds_get_url("/latest/meta-data/instance-id"),
            body="i-planetnode-1",
            status=200,
        )
        responses.add(
            responses.GET,
            _imds_get_url("/latest/meta-data/hostname"),
            body="guest.example",
            status=200,
        )
        responses.add(
            responses.GET,
            _imds_get_url("/latest/meta-data/local-ipv4"),
            body="203.0.113.10",
            status=200,
        )
        responses.add(
            responses.GET,
            _imds_get_url("/latest/meta-data/local-ipv6"),
            body="",
            status=404,
        )
        responses.add(
            responses.GET,
            _imds_get_url("/latest/meta-data/public-keys/"),
            body="0=key\n",
            status=200,
        )
        responses.add(
            responses.GET,
            _imds_get_url("/latest/meta-data/public-keys/0/openssh-key"),
            body="ssh-ed25519 AAAA test@host",
            status=200,
        )
        responses.add(
            responses.GET,
            _imds_get_url("/latest/user-data"),
            body="#cloud-config\nruncmd: [true]\n",
            status=200,
        )
        responses.add(
            responses.GET,
            _imds_get_url("/latest/vendor-data"),
            body="#cloud-config\npackages: [curl]\n",
            status=200,
        )

        def dmi_side_effect(key):
            return {
                "system-manufacturer": "PlanetNode",
                "system-uuid": INSTANCE_UUID,
            }.get(key)

        with mock.patch(
            "cloudinit.sources.DataSourcePlanetNode.dmi.read_dmi_data",
            side_effect=dmi_side_effect,
        ), mock.patch.object(
            ds,
            "_read_seed",
            return_value={
                "meta-data": SEED_META,
                "user-data": "#cloud-config\npackages: [htop]\n",
                "network-config": SEED_NETWORK_V1,
            },
        ), mock.patch.object(
            ds, "_ephemeral_params", return_value=None
        ):
            assert ds.get_data() is True

        assert ds.metadata["instance-id"] == "i-planetnode-1"
        assert ds.metadata["local-hostname"] == "guest.example"
        assert ds.metadata["platform"] == "planetnode"
        assert ds.network_config == SEED_NETWORK_V1
        assert "runcmd" in ds.get_userdata_raw()
        assert "curl" in ds.get_vendordata_raw()

    def test_seed_fallback_when_imds_unavailable(self, ds):
        def dmi_side_effect(key):
            return {
                "system-manufacturer": "PlanetNode",
                "system-uuid": INSTANCE_UUID,
            }.get(key)

        with mock.patch(
            "cloudinit.sources.DataSourcePlanetNode.dmi.read_dmi_data",
            side_effect=dmi_side_effect,
        ), mock.patch.object(
            ds,
            "_read_seed",
            return_value={
                "meta-data": SEED_META,
                "user-data": "#cloud-config\npackages: [htop]\n",
                "network-config": SEED_NETWORK_V1,
            },
        ), mock.patch.object(
            ds, "_fetch_from_imds", return_value=(None, None, None)
        ):
            assert ds.get_data() is True

        assert ds.metadata["instance-id"] == "seed-iid"
        assert ds.metadata["platform"] == "planetnode"
        assert "htop" in ds.get_userdata_raw()
        assert ds.network_config == SEED_NETWORK_V1

    def test_no_imds_no_seed_returns_false(self, ds):
        def dmi_side_effect(key):
            return {
                "system-manufacturer": "PlanetNode",
                "system-uuid": INSTANCE_UUID,
            }.get(key)

        with mock.patch(
            "cloudinit.sources.DataSourcePlanetNode.dmi.read_dmi_data",
            side_effect=dmi_side_effect,
        ), mock.patch.object(
            ds, "_read_seed", return_value={}
        ), mock.patch.object(
            ds, "_fetch_from_imds", return_value=(None, None, None)
        ):
            assert ds.get_data() is False
