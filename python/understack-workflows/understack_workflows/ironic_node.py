import logging
from collections.abc import Sequence
from dataclasses import dataclass

import ironicclient.common.apiclient.exceptions
from ironicclient.common.utils import args_array_to_patch
from ironicclient.v1.node import Node

from understack_workflows.bmc import Bmc
from understack_workflows.ironic.client import IronicClient

FIRMWARE_UPDATE_TRAIT_PREFIX = "CUSTOM_FIRMWARE_UPDATE_"

STEADY_STATE_BOOT_INTERFACE = "http-ipxe"

_VIRTUAL_MEDIA_BOOT_INTERFACE = {
    "idrac": "idrac-redfish-virtual-media",
    "redfish": "redfish-virtual-media",
    "ilo": "ilo-virtual-media",
    "ilo5": "ilo-virtual-media",
    "fake-hardware": "fake",
}

# When performing a "clean" or "provide" operation, how long do we wait for
# Ironic to move the node its final state:
NODE_STATE_TIMEOUT_SECS = 90 * 60


@dataclass
class NodeInterface:
    name: str
    mac_address: str
    speed_mbps: int


logger = logging.getLogger(__name__)

# Substrings of patch/update paths whose values must never be logged.
_SENSITIVE_PATH_FRAGMENTS = ("password", "secret", "token")
_REDACTED = "***REDACTED***"


def _is_sensitive(path: str) -> bool:
    path = path.lower()
    return any(fragment in path for fragment in _SENSITIVE_PATH_FRAGMENTS)


def _redact_patches(patches: Sequence[dict]) -> list[dict]:
    """Return a copy of JSON-patch operations with sensitive values redacted."""
    redacted = []
    for patch_op in patches:
        if isinstance(patch_op, dict) and _is_sensitive(str(patch_op.get("path", ""))):
            redacted.append({**patch_op, "value": _REDACTED})
        else:
            redacted.append(patch_op)
    return redacted


def _redact_updates(updates: Sequence[str]) -> list[str]:
    """Return a copy of "path=value" update strings with sensitive values redacted."""
    redacted = []
    for update in updates:
        path, sep, _ = str(update).partition("=")
        if sep and _is_sensitive(path):
            redacted.append(f"{path}={_REDACTED}")
        else:
            redacted.append(update)
    return redacted


@dataclass
class NodeAttributes:
    bmc: Bmc
    name: str
    manufacturer: str
    external_cmdb_id: int | str | None


def find_or_create(attrs: NodeAttributes) -> Node:
    """Find or create ironic baremetal node by name."""
    client = IronicClient()

    try:
        node = client.get_node(attrs.name)
        logger.debug(
            "Baremetal node %s already exists with name %s in provision_state %s",
            node.uuid,
            attrs.name,
            node.provision_state,
        )

        if node.maintenance:
            logger.debug(
                "Node %s is in maintenance_mode with reason %s",
                node.uuid,
                node.maintenance_reason,
            )
        else:
            logger.debug("Node %s is not in maintenance mode", node.uuid)

    except ironicclient.common.apiclient.exceptions.NotFound:
        logger.debug(
            "Baremetal Node with name %s not found in Ironic, creating.", attrs.name
        )
        node = _create_ironic_node(client, attrs)

    return node


def make_manageable(node: Node) -> None:
    """Transition an enrolled or failed node to manageable if needed."""
    if node.provision_state != "manageable":
        transition(node, target_state="manage", expected_state="manageable")


def update_ironic_node(node: Node, attrs: NodeAttributes):
    driver, inspect_interface = _driver_for(attrs.manufacturer)
    updates = [
        f"name={attrs.name}",
        f"driver={driver}",
        f"driver_info/redfish_address={attrs.bmc.url()}",
        "driver_info/redfish_verify_ca=false",
        f"driver_info/redfish_username={attrs.bmc.username}",
        f"driver_info/redfish_password={attrs.bmc.password}",
        f"boot_interface={STEADY_STATE_BOOT_INTERFACE}",
        f"inspect_interface={inspect_interface}",
    ]

    if attrs.external_cmdb_id:
        updates.append(f"extra/external_cmdb_id={attrs.external_cmdb_id}")

    patches = args_array_to_patch("add", updates)
    logger.info(
        "Updating Ironic node %s patches=%s",
        node.uuid,
        _redact_patches(patches),
    )

    IronicClient().update_node(node.uuid, patches)
    logger.debug("Ironic node %s Updated.", node.uuid)


