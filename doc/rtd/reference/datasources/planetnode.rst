.. _datasource_planetnode:

PlanetNode
**********

The PlanetNode datasource configures guests on the PlanetNode platform. It
runs in the local stage so it can be selected before NoCloud on Proxmox
``cidata`` drives.

Platform detection uses the SMBIOS system manufacturer
(``/sys/class/dmi/id/sys_vendor``) value ``PlanetNode``.

Data sources
============

Network configuration
  Read from the Proxmox cloud-init seed (``cidata`` / ``CIDATA``, or
  ``/var/lib/cloud/seed/nocloud``). PlanetNode leaves IP, gateway and DNS to
  that seed.

Identity (hostname, SSH keys, user-data, vendor-data)
  Fetched from the PlanetNode instance metadata service (IMDS) at
  ``http://169.254.169.254`` (IPv4) or ``http://[fd00:ec2::254]`` (IPv6),
  authenticated with the SMBIOS system UUID.

If IMDS is unreachable, the datasource falls back to the seed's meta-data and
user-data (NoCloud-compatible behaviour).

Configuration
=============

In normal operation no extra configuration is required: ``ds-identify``
selects PlanetNode when the DMI manufacturer matches, and the builtin
``datasource_list`` places PlanetNode before NoCloud so the Proxmox seed does
not claim the boot first.

PlanetNode images may optionally short-circuit detection with: ::

  datasource_list: [ PlanetNode, None ]

That drop-in is not required when running a cloud-init build that includes
``dscheck_PlanetNode``.
