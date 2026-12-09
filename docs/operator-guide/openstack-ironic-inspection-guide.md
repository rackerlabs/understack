# Ironic Inspection Guide

This guide explains how to inspect baremetal nodes in OpenStack Ironic, covering both out-of-band (Redfish) and in-band (Agent) inspection methods.

## Purpose

Hardware inspection is the process of discovering and validating the physical characteristics of bare metal servers. In UnderStack, inspection serves two primary functions:

* **Enrolling new nodes**: When servers are added to the infrastructure, inspection discovers hardware specifications (CPU, memory, drives, network interfaces) and automatically assigns the appropriate resource class based on [device type](../design-guide/device-types.md) definitions
* **Validating existing nodes**: For servers already in the system, inspection confirms the hardware matches expected specifications and detects any changes (such as hardware replacements or upgrades)

Inspection integrates with [OpenStack Ironic](https://docs.openstack.org/ironic/latest/admin/inspection.html), extending its capabilities with custom inspection hooks that handle UnderStack-specific requirements like device type matching and LLDP-based network topology discovery.

---

## Overview

UnderStack uses **Redfish inspection as the primary method** for discovering hardware specifications. Redfish provides out-of-band access to detailed hardware inventory through the BMC without requiring the server to boot, making it faster and less disruptive than in-band alternatives.

The two-phase inspection process:

1. **Redfish Inspection (Out-of-Band)**: Queries the BMC directly via Redfish API to gather hardware inventory without booting the server
2. **Agent Inspection (In-Band)**: Boots the Ironic Python Agent (IPA) to collect detailed hardware information including LLDP data from network switches

The inspection workflow prioritizes Redfish data collection, then supplements with agent inspection specifically for LLDP-based network topology discovery. This approach minimizes server downtime while ensuring complete hardware and network information.

```mermaid
graph TD
    A[Server Enrolled] --> B{Current State?}
    B -->|enroll| C[Transition to manageable]
    B -->|manageable| D[Run Inspection]
    B -->|available| C
    C --> D

    D --> E[Redfish Inspection]
    E --> F[Agent Inspection]
    F --> G[Post-Inspection Hooks]

    G --> H[resource-class hook]
    G --> I[port-bios-name hook]
    G --> S[lldp-switch-name hook]
    G --> J[update-baremetal-port hook]
    G --> K[chassis_model hook]

    H --> M[Set resource_class]
    S --> O
    I --> N[Set port names & PXE flags]
    J --> O[Populate switch connections]
    K --> P[Add chassis trait]

    M --> R[Node Ready]
    N --> R
    O --> R
    P --> R
```

The Argo workflow [inspect-server](https://github.com/rackerlabs/understack/blob/main/workflows/argo-events/workflowtemplates/inspect-server.yaml) automates this process, running both inspection phases sequentially.

---

## Inspection Interfaces

### Redfish / iDRAC-Redfish (Out-of-Band)

Out-of-band inspection queries the BMC directly without booting the server. Use `redfish` for generic Redfish-compliant hardware or `idrac-redfish` for Dell servers.

* **Preferred method** for hardware discovery
* Provides CPU, memory, drive, and network interface details
* Fast execution with no impact on server workloads
* UnderStack extends Ironic's Redfish inspection with custom interfaces (`redfish-understack` and `idrac-redfish-understack`) that integrate device type matching

```bash
# Set the inspect interface
openstack baremetal node set <NODE_UUID_OR_NAME> --inspect-interface idrac-redfish

# Run inspection
openstack baremetal node inspect <NODE_UUID_OR_NAME> --wait
```

**Redfish Inspection Hooks** (`[redfish] inspection_hooks`; see
[Inspection Hooks](../design-guide/ironic.md#inspection-hooks) for the
default list, its order and why each hook is enabled):

| Hook | Description |
|------|-------------|
| `validate-interfaces` | Validates discovered network interfaces |
| `ports` | Creates Ironic port objects from Redfish ethernet interfaces |
| `port-bios-name` | Sets port name and `extra.bios_name` from Redfish interface identity (e.g., "NIC.Integrated.1-1") |
| `lldp-switch-name` | Names each port's switch by looking its LLDP chassis ID up against the switch nodes, and sets the port's `local_link_connection` |
| `architecture` | Detects CPU architecture (x86_64, aarch64) |
| `pci-devices` | Counts `[inspector] pci_device_alias` PCI devices into capabilities (none configured by default) |
| `accelerators` | Sets `properties.accelerators` from known accelerator PCI devices |
| `resource-class` | Matches hardware specs against device-types to set the node's resource class |
| `chassis_model` | Adds the `CUSTOM_CHASSIS_` trait for the chassis model |
| `pci-device-capabilities` | Adds a capability per configured PCI device present |

### Agent (In-Band)

In-band inspection boots the Ironic Python Agent (IPA) ramdisk to collect detailed hardware information, including LLDP data from connected switches.

* Primary purpose: LLDP discovery for network topology mapping
* Collects switch connection data that Redfish cannot provide
* Required for populating `local_link_connection` on ports

```bash
# Set the inspect interface
openstack baremetal node set <NODE_UUID_OR_NAME> --inspect-interface agent

# Run inspection
openstack baremetal node inspect <NODE_UUID_OR_NAME> --wait
```

**Agent Inspection Hooks** (`[inspector] hooks`, with
`extra_kernel_params: ipa-collect-lldp=1`; see
[Inspection Hooks](../design-guide/ironic.md#inspection-hooks) for the
default list and order):

| Hook | Description |
|------|-------------|
| `ramdisk-error` | Reports errors from the IPA ramdisk |
| `validate-interfaces` | Validates discovered network interfaces |
| `architecture` | Detects CPU architecture |
| `pci-devices` | Counts `[inspector] pci_device_alias` PCI devices into capabilities (none configured by default) |
| `parse-lldp` | Parses LLDP TLVs to extract switch connection info (switch name, port, chassis ID) |
| `update-baremetal-port` | Updates port `local_link_connection`, `physical_network`, `category` and `pxe_enabled` from LLDP data |
| `chassis_model` | Adds the `CUSTOM_CHASSIS_` trait for the chassis model |

---

## UnderStack Inspection Hooks

UnderStack extends Ironic's inspection with custom hooks that process discovered hardware data. These hooks are implemented in `python/ironic-understack` and registered as Ironic inspection hook entry points.

### Resource Class Hook

The `resource-class` hook is responsible for matching discovered hardware against [device type](../design-guide/device-types.md) definitions and setting the node's `resource_class` property.

**What it does:**

1. Extracts hardware specifications from the inspection inventory:
   * CPU model and core count
   * Memory size (in MB)
   * Drive sizes
   * Manufacturer and model name

2. Normalizes manufacturer names:
   * Removes "Inc." suffix
   * Converts "HP" to "HPE"
   * Cleans model names (removes SKU information)

3. Loads device type definitions from the ConfigMap

4. Matches the discovered hardware against device type resource classes by comparing:
   * Manufacturer and model (exact match)
   * CPU model (exact match)
   * Memory size (exact match)
   * Minimum disk space (machine must meet minimum)

5. Sets the matched resource class name on the Ironic node

**Integration**: This hook connects hardware inspection to the [device type](../design-guide/device-types.md) system. The assigned `resource_class` is then used by [flavor definitions](../design-guide/flavors.md) to create Nova flavors for workload scheduling.

### Port BIOS Name Hook

The `port-bios-name` hook sets port naming and PXE boot configuration based on Redfish-discovered interface data.

**What it does:**

1. Sets `extra.bios_name` on each port from Redfish interface data (the
   interface name, e.g. `NIC.Integrated.1-1`), removing it from ports whose
   MAC isn't in the inventory
2. Sets the port `name` as `{node_name}:{bios_name}`
3. Clears `pxe_enabled` on ports with no `physical_network`. The `ports` hook
   sets it on every port it creates, and a port UnderStack meant to PXE boot
   always has a `physical_network`.
4. If no port is left PXE-enabled (a newly enrolled node), picks one port and
   sets `pxe_enabled=True`, `physical_network=enrol` and a placeholder
   `local_link_connection` (`switch_info: "None"`), so Neutron can bind the
   provisioning port and the node can boot the agent

### LLDP Switch Name Hook

The `lldp-switch-name` hook gives ports a `local_link_connection` from Redfish
inspection alone, without booting the agent. The LLDP data a BMC reports (Dell
`DellSwitchConnections` on iDRAC9, or the standard Redfish `LLDPReceive`)
carries the switch's chassis ID and port ID but usually not its system name,
so the hook works out the switch from its chassis ID.

**What it does:**

1. Reads the switch nodes (driver `cisco_nxos`) once, in one query, and maps
   each one's `properties['chassis_mac']` to its node name. Both come from
   inspecting the switch: an inspection rule records the MAC (see below)
   and the [`node_name`](#node-name-hook) hook names the node after the
   switch's hostname. A MAC that more than one switch node claims is
   ignored and logged.
2. For each interface in `plugin_data['parsed_lldp']`, uses the
   `switch_system_name` if the LLDP data has one, or else the switch node
   whose MAC is the chassis ID. The switch nodes are only read if some
   interface needs them.
3. Lower-cases the name, appends `[ironic_understack] switch_name_suffix`
   (empty by default) and stores it as the interface's `switch_system_name`
   in the inspection data.
4. Sets `local_link_connection` on the port with the interface's MAC:

   ```json
   {
     "port_id": "Ethernet1/8",
     "switch_id": "c4:7e:e0:e4:10:7f",
     "switch_info": "f20-2-1.iad3"
   }
   ```

Ports whose switch can't be found (no switch node with that MAC yet), or that
have no LLDP data, keep their `local_link_connection`, and a warning is
logged. The hook does not set `physical_network`, `category`, `pxe_enabled`
or traits; those still come from `update-baremetal-port` during agent
inspection.

The switches must be enrolled as `cisco_nxos` nodes and inspected before the
servers connected to them. They must also send their switch MAC as the LLDP
chassis ID (`lldp chassis-id switch`), not each interface's MAC.

UnderStack ships no hook that records the switch's MAC, so a site copies
the inventory's `chassis.mac_address` into `properties['chassis_mac']` with
an inspection rule. These rules do it, and remove the property if a later
inspection no longer reports a MAC:

```yaml
- description: Record a switch's chassis MAC in its node properties
  phase: main
  conditions:
    - op: "!is-empty"
      args:
        value: "{inventory[chassis][mac_address]}"
  actions:
    - op: "set-attribute"
      args:
        path: "properties/chassis_mac"
        value: "{inventory[chassis][mac_address]}"
- description: Remove a chassis MAC the switch no longer reports
  phase: main
  conditions:
    - op: "is-empty"
      args:
        value: "{inventory[chassis][mac_address]}"
    - op: "!is-empty"
      args:
        value: "{node.properties[chassis_mac]}"
  actions:
    - op: "del-attribute"
      args:
        path: "properties/chassis_mac"
```

The hook lower-cases the stored MAC before matching, so the rule can copy it
as the switch reports it.

See [Inspection Hooks](../design-guide/ironic.md#inspection-hooks) for where
it runs in the redfish list and why.

### Update Baremetal Port Hook

The `update-baremetal-port` hook populates port attributes from LLDP data discovered during agent inspection, enabling accurate network topology mapping.

**What it does:**

1. Parses LLDP data from each inspected interface to extract:
   * Switch system name (hostname)
   * Switch port ID
   * Switch chassis ID

2. Sets `local_link_connection` on each Ironic port:

   ```json
   {
     "port_id": "<switch-port>",
     "switch_id": "<switch-chassis-id>",
     "switch_info": "<switch-hostname>"
   }
   ```

3. Determines `physical_network` based on switch naming conventions and VLAN
   group mapping. Only `-network` and `-storage` VLAN groups are kept; any
   other (such as `-storage-appliance`) leaves `physical_network` unset.

4. Sets port `category` for specialized networks (e.g., "storage" for storage network connections)

5. Sets `pxe_enabled` only on the port connected to the first switch
   (naturally sorted by name) of each `-network` VLAN group

6. Adds node traits based on VLAN group connections (e.g., `CUSTOM_STORAGE_SWITCH` when connected to storage switches)

If any parsed LLDP data exists, ports missing from it have
`local_link_connection`, `physical_network`, `category` and `pxe_enabled`
cleared. If no parsed LLDP data exists for the node, the hook returns without
changing any ports or traits, preserving existing connections and any `enrol`
placeholder.

#### VLAN Group Configuration

Switch suffixes are mapped to VLAN groups based on naming conventions:

| Switch Suffix | VLAN Group |
|---------------|------------|
| `-1` to `-9` | network |
| `-1f`, `-2f` | storage |
| `-3f`, `-4f` | storage-appliance |
| `-1d` | bmc |

### Chassis Model Hook

The `chassis_model` hook adds a custom trait identifying the specific hardware chassis model.

**What it does:**

1. Extracts chassis model from `system_vendor.product_name`
2. Normalizes manufacturer name (handles "DELL", "HP" variants)
3. Creates a trait in the format: `CUSTOM_CHASSIS_{MANUFACTURER}_{CHASSIS_MODEL}`

**Example**: A Dell PowerEdge R7615 receives the trait `CUSTOM_CHASSIS_DELL_POWEREDGE_R7615`

The hook owns the `CUSTOM_CHASSIS_` namespace: on re-inspection it removes any
other `CUSTOM_CHASSIS_` trait and leaves all other traits untouched.

This trait enables [flavor definitions](../design-guide/flavors.md) to target specific hardware models. See [hardware traits](../design-guide/hardware-traits.md) for more on how traits work.

### PCI Device Capabilities Hook

The `pci-device-capabilities` hook adds a node capability for each configured
PCI device the inventory has, so flavors can target nodes by card.

**What it does:**

If the inventory's `pci_devices` field is missing or empty, the hook returns
without changing capabilities. Otherwise, it:

1. Counts the inventory's PCI devices whose `vendor_id:product_id` is a key of
   `[ironic_understack] pci_device_capabilities`
2. Sets the capability `pci_device_<name>:<count>` for each one found
   (e.g. `pci_device_amd_gpu_mi350p:2`)
3. Removes `pci_device_` capabilities for devices no longer present

The mapping is empty by default. With nonempty PCI inventory, an empty mapping
causes the hook to remove any existing `pci_device_` capabilities and add none.
Missing or empty PCI inventory preserves those capabilities, even with an
empty mapping.

### Node Name Check Hook

The `node-name-check` hook validates that the node identity matches the expected hardware.
It isn't enabled in any of the default hook lists.

**What it does:**

1. Expects node names to follow the format `{Manufacturer}_{SerialNumber}`,
   using `system_vendor.manufacturer` as reported (e.g. `Dell Inc._ABC1234`)
2. Reads the serial number from `system_vendor.serial_number` only (not `sku`)
3. Fails inspection if either is missing, or if the node name doesn't match

**Use case**: This hook detects hardware replacements. If a server's motherboard is replaced (changing the serial number), the hook will fail inspection, alerting operators that the node identity has changed and requires review.

### Node Name Hook

The `node_name` hook names a node after the hostname the device reports. For
the `cisco_nxos` driver, the node is renamed to the inventory's
`chassis.hostname` (for example `f20-2-1.iad3`); for every other driver it does
nothing, since servers are named from their manufacturer and serial (see
`node-name-check`). If the hostname is missing, isn't a valid node name, or
another node already has it, the hook logs this and the node keeps its name.
`lldp-switch-name` names a server port's switch after the switch's node, so
this is how the switch hostname reaches the server's ports.

### Hook Execution Order

Hooks run in the order their list gives, one list per inspect interface. See
[Inspection Hooks](../design-guide/ironic.md#inspection-hooks) for the default
lists, their order and the dependencies between hooks.

---

## Integration with Device Types and Flavors

Hardware inspection is the bridge between physical hardware and OpenStack scheduling:

```mermaid
graph LR
    A[Physical Server] -->|Inspection| B[Ironic Node]
    B -->|resource_class| C[Device Type Match]
    B -->|traits| D[Hardware Capabilities]
    C --> E[Nova Flavor]
    D --> E
    E --> F[Workload Scheduling]
```

1. **Inspection** discovers hardware specifications and populates the Ironic node
2. **Device type matching** assigns the appropriate `resource_class` based on CPU/memory/drives
3. **Trait discovery** adds hardware capability traits (NVMe, GPU, NIC models, chassis)
4. **Flavor matching** uses `resource_class` and traits to determine eligible Nova flavors
5. **Scheduling** places workloads on appropriate hardware

See also:

* [Device Types](../design-guide/device-types.md) - Defining hardware models and resource classes
* [Hardware Traits](../design-guide/hardware-traits.md) - Trait discovery and usage
* [Flavors](../design-guide/flavors.md) - Creating Nova flavors from resource classes and traits

---

## Configuration

Inspection hooks are configured in the Ironic configuration. Key settings in `ironic_understack` section:

| Setting | Default | Description |
|---------|---------|-------------|
| `device_types_dir` | `/var/lib/understack/device-types` | Directory containing device type YAML definitions |
| `switch_name_vlan_group_mapping` | See VLAN table above | Maps switch suffixes to VLAN group names |
| `pci_device_capabilities` | `{}` | Maps PCI device IDs (`vendor:product`) to capability names for `pci-device-capabilities` |
| `switch_name_suffix` | `""` | Domain suffix (e.g. `.example.net`) appended to a switch name, when it doesn't already end in it, before it's stored as a port's `switch_info`; used by `update-baremetal-port` and `lldp-switch-name`. Empty stores names as found, lower-cased |

---

## Automated Inspection Workflow

The `inspect-server` Argo workflow handles the complete inspection process:

1. Reads the node's current driver and provision state
2. Moves the node to `manageable` state if needed
3. Runs Redfish inspection (sets `--inspect-interface redfish` or `idrac-redfish`)
4. Runs Agent inspection (sets `--inspect-interface agent`)
5. Returns the node to its original state

To trigger the workflow manually:

```bash
argo submit -n argo-events --from workflowtemplate/inspect-server -p node=<NODE_UUID_OR_NAME>
```

---

## Viewing Inspection Data

### Node Inventory

After inspection completes, retrieve the full hardware inventory:

```bash
openstack baremetal node inventory save <NODE_UUID_OR_NAME> --file inspection-data.json
```

Sample inventory data:

```json
{
    "inventory": {
        "memory": {
            "physical_mb": 98304
        },
        "cpu": {
            "count": 32,
            "model_name": "AMD EPYC 9124 16-Core Processor",
            "frequency": 4400,
            "architecture": "x86_64"
        },
        "disks": [
            {
                "name": "Solid State Disk 0:1:0",
                "size": 479559942144
            }
        ],
        "interfaces": [
            {
                "mac_address": "D4:CB:E1:BF:8E:21",
                "name": "NIC.Integrated.1-1"
            }
        ],
        "system_vendor": {
            "product_name": "PowerEdge R7615",
            "serial_number": "MXVX4003C100KL",
            "manufacturer": "Dell Inc."
        },
        "boot": {
            "current_boot_mode": "uefi"
        }
    },
    "plugin_data": {
        "parsed_lldp": {
            "eno1": {
                "switch_system_name": "a1-1-1.ord1.rackspace.net",
                "switch_chassis_id": "aa:bb:cc:dd:ee:ff",
                "switch_port_id": "Ethernet1/1"
            }
        }
    }
}
```

### Node Properties and Ports

```bash
# View node details including resource_class and properties
openstack baremetal node show <NODE_UUID_OR_NAME> -f json

# List ports with local_link_connection info
openstack baremetal port list --node <NODE_UUID_OR_NAME> --long
```

### Check Node History

The node history shows recent errors and state transitions:

```bash
openstack baremetal node history list <NODE_UUID_OR_NAME>
```

For detailed error information:

```bash
openstack baremetal node history get <NODE_UUID_OR_NAME> <EVENT_UUID>
```

---

## Troubleshooting

### Resource Class Not Set

If a node's `resource_class` is not set after inspection:

1. **Check device type definitions**: Ensure a device type exists for the hardware manufacturer and model
2. **Verify hardware specs match**: The CPU model, memory, and drive sizes must match a resource class definition
3. **Check inspection logs**: Look for matching errors in the Ironic conductor logs

### Port Local Link Connection Missing

If ports don't have `local_link_connection` data:

1. **Verify LLDP is enabled**: Switches must be configured to send LLDP frames
2. **Check the switch is known** (Redfish inspection): `lldp-switch-name` logs
   `no cisco_nxos switch node has chassis_mac <mac>` when no switch node has the
   chassis ID the server's BMC reports. Enroll and inspect the switch as a
   `cisco_nxos` node, then check `openstack baremetal node show <switch> -f
   value -c properties` has a `chassis_mac` equal to the port's
   `switch_chassis_id` in the server's inspection data
3. **Check IPA inspection**: Agent inspection must complete successfully for LLDP data
4. **Verify switch naming**: Switch hostnames must follow the expected naming convention for VLAN group mapping

### Node Name Check Failures

If the `node-name-check` hook fails:

1. **Hardware replacement detected**: The serial number doesn't match the node name
2. **Review the change**: Verify whether hardware was intentionally replaced
3. **Update node name**: If hardware was replaced, update the node name to match the new serial number

### Inspection Timeout

```bash
# Check the node's last error
openstack baremetal node show <NODE_UUID_OR_NAME> -c last_error

# Abort the stuck inspection
openstack baremetal node abort <NODE_UUID_OR_NAME>
```

### Conductor Logs

For deeper investigation, check the Ironic conductor logs:

```bash
kubectl logs -n openstack -l application=ironic,component=conductor --tail=500 | grep <NODE_UUID>
```

---

## Manual Inspection Commands

### Switch Between Inspection Interfaces

```bash
# Use Redfish (out-of-band) inspection
openstack baremetal node set <NODE_UUID_OR_NAME> --inspect-interface redfish

# Use iDRAC-Redfish for Dell servers
openstack baremetal node set <NODE_UUID_OR_NAME> --inspect-interface idrac-redfish

# Use Agent (in-band) inspection
openstack baremetal node set <NODE_UUID_OR_NAME> --inspect-interface agent
```

### Re-run Inspection

```bash
# Ensure node is in manageable state
openstack baremetal node manage <NODE_UUID_OR_NAME> --wait

# Run inspection
openstack baremetal node inspect <NODE_UUID_OR_NAME> --wait

# Return to available state
openstack baremetal node provide <NODE_UUID_OR_NAME> --wait
```

---

## External References

* [Ironic Inspection Documentation](https://docs.openstack.org/ironic/latest/admin/inspection.html)
* [Ironic Python Agent (IPA)](https://docs.openstack.org/ironic-python-agent/latest/)
* [Redfish Specification](https://www.dmtf.org/standards/redfish)
