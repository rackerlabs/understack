"""Inspection hook to set a server's baremetal ports and related attributes."""

import re
from typing import Any
from typing import ClassVar

from ironic import objects
from ironic.common import exception
from ironic.drivers.modules.inspector.hooks import base
from oslo_log import log as logging

import ironic_understack.utils.vlan_group_name_convention
from ironic_understack.conf import CONF
from ironic_understack.utils.inspected_port import InspectedPort
from ironic_understack.utils.ironic_wrapper import ironic_ports_for_node
from ironic_understack.utils.nxos_api import normalize_mac

LOG = logging.getLogger(__name__)

# Physnet suffixes realized through ML2 + Undersync. Other derived physnets
# (e.g. "-storage-appliance") are nulled so they don't reach binding.
REALIZED_PHYSNET_SUFFIXES = ("-network", "-storage")

# Hardware type of the baremetal nodes that represent switches.
SWITCH_DRIVER = "cisco_nxos"

# Inspect interfaces whose parsed_lldp we can trust. iDRAC's OEM LLDP data is
# keyed by the same names as the inventory's interfaces. Generic redfish keys
# it by NetworkAdapter Port Id, which needn't match (or even be unique), so an
# LLDP neighbour could be credited to the wrong NIC.
LLDP_INSPECT_INTERFACES = ("idrac-redfish", "idrac-redfish-understack")


class UnderstackPortsHook(base.InspectionHook):
    """Name the node's baremetal ports and record their switch connections.

    Runs after the "ports" hook has created or deleted a baremetal port for
    each NIC in the inventory.

    For every port we set:

    - ``name`` (``<node name>:<BIOS name>``) and ``extra.bios_name`` from the
      interface names in the inventory, e.g. "NIC.Integrated.1-1-1".

    When redfish/idrac inspection found LLDP neighbours (which is saved in
    plugin_data.parsed_lldp), we validate the topology and, for every port, set
    or clear:

    - ``local_link_connection`` {port_id, switch_id, switch_info}
    - ``physical_network`` (e.g. "a1-1-network")
    - ``category`` (e.g. "network", "storage")
    - ``pxe_enabled``, only for the connection to the primary network switch

    We also add or remove the node's ``CUSTOM_*_SWITCH`` traits to show whether
    this switch has connections to network and/or storage.

    The BMC reports only the switch's chassis MAC and port, not its name, so
    the switch is looked up - this requires there to be a ``cisco_nxos``
    baremetal node whose ``extra.chassis_mac_address`` matches the LLDP chassis
    ID (an inspection rule copies it there from the switch's inventory). This
    further relies on the switches sending a switch-wide chassis ID, which is
    the LLDP standard but on Cisco Nexus switches this requires the switch to
    be configured with ``lldp chassis-id switch``.

    LLDP data is only used for nodes inspected with ``idrac-redfish`` (see
    LLDP_INSPECT_INTERFACES); for others we log a warning and ignore it.

    If LLDP shows an interface connected to a switch that can't be found, the
    hook fails inspection without updating any port, and the node's
    last_error names the interfaces and chassis MACs, rather than the ports
    silently losing their connections.

    With no LLDP data for the node's interfaces, the ports' existing
    connection details are left alone; we only clear the PXE flag on ports
    that have no ``physical_network``, i.e. that have not yet been connected,
    so that neutron does not assign them addresses.
    """

    # "validate-interfaces" provides the all_interfaces field in plugin_data.
    # "ports" creates the baremetal ports that we update.
    dependencies: ClassVar[list[str]] = ["validate-interfaces", "ports"]

    def __call__(self, task, inventory, plugin_data):
        node = task.node

        ports = list(ironic_ports_for_node(task.context, node.id))
        if not ports:
            LOG.error("No baremetal ports in Ironic for node %s", node.uuid)
            return

        bios_names = _bios_names_by_mac(inventory)
        for port in ports:
            _set_bios_name(port, bios_names.get(port.address.lower()), node.name)

        if node.inspect_interface in LLDP_INSPECT_INTERFACES:
            connections = _lldp_connections(task, plugin_data)
        else:
            LOG.warning(
                "Node %s uses inspect interface %s, whose LLDP data can't be "
                "matched to the node's interfaces (only %s is supported), so "
                "LLDP data is ignored",
                node.uuid,
                node.inspect_interface,
                ", ".join(LLDP_INSPECT_INTERFACES),
            )
            connections = []

        if connections:
            _set_connections(task, ports, connections)
        else:
            LOG.warning(
                "No LLDP connections for node %s, "
                "leaving the ports' switch connections unchanged",
                node.uuid,
            )
            for port in ports:
                _clear_unwanted_pxe(port)

        for port in ports:
            _save(port, node.uuid)


