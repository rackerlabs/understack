from typing import ClassVar

from ironic import objects
from ironic.common import exception
from ironic.drivers.modules.inspector.hooks import base
from oslo_log import log as logging

from ironic_understack.utils.ironic_wrapper import ironic_ports_for_node
from ironic_understack.utils.switch_name import normalise_switch_name

LOG = logging.getLogger(__name__)

# Drivers of the switch nodes searched for a server's LLDP chassis ID.
SWITCH_DRIVERS = ("cisco_nxos",)

# The switch node property holding its chassis MAC, set by an inspection
# rule from the inventory's chassis.mac_address.
CHASSIS_MAC_PROPERTY = "chassis_mac"


class InspectHookLldpSwitchName(base.InspectionHook):
    """Name the switch at the other end of each port from its LLDP chassis ID.

    Redfish LLDP data (from the iDRAC or the BMC) has the switch's chassis
    ID and port ID but not its system name. This hook looks each chassis ID
    up against the switch nodes' ``properties['chassis_mac']`` (recorded by
    an inspection rule when the switch is inspected) and names the switch
    after its node (which the node_name hook names after the switch's
    hostname), with ``[ironic_understack] switch_name_suffix`` appended.

    A ``switch_system_name`` already in the LLDP data (the standard Redfish
    ``LLDPReceive`` can carry one) is used as it is, with the suffix, and
    no lookup is done for it; the switch nodes are only read when some
    interface needs one.

    For every interface in ``plugin_data['parsed_lldp']`` whose switch is
    named:

    - ``switch_system_name`` is set to the switch name, so it is stored
      with the inspection data;
    - the baremetal port with the interface's MAC gets a
      ``local_link_connection`` of ``port_id``, ``switch_id`` (the chassis
      ID, lower-cased) and ``switch_info`` (the switch name).

    Ports whose switch is not found, or that have no LLDP data, are left
    as they are. Physical network, PXE and traits are not touched.

    The switch nodes are read at most once per inspection, in one query
    per switch driver.
    """

    # "ports" creates the baremetal ports this hook updates.
    dependencies: ClassVar[list[str]] = ["ports"]

    def __call__(self, task, inventory, plugin_data):
        node = task.node
        parsed_lldp = plugin_data.get("parsed_lldp") or {}
        if not parsed_lldp:
            LOG.info("[node:%s] No LLDP data, no switches to name", node.uuid)
            return

        switches: dict[str, str] | None = None
        macs = {
            i["name"]: str(i["mac_address"]).lower()
            for i in inventory.get("interfaces") or []
            if i.get("name") and i.get("mac_address")
        }

        connections: dict[str, dict[str, str]] = {}
        for iface, lldp in parsed_lldp.items():
            chassis_id = str(lldp.get("switch_chassis_id") or "").lower()
            port_id = lldp.get("switch_port_id")
            if not chassis_id or not port_id:
                LOG.warning(
                    "[node:%s] Interface %s LLDP has no chassis or port ID: %s",
                    node.uuid,
                    iface,
                    lldp,
                )
                continue

            switch_name = lldp.get("switch_system_name")
            if not switch_name:
                if switches is None:
                    switches = switch_names_by_mac(task.context)
                switch_name = switches.get(chassis_id)
            if not switch_name:
                LOG.warning(
                    "[node:%s] Interface %s: no %s switch node has %s %s",
                    node.uuid,
                    iface,
                    "/".join(SWITCH_DRIVERS),
                    CHASSIS_MAC_PROPERTY,
                    chassis_id,
                )
                continue

            switch_info = normalise_switch_name(switch_name)
            lldp["switch_system_name"] = switch_info

            mac = macs.get(iface)
            if not mac:
                LOG.warning(
                    "[node:%s] Interface %s has LLDP data but no MAC in the inventory",
                    node.uuid,
                    iface,
                )
                continue
            connections[mac] = {
                "port_id": str(port_id),
                "switch_id": chassis_id,
                "switch_info": switch_info,
            }

        for port in ironic_ports_for_node(task.context, node.id):
            llc = connections.get(str(port.address).lower())
            if llc is not None:
                _set_local_link_connection(port, node.uuid, llc)


def switch_names_by_mac(context) -> dict[str, str]:
    """Return each switch node's name keyed by its lower-cased switch MAC.

    A MAC claimed by more than one node is left out, since the switch
    cannot be told apart; nodes with no name or MAC are skipped.
    """
    found: dict[str, str] = {}
    duplicates: set[str] = set()
    for driver in SWITCH_DRIVERS:
        nodes = objects.Node.list(
            context,
            filters={"driver": driver},
            fields=["uuid", "name", "properties"],
        )
        for switch in nodes:
            mac = (switch.properties or {}).get(CHASSIS_MAC_PROPERTY)
            if not mac or not switch.name:
                continue
            mac = str(mac).lower()
            if mac in found and found[mac] != switch.name:
                duplicates.add(mac)
            found[mac] = switch.name

    for mac in duplicates:
        LOG.error(
            "More than one switch node has %s %s; not naming it",
            CHASSIS_MAC_PROPERTY,
            mac,
        )
        del found[mac]
    return found


def _set_local_link_connection(port, node_uuid: str, llc: dict[str, str]) -> None:
    if port.local_link_connection == llc:
        return

    LOG.info(
        "[node:%s] Port %s local_link_connection %s => %s",
        node_uuid,
        port.uuid,
        port.local_link_connection,
        llc,
    )
    port.local_link_connection = llc
    try:
        port.save()
    except exception.IronicException as e:
        LOG.warning("[node:%s] Failed to update port %s: %s", node_uuid, port.uuid, e)