def _create_ironic_node(client: IronicClient, attrs: NodeAttributes) -> Node:
    driver, inspect_interface = _driver_for(attrs.manufacturer)
    node_data = {
        "name": attrs.name,
        "driver": driver,
        "driver_info": {
            "redfish_address": attrs.bmc.url(),
            "redfish_verify_ca": False,
            "redfish_username": attrs.bmc.username,
            "redfish_password": attrs.bmc.password,
        },
        "boot_interface": STEADY_STATE_BOOT_INTERFACE,
        "deploy_interface": "direct",
        "inspect_interface": inspect_interface,
    }
    if attrs.external_cmdb_id:
        node_data["extra"] = {"external_cmdb_id": attrs.external_cmdb_id}

    if driver == "fake-hardware":
        node_data["resource_class"] = "fakehw"

    return client.create_node(node_data)


def _driver_for(manufacturer: str) -> tuple[str, str]:
    """Answer the (driver, inspect_interface) for this server."""
    if manufacturer.startswith("Dell"):
        return ("idrac", "idrac-redfish")
    else:
        return ("redfish", "redfish")


def virtual_media_boot_interface_for(driver: str) -> str:
    """Return the virtual-media boot_interface name for this driver."""
    try:
        return _VIRTUAL_MEDIA_BOOT_INTERFACE[driver]
    except KeyError as exc:
        raise ValueError(
            f"No virtual-media boot_interface configured for driver {driver!r}"
        ) from exc


def transition(
    node: Node,
    target_state: str,
    expected_state: str | None = None,
    clean_steps: list[dict] | None = None,
    runbook: str | None = None,
    disable_ramdisk: bool | None = None,
) -> None:
    client = IronicClient()

    logger.info("%s requesting provision state %s", node.uuid, target_state)
    client.set_node_provision_state(
        node.uuid,
        target_state,
        clean_steps=clean_steps,
        runbook=runbook,
        disable_ramdisk=disable_ramdisk,
    )
    if expected_state:
        logger.info(
            "Waiting for node %s to enter provision state %s",
            node.uuid,
            expected_state,
        )
        client.wait_for_node_provision_state(
            node.uuid, expected_state, timeout=NODE_STATE_TIMEOUT_SECS
        )


def patch(node: Node, updates: Sequence[str]) -> None:
    if not updates:
        return
    logger.info("%s updating node %s", node.uuid, _redact_updates(updates))
    IronicClient().update_node(node.uuid, args_array_to_patch("add", list(updates)))


def set_maintenance(node: Node, reason: str) -> None:
    IronicClient().client.node.set_maintenance(node.uuid, True, maint_reason=reason)


def clear_maintenance(node: Node) -> None:
    IronicClient().client.node.set_maintenance(node.uuid, False)


def set_target_raid_config(node: Node, raid_config: dict) -> None:
    IronicClient().set_node_target_raid_config(node.uuid, raid_config)


def inspect_out_of_band(node: Node):
    intf_reset = args_array_to_patch("remove", ["inspect_interface"])
    logger.info("[node:%s] Resetting to redfish interface", node.uuid)
    IronicClient().update_node(node.uuid, intf_reset)
    logger.info("[node:%s] Performing out-of-band inspection", node.uuid)
    transition(node, target_state="inspect", expected_state="manageable")


def get_node_inventory(node: Node) -> dict:
    """Return the raw inventory dict populated by OOB inspection."""
    return IronicClient().get_node_inventory(node.uuid)


def power_on_parked(node: Node) -> bool:
    """Power on the node through Ironic, booting once into BIOS setup.

    The NICs only bring their links up, and so only learn LLDP neighbours,
    while the server is powered. Parking it in BIOS setup stops it booting an
    old OS from disk or network-booting something else while we wait.

    This goes through Ironic, not the BMC: Ironic's power sync (with
    force_power_state_during_sync, the default) would otherwise switch the
    server back off to match the power state it has recorded.

    Returns whether the node was powered on (False if it already was on).
    """
    client = IronicClient().client
    current = refresh(node, fields=["power_state"])
    if current.power_state == "power on":
        return False
    logger.info("[node:%s] Powering on into BIOS setup to bring up LLDP", node.uuid)
    client.node.set_boot_device(node.uuid, "bios", persistent=False)
    client.node.set_power_state(node.uuid, "on")
    return True


def lldp_connected_interface_names(inventory: dict) -> list[str]:
    """Names of the inventory interfaces that have an LLDP switch neighbour.

    Takes the inventory data that redfish inspection stored. Entries in
    parsed_lldp that are not node interfaces, such as the BMC's own port
    (iDRAC.Embedded.1), are not counted.
    """
    interfaces = [
        NodeInterface(
            name=iface["name"],
            mac_address=iface["mac_address"],
            speed_mbps=iface.get("speed_mbps", 0),
        )
        for iface in inventory.get("inventory", {}).get("interfaces", [])
    ]
    parsed_lldp = inventory.get("plugin_data", {}).get("parsed_lldp") or {}
    return [i.name for i in get_lldp_connected_interfaces(interfaces, parsed_lldp)]