def _bios_names_by_mac(inventory: dict) -> dict[str, str]:
    """Map each inventory interface's MAC (lower case) to its name."""
    return {
        i["mac_address"].lower(): i["name"]
        for i in inventory.get("interfaces") or []
        if i.get("mac_address") and i.get("name")
    }


def _set_bios_name(port: Any, bios_name: str | None, node_name: str):
    """Set the port's extra.bios_name, and its name when the BIOS name is known."""
    if port.extra.get("bios_name") != bios_name:
        LOG.info(
            "Port %(mac)s updating bios_name from %(old)s to %(new)s",
            {"mac": port.address, "old": port.extra.get("bios_name"), "new": bios_name},
        )
        extra = dict(port.extra)
        if bios_name:
            extra["bios_name"] = bios_name
        else:
            extra.pop("bios_name", None)
        port.extra = extra

    if bios_name:
        name = f"{node_name}:{bios_name}"
        if port.name != name:
            LOG.info(
                "Port %s changing name from %s to %s", port.address, port.name, name
            )
            port.name = name


def _clear_unwanted_pxe(port: Any):
    """Clear the PXE flag on a port that has never been connected."""
    if port.pxe_enabled and not port.physical_network:
        LOG.info("Clearing port %s PXE flag.", port.address)
        port.pxe_enabled = False


def _lldp_connections(task, plugin_data: dict) -> list[InspectedPort]:
    """Return the node's interfaces that LLDP shows connected to a known switch.

    ``plugin_data`` has the LLDP neighbour of each interface, keyed by the
    interface name, and every interface's MAC:

        "parsed_lldp": {
          "NIC.Slot.1-1-1": {
            "switch_chassis_id": "f4:5b:b4:78:fa:25",
            "switch_port_id": "Ethernet1/1"
          }
        },
        "all_interfaces": {
          "NIC.Slot.1-1-1": {"name": "NIC.Slot.1-1-1",
                             "mac_address": "6C:92:CF:83:7E:40", ...}
        }

    ``parsed_lldp`` can also have entries that are not node interfaces, such
    as the BMC ("iDRAC.Embedded.1"); those are ignored, as are entries with
    no usable chassis ID or port.

    :raises: HardwareInspectionFailure if any interface's switch is unknown,
        so that inspection fails, and the operator sees why in the node's
        last_error, rather than the port silently losing its connection.
    """
    parsed_lldp = plugin_data.get("parsed_lldp") or {}
    if not parsed_lldp:
        return []

    node_uuid = task.node.uuid
    interface_macs = {
        i["name"]: i["mac_address"].lower()
        for i in (plugin_data.get("all_interfaces") or {}).values()
    }
    switch_names = _switch_names_by_chassis_mac(task.context)

    found = []
    unknown = []
    for name, lldp in parsed_lldp.items():
        mac = interface_macs.get(name)
        if not mac:
            LOG.debug(
                "Node %s: ignoring LLDP data for %s, which is not a node interface",
                node_uuid,
                name,
            )
            continue

        chassis_id = _mac_or_none(lldp.get("switch_chassis_id"))
        port_id = lldp.get("switch_port_id")
        if not chassis_id or not port_id:
            LOG.debug(
                "Node %s interface %s: unusable LLDP data %s", node_uuid, name, lldp
            )
            continue

        switch_name = switch_names.get(chassis_id)
        if not switch_name and lldp.get("switch_system_name"):
            switch_name = _normalise_switch_name(lldp["switch_system_name"])
        if not switch_name:
            unknown.append(f"{name} (chassis {chassis_id}, port {port_id})")
            continue

        found.append(
            InspectedPort(
                name=name,
                mac_address=mac,
                switch_system_name=switch_name,
                switch_chassis_id=chassis_id,
                switch_port_id=str(port_id),
            )
        )

    if unknown:
        raise exception.HardwareInspectionFailure(
            error=(
                f"LLDP shows interface(s) connected to unknown switches: "
                f"{', '.join(unknown)}. No {SWITCH_DRIVER} node has that "
                f"extra.chassis_mac_address: enrol and inspect the switch, and "
                f"check that it sends 'lldp chassis-id switch'. Ports were not "
                f"updated."
            )
        )
    return found


