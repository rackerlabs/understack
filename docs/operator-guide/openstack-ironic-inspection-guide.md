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
    G --> I[understack-ports hook]
    G --> K[chassis_model hook]

    H --> M[Set resource_class]
    I --> N[Set port names, switch connections & PXE flags]
    K --> P[Add chassis trait]

    M --> R[Node Ready]
    N --> R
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
| `understack-ports` | Sets port names and `extra.bios_name`, and switch connections, `physical_network` and PXE from the LLDP data the BMC reports. See [UnderStack Ports Hook](#understack-ports-hook) |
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
| `chassis_model` | Adds the `CUSTOM_CHASSIS_` trait for the chassis model |

Agent inspection no longer updates ports: the `understack-ports` hook does
that after Redfish inspection. Agent and Redfish inspection store their data
in the same place on the node, and each overwrites the other, so the
inventory and plugin data seen after an agent inspection have the agent's
(different) structure.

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

### UnderStack Ports Hook

The `understack-ports` hook sets up a server's baremetal ports from Redfish
inspection data, with no need for agent inspection. It replaces the former
`port-bios-name` and `update-baremetal-port` hooks, and runs after the
`validate-interfaces` and `ports` hooks.

**Prerequisites:**

* **Dell servers only, inspected with `idrac-redfish`** (or
  `idrac-redfish-understack`). iDRAC reports LLDP neighbours under the same
  names as the inventory's interfaces. Generic `redfish` inspection keys them
  by network adapter port instead, which can't be matched reliably, so for
  any other inspect interface the hook logs a warning and ignores the LLDP
  data: ports are named, but their switch connections are left unchanged.
* **The leaf switches must send a switch-wide LLDP chassis ID**, configured
  on NX-OS with `lldp chassis-id switch`. With the NX-OS default, each
  interface sends its own MAC as the chassis ID, which matches no switch, and
  the hook cannot record the server's connections.
* Each switch must be enrolled as a `cisco_nxos` baremetal node and
  inspected, so that an inspection rule copies its chassis MAC from the
  inventory to `extra.chassis_mac_address`. The BMC reports only the
  switch's chassis MAC and port, not its name; the hook finds the switch's
  name from this node.

**What it does:**

1. Sets `extra.bios_name` on each port from the Redfish interface name (e.g.
   `NIC.Integrated.1-1-1`), removing it from ports whose MAC isn't in the
   inventory, and sets the port `name` as `{node_name}:{bios_name}`

2. Reads the LLDP neighbour of each interface that the BMC reports
   (`plugin_data.parsed_lldp`), ignoring entries that are not node interfaces
   such as the BMC's own port (`iDRAC.Embedded.1`), and finds each switch by
   its chassis MAC

3. Sets `local_link_connection` on each connected port:

   ```json
   {
     "port_id": "<switch-port>",
     "switch_id": "<switch-chassis-mac>",
     "switch_info": "<switch-hostname>"
   }
   ```

4. Determines `physical_network` based on switch naming conventions and VLAN
   group mapping, and validates the topology (inspection fails if, for
   example, the node is not connected to both network switches). Only
   `-network` and `-storage` VLAN groups are kept; any other (such as
   `-storage-appliance`) leaves `physical_network` unset.

5. Sets port `category` for specialized networks (e.g., "storage" for storage
   network connections)

6. Sets `pxe_enabled` only on the port connected to the first switch
   (naturally sorted by name) of each `-network` VLAN group

7. Adds node traits based on VLAN group connections (e.g.,
   `CUSTOM_STORAGE_SWITCH` when connected to storage switches)

If LLDP shows any interface connected to a switch the hook can't find (no
`cisco_nxos` node has that `extra.chassis_mac_address`), inspection fails
and the node goes to `inspect failed`, without the hook changing any port.
The node's `last_error` names each such interface with the chassis MAC and
switch port it saw, so enrol and inspect that switch, or check that it sends
`lldp chassis-id switch`, then inspect the node again. LLDP entries that
aren't node interfaces, such as the BMC's own port (`iDRAC.Embedded.1`), are
ignored.

Otherwise, ports with no LLDP neighbour have `local_link_connection`,
`physical_network`, `category` and `pxe_enabled` cleared. If there is no
LLDP data for the node's interfaces at all, the hook leaves the ports'
existing switch connections and the node's traits unchanged. It only clears `pxe_enabled` on ports with no `physical_network`:
the `ports` hook sets it on every port it creates, and a port UnderStack
meant to PXE boot always has a `physical_network`. No placeholder (`enrol`)
connection is created.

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
| `switch_name_suffix` | `""` (UnderStack sets `.rackspace.net`) | Domain appended to switch names, unless already present, in ports' `local_link_connection.switch_info` |
| `pci_device_capabilities` | `{}` | Maps PCI device IDs (`vendor:product`) to capability names for `pci-device-capabilities` |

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
2. **Check IPA inspection**: Agent inspection must complete successfully for LLDP data
3. **Verify switch naming**: Switch hostnames must follow the expected naming convention for VLAN group mapping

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