def get_node_interfaces(node: Node) -> list[NodeInterface]:
    """Return interfaces from the inventory populated by OOB inspection."""
    inventory_data = get_node_inventory(node)
    interfaces_raw = inventory_data.get("inventory", {}).get("interfaces", [])
    return [
        NodeInterface(
            name=iface["name"],
            mac_address=iface["mac_address"],
            speed_mbps=iface.get("speed_mbps", 0),
        )
        for iface in interfaces_raw
    ]


def list_node_ports(node: Node) -> list:
    """Return ironic ports for this node."""
    return list(IronicClient().list_ports(node.uuid))


def pxe_enabled_bios_name(node: Node) -> str | None:
    """BIOS-reported name of port currently flagged pxe_enabled.

    We don't count a port whose physical_network has the placeholder "enrol"
    value.

    extra.bios_name is populated by the port-bios-name inspection hook during
    out-of-band redfish inspection.

    pxe_enabled is populated by the port-enroll-config hook during agent
    inspection.
    """
    for port in list_node_ports(node):
        if (
            port.pxe_enabled
            and port.extra.get("bios_name")
            and port.physical_network != "enrol"
        ):
            return port.extra["bios_name"]


def get_lldp_connected_interfaces(
    interfaces: list[NodeInterface], parsed_lldp: dict
) -> list[NodeInterface]:
    """Return interfaces that have a confirmed LLDP switch connection.

    An interface is considered connected when it appears in ``parsed_lldp``
    with a ``switch_port_id`` that is not ``"Not Available"``.
    """
    return [
        iface
        for iface in interfaces
        if parsed_lldp.get(iface.name, {}).get("switch_port_id")
        not in (None, "Not Available")
    ]


def inspect(node: Node, inspect_interface: str = "agent"):
    """Set the node inspect interface, inspect and wait for success.

    We raise an error if anything failed.  If we return then the everything has
    succeeded and the node has returned to the manageable state.
    """
    refreshed_node = refresh(node, fields=["inspect_interface"])
    if refreshed_node.inspect_interface != inspect_interface:
        patch(node, [f"inspect_interface={inspect_interface}"])

    transition(node, target_state="inspect", expected_state="manageable")


def run_post_inspection_runbook(node: Node, name_or_id: str) -> None:
    """Run a selected runbook while the inspected node is manageable.

    Require at least one matching runbook trait before starting cleaning.
    Let the runbook determine whether cleaning needs an agent ramdisk.
    """
    client = IronicClient()
    runbook = client.get_runbook(name_or_id)
    traits = client.get_node_traits(node.uuid)
    runbook_traits = getattr(runbook, "traits", None)
    if runbook_traits is None:
        raise ValueError(
            f"[node:{node.uuid}] Runbook {name_or_id!r} has no traits metadata; "
            "Ironic API 1.112 or newer is required"
        )
    if not set(traits).intersection(runbook_traits):
        raise ValueError(
            f"[node:{node.uuid}] Runbook {name_or_id!r} requires at least one "
            f"matching node trait from {sorted(runbook_traits)}"
        )
    logger.info("[node:%s] Running post-inspection runbook %s", node.uuid, name_or_id)
    transition(
        node,
        target_state="clean",
        expected_state="manageable",
        runbook=runbook.uuid,
    )


def apply_firmware_updates(node: Node) -> None:
    client = IronicClient()
    traits = client.get_node_traits(node.uuid)
    update_traits = sorted(
        (trait for trait in traits if trait.startswith(FIRMWARE_UPDATE_TRAIT_PREFIX)),
        key=firmware_trait_sort_key,
    )
    if not update_traits:
        logger.info("%s No firmware update traits found", node.uuid)
        return

    for trait in update_traits:
        runbook = client.get_runbook(trait)
        logger.info("%s Running firmware update trait %s", node.uuid, trait)
        transition(
            node,
            "clean",
            expected_state="manageable",
            runbook=runbook.uuid,
        )


def firmware_trait_sort_key(trait: str) -> tuple[int, str]:
    parts = trait.split("_")
    order = parts[3] if len(parts) > 3 else ""
    if order.isdigit():
        return (int(order), trait)
    return (10**9, trait)


def refresh(node: Node, fields: list[str] | None = None) -> Node:
    return IronicClient().get_node(node.uuid, fields=fields)
