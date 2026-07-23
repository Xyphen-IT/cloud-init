# This file is part of cloud-init. See LICENSE file for license information.
"""
cloud-init DataSource for PlanetNode IMDS.

Runs in the local stage (DEP_FILESYSTEM) so that it is selected before
NoCloud can claim the boot on Proxmox cidata. It performs three jobs:

1. Reads the Proxmox cloud-init seed (the ``cidata`` drive) for
   network-config. Proxmox owns IP / gateway / DNS; that config is returned
   unchanged via ``network_config``.
2. Brings the seed's address up temporarily and fetches identity (hostname,
   SSH keys, user-data) from the PlanetNode IMDS at 169.254.169.254 /
   fd00:ec2::254, keyed on the SMBIOS UUID.
3. Falls back to the seed's own meta-data / user-data whenever IMDS is
   unreachable.
"""

import inspect
import ipaddress
import json
import logging
import os

from cloudinit import dmi
from cloudinit import net as cloudinit_net
from cloudinit import netinfo, sources, url_helper, util
from cloudinit.net.ephemeral import EphemeralIPv4Network, EphemeralIPv6Network

LOG = logging.getLogger(__name__)

# Guest-facing IMDS addresses, tried in this order. Dual-stack so an
# IPv6-only VPS still reaches IMDS.
IMDS_BASES = (
    ("http://169.254.169.254", 4),
    ("http://[fd00:ec2::254]", 6),
)
IMDS_TOKEN_PATH = "/latest/api/token"
IMDS_METADATA_BASE = "/latest/meta-data"
IMDS_USERDATA_PATH = "/latest/user-data"
IMDS_VENDORDATA_PATH = "/latest/vendor-data"
TOKEN_TTL = 21600
TIMEOUT = 5
RETRIES = 3

# SMBIOS type-1 manufacturer stamped on every PlanetNode VM.
PLANETNODE_MANUFACTURER = "PlanetNode"

SEED_LABELS = ("cidata", "CIDATA", "config-2", "CONFIG-2")
SEED_DIRS = (
    "/var/lib/cloud/seed/nocloud",
    "/var/lib/cloud/seed/nocloud-net",
)


def _prefix_from_subnet(subnet):
    """Return (address, prefix) from a cloud-init v1 subnet dict."""
    address = str(subnet.get("address") or "")
    if not address:
        return None, None

    if "/" in address:
        addr, prefix = address.split("/", 1)
        try:
            return addr, int(prefix)
        except ValueError:
            return addr, None

    netmask = subnet.get("netmask")
    if netmask:
        try:
            return address, sum(
                bin(int(o)).count("1") for o in str(netmask).split(".")
            )
        except ValueError:
            return address, None

    return address, None


def _broadcast_for(address, prefix):
    """Best-effort broadcast address for EphemeralIPv4Network."""
    try:
        iface = ipaddress.ip_interface("%s/%s" % (address, prefix))
        return str(iface.network.broadcast_address)
    except Exception:
        return None