def _switch_names_by_chassis_mac(context) -> dict[str, str]:
    """Map each switch's chassis MAC to its fully qualified name.

    Switches are baremetal nodes using the cisco_nxos driver, with their
    chassis MAC in ``extra.chassis_mac_address``. Ironic cannot filter on
    extra, so list the switch nodes and build the map.
    """
    switch_nodes = objects.Node.list(context, filters={"driver": SWITCH_DRIVER})

    found = {}
    for switch_node in switch_nodes:
        mac = _mac_or_none((switch_node.extra or {}).get("chassis_mac_address"))
        if mac and switch_node.name:
            found[mac] = _normalise_switch_name(switch_node.name)
    return found


def _mac_or_none(value) -> str | None:
    """Return a MAC in the ``aa:bb:cc:dd:ee:ff`` form, or None if it is not one."""
    if not isinstance(value, str):
        return None
    try:
        return normalize_mac(value)
    except ValueError:
        return None


def _normalise_switch_name(name: str) -> str:
    suffix = ".rackspace.net"
    name = str(name).lower()
    return name if name.endswith(suffix) else name + suffix


def _set_connections(task, ports: list, connections: list[InspectedPort]):
    """Set every port's switch connection and the node's switch traits."""
    node_uuid = task.node.uuid
    connections_by_mac = {c.mac_address: c for c in connections}

    vlan_groups = ironic_understack.utils.vlan_group_name_convention.vlan_group_names(
        connections,
        CONF.ironic_understack.switch_name_vlan_group_mapping,
    )
    LOG.debug(
        "Node=%(node)s vlan_groups=%(groups)s",
        {"node": node_uuid, "groups": vlan_groups},
    )

    pxe_switch_names = _pxe_switch_names(vlan_groups)
    LOG.debug(
        "Node=%(node)s pxe_switch_names=%(switches)s",
        {"node": node_uuid, "switches": sorted(pxe_switch_names)},
    )

    for port in ports:
        connection = connections_by_mac.get(port.address.lower())
        if connection:
            vlan_group = vlan_groups.get(connection.switch_system_name)
            pxe_enabled = connection.switch_system_name in pxe_switch_names
            LOG.info(
                "Port=%(uuid)s Node=%(node)s is connected %(lldp)s, "
                "%(vlan_group)s pxe_enabled=%(pxe_enabled)s",
                {
                    "uuid": port.uuid,
                    "node": node_uuid,
                    "lldp": connection,
                    "vlan_group": vlan_group,
                    "pxe_enabled": pxe_enabled,
                },
            )
            _set_port_connection(port, connection, vlan_group, pxe_enabled)
        else:
            LOG.info(
                "Port=%(uuid)s Node=%(node)s has no LLDP connection",
                {"uuid": port.uuid, "node": node_uuid},
            )
            _clear_port_connection(port)

    _set_node_traits(task, {x for x in vlan_groups.values() if x})


