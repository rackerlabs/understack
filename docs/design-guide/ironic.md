# Ironic

See [Writing Ironic Drivers and Interfaces](../contributing/writing-ironic-drivers.md)
for how to add a new hardware type or interface. This page documents what
UnderStack ships today.

## Custom Hardware Types

UnderStack ships additional Ironic hardware types via the `ironic-understack`
Python package, registered as `ironic.hardware.types` entry points.

### netdev

The `netdev` hardware type is a stub type for network devices (firewalls,
load balancers) that Ironic tracks solely for Neutron physical port binding. It uses
noop or no-* interfaces for everything except `network`, which is set to
`neutron`. This means nodes of this type go through no deployment, inspection,
BIOS, RAID, rescue, or firmware lifecycle — Ironic only manages their port
bindings.

To use it, add `netdev` to `enabled_hardware_types` in `ironic.conf` and
ensure `noop` deploy and `neutron` network interfaces are also enabled.

### panos

The `panos` hardware type is a `netdev` for PAN-OS (Palo Alto) firewalls, so
these appliances can be told apart by their `driver`. It replaces the `netdev`
inspect and management interfaces with `panos` ones, which talk to the
appliance's XML API at `driver_info['management_ip']`. The no-op interfaces
remain available as fallbacks.

- **inspect** logs in and records the model and serial (only when enroll-fw
  hasn't already set them) and `firmware_version`. LLDP-based port
  discovery and HA peer discovery are not implemented yet.
- **management** has a `setup_initial_configuration` verify step, which
  currently only logs, and the manual clean steps `reset_to_factory_defaults`
  and `clear_configuration`. Those clean steps fail with "not implemented"
  instead of reporting success.

Credentials come from the `[netdev_panos]` oslo.config group. Login tries the
standard password first, then preconfig, then factory, so it works with
appliances at any point in their setup. `[netdev_panos] verify_ssl`
(default off) controls TLS verification.

To use it, add `panos` to `enabled_hardware_types`, `enabled_firmware_interfaces`,
`enabled_inspect_interfaces`, and `enabled_management_interfaces`. Nodes
enrolled before the `panos` interfaces existed keep their stored `no-firmware`,
`no-inspect` and `noop` interfaces until they are switched with
`openstack baremetal node set --firmware-interface panos --inspect-interface panos --management-interface panos`.

The firmware interface does not flash anything. Its `cache_firmware_components`
step (a verify, manual clean, and service step) records the PAN-OS release and
the installed content versions (applications, antivirus, WildFire, GlobalProtect
client, device dictionary) as the node's firmware components.

### cisco_nxos

The `cisco_nxos` hardware type is a `netdev` for Cisco NX-OS (Nexus) switches.
It replaces the `netdev` inspect, firmware and management interfaces with
`cisco_nxos` ones, which talk to NX-API (JSON-RPC over HTTPS) at
`driver_info['nxos_address']`. That is a URL such as
`https://192.0.2.20:8443`: https is assumed if the scheme is missing, the
port may be omitted, and the path defaults to `/ins` (NX-API's endpoint)
unless one is given. The switch needs `feature nxapi`. The inspect and
firmware interfaces only run `show` commands and never change the switch
configuration; only the management interface's steps change it. The no-op
interfaces remain available as fallbacks.

- **inspect** records the NX-OS and BIOS versions as firmware components, runs
  the `[cisco_nxos] inspection_hooks` on the inspection data below, stores
  it, and applies inspection rules to it, as redfish inspection does, so
  rules can copy details onto the node (for example the serial to
  `extra.serial`). It doesn't write anything to the node itself and doesn't
  create baremetal ports; that is left to an inspection hook working from the
  inventory's interfaces. `inspection_hooks` is a comma-separated list like
  `[redfish] inspection_hooks`, but empty by default, since the standard
  hooks expect a server's inventory. Everything but the SSH host keys is
  read in one NX-API request; `show ssh key` is read in a second, as text.
  Only `show version` and `show interface` are required; a switch that can't
  report the rest is logged, not failed.
- **inspection data** is stored like any other inspect interface's, so
  `openstack baremetal node inventory save` returns it. The plugin data has
  `ssh_host_keys` from `show ssh key`, if the switch reported any, keyed by
  algorithm (`rsa`, `ecdsa`): each has `public_key` in OpenSSH format,
  `fingerprint` (`SHA256:...`, computed from the key as `ssh-keygen -l`
  does) and, when reported, `bits` and `generated`. The inventory uses the
  standard keys where they fit. `interfaces` is
  always present, even if empty; the others are each left out if not
  reported:
    - `interfaces`: each physical Ethernet interface's name and burned-in
      MAC, with the module in it, if any, under `transceiver` (`type`,
      `vendor`, `part_number`, `revision`, `serial_number`, and
      `cisco_product_id` for Cisco-coded optics) from
      `show interface transceiver`.
    - `chassis`: the switch itself, with `hostname` from `show version` and
      `mac_address`, the switch MAC from `show vdc detail`. The MAC is kept
      out of `interfaces`, as agent inspection keeps `bmc_mac`, because it is
      not a port and should get no baremetal port. A server's LLDP data from its BMC can be
      matched whichever chassis ID the switch sends: by default NX-OS sends
      each interface's own MAC, and with `lldp chassis-id switch` it sends
      `chassis.mac_address`. The LLDP port ID is the interface name either way.
    - `system_vendor`: `manufacturer`, `product_name` and `serial_number`
      from `show version`, shaped like redfish inspection's. The model drops
      the leading `cisco`, `Chassis` and anything after it, and the family
      (`Nexus9000`) when a model follows it: `cisco Nexus9000 C93180YC-FX3
      Chassis` is `C93180YC-FX3`. A platform with no separate model keeps the
      family name: `Nexus 5548 Chassis` is `Nexus 5548`.
    - `cpu`: `model_name` from `show version` and `count`, the logical CPUs
      in `show system resources`.
    - `memory`: `total` (bytes) and `physical_mb` from `show version`. This
      is the memory NX-OS sees, a little under what is installed.
    - `components`: the chassis, slots, power supplies and fans from
      `show inventory`, each with `name`, `description`, `product_id`,
      `version_id` and `serial_number`.
- **firmware** does not flash anything. Its `cache_firmware_components` step
  (a verify, manual clean, and service step) records the running NX-OS release
  and BIOS version from `show version` as the `nxos` and `bios` firmware
  components, each only if reported.
- **management** has a `regenerate_ssh_host_key` step, which is a manual
  clean, deploy (priority 0, so only when requested) and service step. It
  takes `algorithm` (`rsa`, the default, or `ecdsa`) and `bits`: 1024, 2048
  (the default), 3072 or 4096 for RSA, where 3072 and 4096 need NX-OS
  10.5(2)F or later, and 256 (the default), 384 or 521 for ECDSA. Arguments
  are checked before the switch is contacted. NX-OS keeps one host key per
  algorithm, so only that algorithm's key is replaced. As Cisco documents,
  SSH is disabled while the key is generated (`no feature ssh`,
  `ssh key <algorithm> <bits> force`, `feature ssh`), dropping open SSH
  sessions; NX-API is unaffected. Each command is its own request, so SSH is
  re-enabled even if the key is rejected. The switch configuration is not
  saved. The new keys then replace `ssh_host_keys` in the node's stored
  inspection data; a node never inspected has none to update. For example:
  `openstack baremetal node clean <node> --clean-steps
  '[{"interface": "management", "step": "regenerate_ssh_host_key",
  "args": {"algorithm": "ecdsa", "bits": 384}}]'`.

Credentials are read from `driver_info`, named like the redfish driver's:
`nxos_username`, `nxos_password`, and `nxos_verify_ca` (a Boolean or a path to
a CA bundle). Any of them left unset falls back to the same option in the
`[cisco_nxos]` oslo.config group (`username`, `password`, `verify_ca`), so a
shared account can be configured once for the conductor and overridden per
node. A node must end up with a username and password from one or the other.
`verify_ca` defaults to false because switches ship with self-signed
certificates. Ironic masks `nxos_password` in API responses like any other
`*password*` key.

To use it, add `cisco_nxos` to `enabled_hardware_types`,
`enabled_firmware_interfaces`, `enabled_inspect_interfaces`, and
`enabled_management_interfaces`.