class DataSourcePlanetNode(sources.DataSource):
    dsname = "PlanetNode"

    def __init__(self, sys_cfg, distro, paths):
        super().__init__(sys_cfg, distro, paths)
        self._instance_uuid = None
        self._token = None
        self._seed = {}
        self._network_config = None
        self._imds_base = IMDS_BASES[0][0]
        self._on_planetnode = False

    @staticmethod
    def ds_detect():
        """Return True when SMBIOS system-manufacturer is PlanetNode."""
        return (
            dmi.read_dmi_data("system-manufacturer") == PLANETNODE_MANUFACTURER
        )

    def _get_data(self):
        self._seed = self._read_seed()
        self._network_config = self._seed.get("network-config")

        seed_md = self._seed.get("meta-data") or {}
        seed_ud = self._seed.get("user-data")

        vendor = dmi.read_dmi_data("system-manufacturer")
        self._on_planetnode = vendor == PLANETNODE_MANUFACTURER
        if self._on_planetnode:
            LOG.info(
                "PlanetNode: platform confirmed via DMI (sys_vendor=%s)",
                vendor,
            )
        elif vendor:
            LOG.info("PlanetNode: DMI sys_vendor=%s is not PlanetNode", vendor)

        uuid = dmi.read_dmi_data("system-uuid")
        self._instance_uuid = uuid.strip().lower() if uuid else None

        imds_md, imds_ud, imds_vd = None, None, None
        if self._instance_uuid:
            imds_md, imds_ud, imds_vd = self._fetch_from_imds()
        else:
            LOG.info("PlanetNode: no SMBIOS UUID, skipping IMDS")

        if imds_md:
            # IMDS owns identity; seed metadata only fills gaps.
            merged = dict(seed_md)
            merged.update(imds_md)
            self.metadata = merged
            self._tag_platform()
            self.userdata_raw = imds_ud if imds_ud is not None else seed_ud
            self.vendordata_raw = imds_vd
            LOG.info(
                "PlanetNode: identity from IMDS (instance-id=%s)",
                self.metadata.get("instance-id"),
            )
            return True

        if seed_md or seed_ud is not None:
            LOG.warning(
                "PlanetNode: IMDS unavailable, falling back to seed (NoCloud)"
            )
            self.metadata = seed_md
            self._tag_platform()
            self.userdata_raw = seed_ud
            return True

        LOG.info("PlanetNode: no IMDS and no seed, not applicable")
        return False

    def _tag_platform(self):
        """Set metadata platform when DMI confirmed PlanetNode."""
        if self._on_planetnode:
            self.metadata.setdefault("platform", "planetnode")

    @property
    def network_config(self):
        """Network comes from the Proxmox seed only."""
        return self._network_config

    def check_instance_id(self, sys_cfg, **kwargs):
        return self.metadata.get("instance-id", "")

    @property
    def cloud_name(self):
        return "planetnode"

    @property
    def launch_index(self):
        return None

    def _read_seed(self):
        """Locate and parse the Proxmox cloud-init drive or seed directory."""
        for path in SEED_DIRS:
            if os.path.isdir(path):
                parsed = self._parse_seed_dir(path)
                if parsed:
                    LOG.debug("PlanetNode: seed read from %s", path)
                    return parsed

        devices = []
        for label in SEED_LABELS:
            try:
                devices.extend(util.find_devs_with("LABEL=%s" % label))
            except Exception:
                continue

        for device in devices:
            try:
                parsed = util.mount_cb(device, self._parse_seed_dir)
            except Exception as e:
                LOG.debug(
                    "PlanetNode: cannot read seed from %s: %s", device, e
                )
                continue
            if parsed:
                LOG.debug("PlanetNode: seed read from %s", device)
                return parsed

        LOG.debug("PlanetNode: no cloud-init seed found")
        return {}

    @staticmethod
    def _parse_seed_dir(path):
        seed = {}

        md_path = os.path.join(path, "meta-data")
        if os.path.exists(md_path):
            seed["meta-data"] = util.load_yaml(
                util.load_text_file(md_path), default={}
            )

        ud_path = os.path.join(path, "user-data")
        if os.path.exists(ud_path):
            seed["user-data"] = util.load_text_file(ud_path)

        nc_path = os.path.join(path, "network-config")
        if os.path.exists(nc_path):
            seed["network-config"] = util.load_yaml(
                util.load_text_file(nc_path), default=None
            )

        return seed

    def _fetch_from_imds(self):
        """Query IMDS over whichever family the seed actually carries."""
        families = self._seed_families()

        candidates = [
            (base, fam) for (base, fam) in IMDS_BASES if fam in families
        ]
        if not candidates:
            # No static config to key on — try each base in declared order.
            candidates = list(IMDS_BASES)

        for base, family in candidates:
            params = self._ephemeral_params(family)
            try:
                if params is None:
                    self._imds_base = base
                    result = self._imds_exchange()
                else:
                    with self._ephemeral_network(family, params):
                        self._imds_base = base
                        result = self._imds_exchange()
            except Exception as e:
                LOG.warning("PlanetNode: IMDS via %s failed: %s", base, e)
                continue

            if result[0] is not None:
                LOG.info("PlanetNode: identity fetched via %s", base)
                return result

        return None, None, None

    def _seed_families(self):
        """IP families with static addresses in seed v1 network-config."""
        families = set()
        for subnet, _entry in self._static_subnets():
            address = str(subnet.get("address") or "")
            if ":" in address:
                families.add(6)
            elif "." in address:
                families.add(4)
        return families

    def _static_subnets(self):
        """Yield (subnet, entry) for every static subnet in the v1 config."""
        config = self._network_config
        if not isinstance(config, dict):
            return

        entries = config.get("config")
        if not isinstance(entries, list):
            # v2 (netplan) style — applied later; no ephemeral bring-up.
            return

        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "physical":
                continue
            for subnet in entry.get("subnets") or []:
                if isinstance(subnet, dict) and subnet.get("type") == "static":
                    yield subnet, entry

    def _ephemeral_network(self, family, params):
        """Ephemeral bring-up; filter kwargs to the constructor signature."""
        cls = EphemeralIPv6Network if family == 6 else EphemeralIPv4Network

        try:
            accepted = set(inspect.signature(cls).parameters)
        except (TypeError, ValueError):  # pragma: no cover
            accepted = None

        args = []
        kwargs = params
        if accepted is not None:
            if "distro" in accepted:
                args.append(self.distro)
            kwargs = {k: v for k, v in params.items() if k in accepted}

        return cls(*args, **kwargs)

    def _ephemeral_params(self, family=4):
        """Derive interface/address/router for family from seed v1 config."""
        macs = {}
        try:
            macs = cloudinit_net.get_interfaces_by_mac()
        except Exception:
            pass

        for subnet, entry in self._static_subnets():
            address, prefix = _prefix_from_subnet(subnet)
            if not address or prefix is None:
                continue
            if (":" in address) != (family == 6):
                continue

            mac = str(entry.get("mac_address") or "").lower()
            interface = macs.get(mac) or entry.get("name")
            if not interface:
                continue

            if family == 6:
                # Current EphemeralIPv6Network only brings the link up.
                return {"interface": interface}

            return {
                "interface": interface,
                "ip": address,
                "prefix_or_mask": prefix,
                "broadcast": _broadcast_for(address, prefix),
                "router": subnet.get("gateway"),
                "interface_addrs_before_dhcp": netinfo.netdev_info(),
            }

        return None

    def _imds_exchange(self):
        self._token = self._obtain_token()
        if not self._token:
            LOG.warning("PlanetNode: failed to obtain IMDS token")
            return None, None, None

        md = self._fetch_metadata()
        if md is None:
            return None, None, None

        return md, self._fetch_userdata(), self._fetch_vendordata()

    def _obtain_token(self):
        """PUT /latest/api/token to get a session token."""
        url = self._imds_base + IMDS_TOKEN_PATH
        headers = {
            "X-PlanetNode-Instance-UUID": self._instance_uuid,
            "X-PlanetNode-Token-TTL": str(TOKEN_TTL),
        }

        for attempt in range(RETRIES):
            try:
                resp = url_helper.readurl(
                    url,
                    headers=headers,
                    request_method="PUT",
                    timeout=TIMEOUT,
                )
                if resp.ok():
                    data = json.loads(resp.contents)
                    return data.get("token")
            except url_helper.UrlError as e:
                LOG.debug(
                    "PlanetNode: token attempt %d failed: %s", attempt + 1, e
                )
            except Exception as e:
                LOG.debug(
                    "PlanetNode: token attempt %d error: %s", attempt + 1, e
                )

        return None

    def _imds_get(self, path):
        """Fetch a metadata path using the session token."""
        url = self._imds_base + path
        headers = {"X-PlanetNode-Token": self._token}

        try:
            resp = url_helper.readurl(url, headers=headers, timeout=TIMEOUT)
            if resp.ok():
                return resp.contents.decode("utf-8", errors="replace")
        except Exception as e:
            LOG.debug("PlanetNode: GET %s failed: %s", path, e)

        return None

    def _fetch_metadata(self):
        md = {}

        instance_id = self._imds_get(IMDS_METADATA_BASE + "/instance-id")
        if not instance_id:
            LOG.warning("PlanetNode: could not fetch instance-id")
            return None

        md["instance-id"] = instance_id.strip()
        md["local-hostname"] = (
            self._imds_get(IMDS_METADATA_BASE + "/hostname") or ""
        ).strip()

        local_ipv4 = self._imds_get(IMDS_METADATA_BASE + "/local-ipv4")
        if local_ipv4:
            md["local-ipv4"] = local_ipv4.strip()

        local_ipv6 = self._imds_get(IMDS_METADATA_BASE + "/local-ipv6")
        if local_ipv6:
            md["local-ipv6"] = local_ipv6.strip()

        key_list = self._imds_get(IMDS_METADATA_BASE + "/public-keys/")
        if key_list:
            md["public-keys"] = {}
            for line in key_list.strip().split("\n"):
                line = line.strip()
                if "=" in line:
                    idx = line.split("=")[0]
                    key_data = self._imds_get(
                        "%s/public-keys/%s/openssh-key"
                        % (IMDS_METADATA_BASE, idx)
                    )
                    if key_data:
                        md["public-keys"][idx] = key_data.strip()

        return md

    def _fetch_userdata(self):
        return self._imds_get(IMDS_USERDATA_PATH)

    def _fetch_vendordata(self):
        """Platform cloud-config; None means no vendor-data."""
        return self._imds_get(IMDS_VENDORDATA_PATH)


# Local stage only, so selection happens before NoCloud.
datasources = [
    (DataSourcePlanetNode, (sources.DEP_FILESYSTEM,)),
]


def get_datasource_list(depends):
    return sources.list_from_depends(depends, datasources)