def _set_port_connection(
    port: Any,
    connection: InspectedPort,
    vlan_group: str | None,
    pxe_enabled: bool,
):
    category = vlan_group.split("-")[-1] if vlan_group else None
    physical_network = vlan_group
    if physical_network and not physical_network.endswith(REALIZED_PHYSNET_SUFFIXES):
        physical_network = None

    if port.local_link_connection != connection.local_link_connection:
        LOG.debug(
            "Port %s local_link_connection %s => %s",
            port.uuid,
            port.local_link_connection,
            connection.local_link_connection,
        )
        port.local_link_connection = connection.local_link_connection

    if port.physical_network != physical_network:
        LOG.debug(
            "Port %s physical_network %s => %s",
            port.uuid,
            port.physical_network,
            physical_network,
        )
        port.physical_network = physical_network

    if port.category != category:
        port.category = category

    if port.pxe_enabled != pxe_enabled:
        LOG.debug(
            "Port %s pxe_enabled %s => %s", port.uuid, port.pxe_enabled, pxe_enabled
        )
        port.pxe_enabled = pxe_enabled


def _clear_port_connection(port: Any):
    if port.local_link_connection:
        port.local_link_connection = {}
    if port.physical_network is not None:
        port.physical_network = None
    if port.category is not None:
        port.category = None
    if port.pxe_enabled:
        port.pxe_enabled = False


def _save(port: Any, node_uuid: str):
    if not port.obj_what_changed():
        return
    try:
        port.save()
    except exception.IronicException as e:
        LOG.warning(
            "Failed to update port %(uuid)s for node %(node)s. Error: %(error)s",
            {"uuid": port.uuid, "node": node_uuid, "error": e},
        )


def _pxe_switch_names(vlan_groups: dict[str, str | None]) -> set[str]:
    network_groups: dict[str, list[str]] = {}

    for switch_name, vlan_group in vlan_groups.items():
        if vlan_group and vlan_group.endswith("-network"):
            network_groups.setdefault(vlan_group, []).append(switch_name)

    return {
        _natural_sorted_switch_names(switch_names)[0]
        for switch_names in network_groups.values()
        if switch_names
    }


def _natural_sorted_switch_names(switch_names: list[str]) -> list[str]:
    return sorted(switch_names, key=_natural_sort_key)


def _natural_sort_key(value: str) -> list[int | str]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", value)]


def _set_node_traits(task, vlan_groups: set[str]):
    """Add or remove the node's CUSTOM_*_SWITCH traits.

    We manage a trait for each type of VLAN Group that can be connected to a
    node. For example, a connection to a VLAN Group whose name ends in
    "-storage" results in the trait "CUSTOM_STORAGE_SWITCH".

    Pre-existing CUSTOM_*_SWITCH traits are removed if the node no longer has
    the matching connections. Other traits are left alone.
    """
    node = task.node
    existing_traits = set(node.traits.get_trait_names())
    vlan_group_traits = {_trait_name(x) for x in vlan_groups if x}
    irrelevant_existing_traits = {x for x in existing_traits if not _is_our_trait(x)}
    required_traits = irrelevant_existing_traits.union(vlan_group_traits)

    if existing_traits == required_traits:
        LOG.debug(
            "Node %s traits %s are all present and correct",
            node.uuid,
            vlan_group_traits,
        )
    else:
        LOG.info(
            "Updating traits for node %s from %s to %s",
            node.uuid,
            existing_traits,
            required_traits,
        )
        objects.TraitList.create(task.context, task.node.id, required_traits)
        node.save()


def _trait_name(vlan_group_name: str) -> str:
    suffix = vlan_group_name.upper().split("-")[-1]
    return f"CUSTOM_{suffix}_SWITCH"


def _is_our_trait(name: str) -> bool:
    return bool(re.match(r"^CUSTOM_[A-Z0-9]+_SWITCH$", name))
