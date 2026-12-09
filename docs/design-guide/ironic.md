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
It replaces the `netdev` inspect and firmware interfaces with `cisco_nxos`
ones, which talk to NX-API (JSON-RPC over HTTPS) at
`driver_info['nxos_address']`. That is a URL such as
`https://192.0.2.20:8443`: https is assumed if the scheme is missing, the
port may be omitted, and the path defaults to `/ins` (NX-API's endpoint)
unless one is given. The switch needs `feature nxapi`. Both
interfaces only run `show` commands and never change the switch
configuration. The no-op interfaces remain available as fallbacks.

- **inspect** records the NX-OS and BIOS versions as firmware components, runs
  the `[cisco_nxos] inspection_hooks` on the inspection data below, stores
  it, and applies inspection rules to it, as redfish inspection does, so
  rules can copy details onto the node (for example the serial to
  `extra.serial`). It doesn't write anything to the node itself and doesn't
  create baremetal ports; that is left to an inspection hook working from the
  inventory's interfaces. `inspection_hooks` is a comma-separated list like
  `[redfish] inspection_hooks`. It is empty by default because the standard
  hooks expect a server's inventory. UnderStack's Ironic values set it to
  `node_name`, which renames the node to `chassis.hostname`. With that,
  and an inspection rule copying `chassis.mac_address` to
  `properties['chassis_mac']`, the `lldp-switch-name` redfish hook can
  name the switch on a server's ports from its BMC's LLDP data alone (see
  the [inspection guide](../operator-guide/openstack-ironic-inspection-guide.md#lldp-switch-name-hook)). Everything is read in one NX-API request.
  Only `show version` and `show interface` are required; a switch that can't
  report the rest is logged, not failed.
- **inspection data** is stored like any other inspect interface's, so
  `openstack baremetal node inventory save` returns it. There is no plugin
  data. The inventory uses the standard keys where they fit. `interfaces` is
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
      `lldp-switch-name` only matches `chassis.mac_address` (through
      `chassis_mac`), so it needs `lldp chassis-id switch`.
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
`enabled_firmware_interfaces`, and `enabled_inspect_interfaces`.

## Inspection Hooks

Inspection hooks run on the data an inspect interface collects, in the order
they're listed. Each inspect interface has its own list, set in
`components/ironic/values.yaml`; a site can override any of them in its own
Ironic values. A hook that names `dependencies` refuses to load unless those
hooks come earlier in the same list; otherwise order is up to the list. Before
any hook's main step runs, every hook gets a preprocess step, which only
`ramdisk-error` uses.

UnderStack's hooks live in `python/ironic-understack` and are registered as
`ironic.inspection.hooks` entry points. The
[inspection guide](../operator-guide/openstack-ironic-inspection-guide.md#understack-inspection-hooks)
describes what each one does in detail.

### Redfish (`[redfish] inspection_hooks`)

Used by the `redfish` and `idrac-redfish` inspect interfaces. These run when
inspecting a server through its BMC, without booting it.

```text
validate-interfaces,ports,port-bios-name,lldp-switch-name,architecture,pci-devices,accelerators,resource-class,chassis_model,pci-device-capabilities
```

| Order | Hook | Source | Why it's enabled |
|-------|------|--------|------------------|
| 1 | `validate-interfaces` | Ironic | Builds the interface lists in the plugin data from the inventory. `ports` depends on it. |
| 2 | `ports` | Ironic | Creates a baremetal port for every interface (`[inspector] add_ports = all`) and deletes ports whose MAC is no longer in the inventory (`keep_ports = present`). Redfish inspection is where server ports come from. |
| 3 | `port-bios-name` | UnderStack | Names each port `<node>:<bios name>` and sets `extra.bios_name`. It clears the PXE flag `ports` sets on new ports. If no port is left PXE-enabled, it gives one port an `enrol` placeholder so the node can boot the agent. It depends on `ports`. |
| 4 | `lldp-switch-name` | UnderStack | Sets each port's `local_link_connection`, including the switch name. The BMC's LLDP data gives only the switch's chassis ID, so the hook looks that up against the `cisco_nxos` switch nodes' `chassis_mac`. It depends on `ports`. |
| 5 | `architecture` | Ironic | Sets `properties.cpu_arch`. |
| 6 | `pci-devices` | Ironic | Counts PCI devices into capabilities, but only for `[inspector] pci_device_alias` entries. UnderStack sets none, so it does nothing by default; `pci-device-capabilities` does this job. |
| 7 | `accelerators` | Ironic | Sets `properties.accelerators` from the PCI devices Ironic's known-accelerators list matches. |
| 8 | `resource-class` | UnderStack | Matches the hardware against the [device types](device-types.md) and sets the node's resource class, clearing it if nothing matches. Inspection fails if the inventory lacks memory, disks or CPU. |
| 9 | `chassis_model` | UnderStack | Sets the `CUSTOM_CHASSIS_<MANUFACTURER>_<MODEL>` trait. |
| 10 | `pci-device-capabilities` | UnderStack | Sets a `pci_device_<name>` capability for each `[ironic_understack] pci_device_capabilities` device present. Empty by default; sites list their GPUs and other cards. |

Why this order:

- `validate-interfaces`, `ports` and `port-bios-name` must come in that order:
  each depends on the one before it.
- `lldp-switch-name` needs `ports` before it, and comes after `port-bios-name`
  on purpose. On a newly enrolled node, the port `port-bios-name` picks for
  enrol keeps `pxe_enabled` and `physical_network: enrol` but gets its real
  `local_link_connection` instead of the placeholder. Undersync treats `enrol`
  as a no-op, and neutron-understack binds by physical network rather than by
  `switch_info`, so this configures nothing on the switch. It does let the
  Nautobot sync cable that port. Before `port-bios-name`, the placeholder would
  overwrite that port's real connection until the next inspection.
- The hooks from `architecture` on don't depend on each other or on the
  ports, so their order among themselves doesn't matter. They follow the port
  hooks so that the ports are created and named even when a later hook fails
  inspection (`resource-class` and `chassis_model` fail it on an incomplete
  inventory).

### Agent (`[inspector] hooks`)

Used by the `agent` inspect interface. These run when the server boots the
Ironic Python Agent (IPA). Agent inspection runs after redfish inspection
mainly to collect LLDP (`extra_kernel_params: ipa-collect-lldp=1`). Its
`update-baremetal-port` sets the physical network, PXE port and switch traits
that redfish inspection doesn't.

```text
ramdisk-error,validate-interfaces,architecture,pci-devices,parse-lldp,update-baremetal-port,chassis_model
```

| Order | Hook | Source | Why it's enabled |
|-------|------|--------|------------------|
| 1 | `ramdisk-error` | Ironic | Fails inspection if IPA reported an error. It acts in the preprocess step, so its position doesn't matter. |
| 2 | `validate-interfaces` | Ironic | Builds the interface lists in the plugin data. `update-baremetal-port` depends on it. |
| 3 | `architecture` | Ironic | Sets `properties.cpu_arch`, as in the redfish list. |
| 4 | `pci-devices` | Ironic | Does nothing by default, as in the redfish list. |
| 5 | `parse-lldp` | Ironic | Decodes IPA's raw LLDP TLVs into `plugin_data['parsed_lldp']`, including the switch system name. `update-baremetal-port` depends on it. |
| 6 | `update-baremetal-port` | UnderStack | Sets each port's `local_link_connection`, `physical_network`, `category` and `pxe_enabled` from LLDP, and the `CUSTOM_<GROUP>_SWITCH` traits. If any parsed LLDP data exists, ports missing from it have those port attributes cleared. With no parsed LLDP data, ports and traits are left untouched. |
| 7 | `chassis_model` | UnderStack | Sets the chassis trait, as in the redfish list. |

Why this order:

- `validate-interfaces` and `parse-lldp` must come before
  `update-baremetal-port`, which depends on both.
- There's no `ports` hook: the ports already exist from redfish inspection,
  and agent inspection only updates them. There's no `resource-class` either,
  since redfish inspection sets it.

### Cisco NX-OS (`[cisco_nxos] inspection_hooks`)

Used by the [`cisco_nxos`](#cisco_nxos) inspect interface. The option is empty
by default, since the standard hooks expect a server's inventory; UnderStack
sets:

```text
node_name
```

| Order | Hook | Source | Why it's enabled |
|-------|------|--------|------------------|
| 1 | `node_name` | UnderStack | Renames the node to the switch's `chassis.hostname`. `lldp-switch-name` names a server port's switch after the switch node. |

`lldp-switch-name` also needs each switch's chassis MAC in
`properties['chassis_mac']`. No hook records it; a site sets it with an
inspection rule (see the [inspection guide](../operator-guide/openstack-ironic-inspection-guide.md#lldp-switch-name-hook)).

### Not enabled by default

- `node-name-check` (UnderStack) fails inspection unless the node is named
  `<manufacturer>_<serial number>`, using the inventory's manufacturer as
  reported (`Dell Inc._<serial>`). No list enables it, and it would fail
  nodes named the usual way (`Dell-<serial>`).
