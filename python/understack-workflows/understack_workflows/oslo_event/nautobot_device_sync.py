"""Nautobot device synchronization from Ironic.

This module provides a simple, robust sync function that:
1. Takes just a node_uuid
2. Fetches current state from Ironic (node API + inventory API)
3. Syncs everything to Nautobot (create or update)

Can be called from any event handler - provision, inspect, CRUD, etc.
"""

import logging
import re
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from typing import cast
from uuid import UUID

import requests
import tenacity
from ironicclient.common.apiclient import exceptions as ironic_exceptions
from openstack.connection import Connection
from pynautobot import RequestError
from pynautobot.core.api import Api as Nautobot
from pynautobot.core.response import Record

from understack_workflows.ironic.client import IronicClient
from understack_workflows.ironic.provision_state_mapper import ProvisionStateMapper
from understack_workflows.oslo_event.nautobot_device_interface_sync import (
    sync_interfaces_from_data,
)

logger = logging.getLogger(__name__)

EXIT_STATUS_SUCCESS = 0
EXIT_STATUS_FAILURE = 1

# Retry configuration for transient failures
RETRY_ATTEMPTS = 5
RETRY_WAIT_MIN = 2
RETRY_WAIT_MAX = 30


class InvalidRackPositionError(ValueError):
    """Raised when an explicit rack position cannot be applied safely."""


# Drivers of switch nodes. A switch's Nautobot device, its interfaces and
# their cables are owned elsewhere; the sync only fills in what the switch
# reports about itself (see _sync_switch_to_nautobot).
SWITCH_DRIVERS = ("cisco_nxos",)


def _is_switch(node) -> bool:
    """Check if node is a network switch."""
    return getattr(node, "driver", None) in SWITCH_DRIVERS


def _is_network_appliance(node) -> bool:
    """Check if node is a network appliance (non-server hardware).

    Network appliances (firewalls, load balancers, network security devices)
    have specialized drivers and require different handling than servers:
    - No hardware inventory (no inspection process for network devices)
    - Manufacturer/model come from node properties, not inventory
    - Device role determined by device type (firewall, load balancer, etc.)

    Currently supported drivers:
    - panos: Palo Alto firewalls

    Future drivers may include:
    - f5: F5 load balancers
    - netdev: Generic network devices
    """
    driver = getattr(node, "driver", None)
    # List of network appliance drivers (non-servers without hardware inventory)
    # Example expansion: return driver in ("panos", "f5", "netdev")
    return driver in ("panos",)


def _determine_device_role(node) -> str:
    """Determine Nautobot device role from node properties.

    For servers: role is 'server'
    For netdev appliances: infer from model or resource_class
    - PA-* models → 'firewall'
    - F5-* models → 'load balancer' (future)
    - rubrik-* resource_class → 'backup appliance' (future)
    Default to 'firewall' for netdev if can't determine
    """
    if not _is_network_appliance(node):
        return "server"

    # Try to determine from properties.model
    props = node.properties or {}
    model = props.get("model", "")

    if model.startswith("PA-"):
        return "firewall"
    elif model.startswith("F5-"):
        return "load balancer"

    # Try from resource_class as fallback
    rc = getattr(node, "resource_class", "")
    if rc.startswith("pa"):
        return "firewall"
    elif rc.startswith("f5"):
        return "load balancer"
    elif "rubrik" in rc.lower():
        return "backup appliance"

    # Default for netdev
    logger.warning(
        (
            "Could not determine role for netdev node %s (model=%s, rc=%s), "
            "defaulting to 'firewall'"
        ),
        getattr(node, "uuid", "unknown"),
        model,
        rc,
    )
    return "firewall"


def _is_retryable_error(exc: BaseException) -> bool:
    """Determine if an exception is retryable.

    Retries on:
    - Connection errors (network issues, DNS failures)
    - 503 Service Unavailable (Nautobot temporarily down)
    - 502 Bad Gateway (proxy/load balancer issues)
    - 504 Gateway Timeout
    """
    if isinstance(exc, requests.exceptions.ConnectionError):
        return True
    if isinstance(exc, RequestError):
        status_code = getattr(exc.req, "status_code", None)
        return status_code in (502, 503, 504)
    return False


@tenacity.retry(
    retry=tenacity.retry_if_exception(_is_retryable_error),
    wait=tenacity.wait_random_exponential(
        multiplier=1, min=RETRY_WAIT_MIN, max=RETRY_WAIT_MAX
    ),
    stop=tenacity.stop_after_attempt(RETRY_ATTEMPTS),
    before_sleep=tenacity.before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def get_location_for_region(nautobot_client: Nautobot, region: str) -> Record:
    """Resolve an OpenStack region name to its Nautobot Location.

    A deployment manages a single OpenStack region, which maps to a single
    Nautobot Location (the location name matches the region name). Resolving
    it once, up front, lets location-scoped Nautobot lookups be scoped to
    this Location.

    Args:
        nautobot_client: Nautobot API client
        region: OpenStack region name

    Transient Nautobot failures (503, connection errors) are retried with
    exponential backoff, matching the other Nautobot calls in this module; a
    non-retryable ``ValueError`` (bad or ambiguous region) is raised
    immediately.

    Returns:
        The Nautobot Location record for the region.

    Raises:
        ValueError: if the region does not resolve to exactly one Location.
    """
    location = nautobot_client.dcim.locations.get(name=region)
    if not location or isinstance(location, list):
        raise ValueError(
            f"OpenStack region {region!r} did not resolve to a single Nautobot location"
        )
    return location


@dataclass
class DeviceInfo:
    """Complete device information synced to Nautobot.

    Populated from Ironic node API and inventory API.
    """

    uuid: str

    # Identity
    name: str | None = None
    serial_number: str | None = None

    # Hardware
    manufacturer: str | None = None
    model: str | None = None
    # Matched against the Nautobot device type's part number (switches)
    part_number: str | None = None

    # Specs (from properties)
    memory_mb: int | None = None
    cpus: int | None = None
    cpu_arch: str | None = None
    local_gb: int | None = None

    # Classification
    traits: list[str] = field(default_factory=list)

    # Location
    location_id: str | None = None
    rack_id: str | None = None
    position: int | None = None
    face: str | None = None

    # Status
    status: str | None = None

    # Role
    role: str = "server"

    tenant_id: str | None = None

    # Custom fields for Nautobot
    custom_fields: dict[str, str] = field(default_factory=dict)

    # External CMDB identifier (from Ironic node extra)
    external_cmdb_id: str | None = None


def _normalise_manufacturer(name: str) -> str:
    """Return a standard name for Manufacturer."""
    if "DELL" in name.upper():
        return "Dell"
    elif "HP" in name.upper():
        return "HPE"
    elif "PALO ALTO" in name.upper():
        return "Palo Alto"
    raise ValueError(f"Manufacturer {name} not supported")


def _populate_from_node(device_info: DeviceInfo, node) -> None:
    """Populate device info from Ironic node object."""
    props = node.properties or {}

    # Hardware specs (servers only - netdev appliances have empty properties)
    if props.get("memory_mb"):
        device_info.memory_mb = int(props["memory_mb"])
    if props.get("cpus"):
        device_info.cpus = int(props["cpus"])
    device_info.cpu_arch = props.get("cpu_arch")
    if props.get("local_gb"):
        device_info.local_gb = int(props["local_gb"])

    # Traits
    if hasattr(node, "traits") and node.traits:
        device_info.traits = list(node.traits)

    # Device role - determine from driver and properties
    device_info.role = _determine_device_role(node)

    # Provision state -> Nautobot status
    device_info.status = ProvisionStateMapper.translate_to_nautobot(
        node.provision_state
    )

    lessee = node.lessee
    # Convert lessee to string UUID if present
    if lessee:
        try:
            device_info.tenant_id = (
                str(UUID(lessee)) if isinstance(lessee, str) else str(lessee)
            )
        except (ValueError, TypeError) as e:
            logger.warning("Invalid lessee UUID %s: %s", lessee, e)

    # External CMDB ID from node extra field
    extra = node.extra or {}
    external_cmdb_id = extra.get("external_cmdb_id")
    device_info.external_cmdb_id = str(external_cmdb_id) if external_cmdb_id else None


def _populate_from_inventory(device_info: DeviceInfo, inventory: dict | None) -> None:
    """Populate device info from Ironic inventory."""
    if not inventory:
        return

    inv = inventory.get("inventory", {})
    system_vendor = inv.get("system_vendor", {})

    # Manufacturer from inventory
    vendor = system_vendor.get("manufacturer")
    if vendor:
        device_info.manufacturer = _normalise_manufacturer(vendor)

    # Model - extract base model name, strip SKU/extra info in parentheses
    # e.g., "PowerEdge R7615 (SKU=0AF7;ModelName=PowerEdge R7615)" -> "PowerEdge R7615"
    # Uses same regex as ironic_understack/inspect_hook_chassis_model.py
    product_name = system_vendor.get("product_name")
    if product_name and product_name != "System":
        device_info.model = re.sub(r" \(.*\)", "", str(product_name))

    if system_vendor.get("serial_number"):
        device_info.serial_number = system_vendor.get("serial_number")


def _populate_from_netdev_properties(device_info: DeviceInfo, node) -> None:
    """Populate device info from node properties for netdev appliances.

    Network appliances (firewalls, load balancers, etc.) are enrolled with
    manufacturer, model, and serial set in node properties and extra fields
    during enrollment. They do not currently have an inspection process.

    Future work: Build an inspect process for netdev devices that would fetch
    device info directly (e.g., via API or SSH) and populate these same fields,
    similar to how servers use Redfish inspection.
    """
    props = node.properties or {}
    extra = node.extra or {}

    # Manufacturer from properties.vendor
    vendor = props.get("vendor")
    if vendor:
        device_info.manufacturer = vendor
    else:
        # Infer from model if it starts with known prefix
        model = props.get("model", "")
        if model.startswith("PA-"):
            device_info.manufacturer = "Palo Alto"
            logger.debug(
                "[node:%s] Inferred manufacturer 'Palo Alto' from model '%s'",
                device_info.uuid,
                model,
            )
        else:
            logger.warning(
                (
                    "[node:%s] Could not determine manufacturer from properties "
                    "(vendor=%s, model=%s)"
                ),
                device_info.uuid,
                vendor,
                model,
            )

    # Model from properties
    if props.get("model"):
        device_info.model = props.get("model")

    # Serial from extra (netdev devices store it there during enrollment)
    if extra.get("serial"):
        device_info.serial_number = extra.get("serial")

    # HA mate serial for firewalls (informational only until proper HA design exists)
    if extra.get("mate_serial"):
        device_info.custom_fields["mate_serial"] = str(extra["mate_serial"])


def _populate_from_switch(device_info: DeviceInfo, inventory: dict | None) -> None:
    """Populate device info for a switch from its inventory.

    Only what the switch reports about itself: serial, chassis part number
    and chassis MAC. Everything else on its Nautobot device is left alone.
    """
    inv = (inventory or {}).get("inventory") or {}

    serial = (inv.get("system_vendor") or {}).get("serial_number")
    if serial:
        device_info.serial_number = serial

    for component in inv.get("components") or []:
        if component.get("name") == "Chassis" and component.get("product_id"):
            device_info.part_number = component["product_id"]
            break

    mac = (inv.get("chassis") or {}).get("mac_address")
    if mac:
        device_info.custom_fields["chassis_mac_address"] = str(mac).upper()


def _generate_device_name(device_info: DeviceInfo) -> None:
    """Generate device name from manufacturer and serial number."""
    if device_info.manufacturer and device_info.serial_number:
        device_info.name = f"{device_info.manufacturer}-{device_info.serial_number}"


def _set_location_from_extra(
    device_info: DeviceInfo,
    node,
    nautobot_client: Nautobot,
    location: Record,
) -> bool:
    """Determine device location from the node's ``extra`` field.

    Uses ``extra.rack`` (a Nautobot rack name) and ``extra.position`` (the
    rack unit the node occupies). Both must be present for this to take
    effect; when either is missing, or the rack cannot be resolved in
    Nautobot, this returns ``False`` so the caller falls back to deriving
    location from the connected switches.

    Rack names are only unique within a location, so the lookup is scoped to
    ``location`` (this deployment's region).

    Args:
        device_info: DeviceInfo to update with location, rack and position
        node: Ironic node object
        nautobot_client: Nautobot API client
        location: Nautobot Location used to scope the rack lookup

    Returns:
        True if rack, location and position were set from ``extra``.
    """
    extra = node.extra or {}
    rack_name = extra.get("rack")
    position = extra.get("position")

    # Both are required; otherwise fall back to switch-based lookup.
    if not rack_name or position is None:
        return False

    try:
        rack_position = int(position)
    except (TypeError, ValueError) as e:
        raise InvalidRackPositionError(
            f"extra.position {position!r} for node {device_info.uuid} "
            "must be an integer"
        ) from e

    try:
        # Scope by location: rack names are only unique within a location.
        try:
            rack = nautobot_client.dcim.racks.get(name=rack_name, location=location.id)
        except ValueError:
            # pynautobot's .get() raises when more than one rack matches.
            logger.warning(
                "extra.rack %s (location %s) for node %s matched multiple "
                "Nautobot racks, falling back to switch-based location",
                rack_name,
                location.name,
                device_info.uuid,
            )
            return False

        # pynautobot's typing allows .get() to return a list; treat that (and
        # an empty result) as "did not resolve to a single rack".
        if not rack or isinstance(rack, list):
            logger.warning(
                "extra.rack %s (location %s) for node %s did not resolve to a "
                "single Nautobot rack, falling back to switch-based location",
                rack_name,
                location.name,
                device_info.uuid,
            )
            return False

        rack_height = cast(int, rack.u_height)

        if not 1 <= rack_position <= rack_height:
            raise InvalidRackPositionError(
                f"extra.position {rack_position} for node {device_info.uuid} "
                f"is outside rack {rack_name!r} height 1..{rack_height}"
            )

        device_info.rack_id = rack.id
        device_info.location_id = _get_record_value(rack.location, "id")
        device_info.position = rack_position
        return True

    except InvalidRackPositionError:
        # Bad explicit placement is an operator error. Do not fall back and
        # silently move the device somewhere other than requested.
        raise
    except Exception as e:
        # Re-raise retryable errors (503, connection issues) to trigger retry
        if _is_retryable_error(e):
            raise
        logger.error(
            "Failed to set location from extra for node %s: %s", device_info.uuid, e
        )
        return False


def _set_location_from_switches(
    device_info: DeviceInfo,
    ports: list,
    nautobot_client: Nautobot,
) -> None:
    """Determine device location from connected switches.

    Args:
        device_info: DeviceInfo to update with location
        ports: Pre-fetched list of Ironic port objects
        nautobot_client: Nautobot API client
    """
    try:
        locations = set()

        for port in ports:
            llc = port.local_link_connection or {}
            switch_info = llc.get("switch_info")

            # Skip if switch_info is missing, empty, or placeholder "None" string
            if not switch_info or switch_info == "None":
                continue

            # Find switch in Nautobot by name
            device = nautobot_client.dcim.devices.get(name=switch_info)

            if (
                device
                and not isinstance(device, list)
                and device.location
                and device.rack
            ):
                locations.add((device.location.id, device.rack.id))

        if not locations:
            logger.warning("No switch locations found for node %s", device_info.uuid)
            return

        if len(locations) > 1:
            logger.warning(
                "Node %s connected to switches in multiple racks: %s",
                device_info.uuid,
                locations,
            )

        # Use first location found
        location_id, rack_id = next(iter(locations))
        device_info.location_id = location_id
        device_info.rack_id = rack_id

    except Exception as e:
        # Re-raise retryable errors (503, connection issues) to trigger retry
        if _is_retryable_error(e):
            raise
        logger.error(
            "Failed to determine location for node %s: %s", device_info.uuid, e
        )


def fetch_node_details(
    node_uuid: str,
    ironic_client: IronicClient,
    nautobot_client: Nautobot,
    location: Record,
) -> tuple[DeviceInfo, dict, list, object]:
    """Fetch complete device info from Ironic.

    Args:
        node_uuid: Ironic node UUID
        ironic_client: Ironic API client
        nautobot_client: Nautobot API client (for switch location lookup)
        location: Nautobot Location for this deployment's region, used to scope
            location-scoped Nautobot lookups

    Returns:
        Tuple of (DeviceInfo, inventory dict, ports list, node object)
    """
    device_info = DeviceInfo(uuid=node_uuid)

    node = ironic_client.get_node(node_uuid)

    # Inventory only exists for servers that have been inspected
    # Netdev appliances (firewalls, etc.) don't have inventory
    try:
        inventory = ironic_client.get_node_inventory(node_ident=node_uuid)
    except ironic_exceptions.NotFound:
        if _is_network_appliance(node):
            logger.debug(
                "[node:%s] No inventory for netdev appliance (expected)", node_uuid
            )
        elif _is_switch(node):
            logger.info(
                "[node:%s] No inventory yet for switch (not inspected)", node_uuid
            )
        else:
            logger.info(
                "[node:%s] No inventory yet for server (not inspected)", node_uuid
            )
        inventory = {}

    ports = ironic_client.list_ports(node_id=node_uuid)

    if _is_switch(node):
        _populate_from_switch(device_info, inventory)
        return device_info, inventory, ports, node

    # Populate in order
    _populate_from_node(device_info, node)

    # Use different population method based on device type
    if _is_network_appliance(node):
        logger.info(
            "[node:%s] Populating netdev device from properties: vendor=%s, model=%s",
            node_uuid,
            node.properties.get("vendor") if node.properties else None,
            node.properties.get("model") if node.properties else None,
        )
        _populate_from_netdev_properties(device_info, node)
        logger.info(
            "[node:%s] After populate: manufacturer=%s, model=%s",
            node_uuid,
            device_info.manufacturer,
            device_info.model,
        )
    else:
        _populate_from_inventory(device_info, inventory)

    _generate_device_name(device_info)

    # Prefer an explicit rack/position from the node's extra field; fall back
    # to deriving location from the connected switches when it isn't set.
    if not _set_location_from_extra(device_info, node, nautobot_client, location):
        _set_location_from_switches(device_info, ports, nautobot_client)

    return device_info, inventory, ports, node


def _create_nautobot_device(device_info: DeviceInfo, nautobot_client: Nautobot):
    """Create a new device in Nautobot with minimal required fields.

    Returns the created device object for subsequent updates.
    Rack, position, and face are handled by _update_nautobot_device.
    """
    if not device_info.location_id:
        raise ValueError(f"Cannot create device {device_info.uuid} without location")

    logger.info(
        "[node:%s] Creating Nautobot device: manufacturer=%s, model=%s, role=%s",
        device_info.uuid,
        device_info.manufacturer,
        device_info.model,
        device_info.role,
    )

    # Only mandatory fields for creation
    device_attrs = {
        "id": device_info.uuid,
        "name": device_info.name or device_info.uuid,  # Fallback to UUID if no name
        "status": "Planned",  # Default status, will be updated
        "role": {"name": device_info.role},
        "device_type": {
            "manufacturer": {"name": device_info.manufacturer},
            "model": device_info.model,
        },
        "location": device_info.location_id,
    }

    nautobot_device = nautobot_client.dcim.devices.create(**device_attrs)
    logger.info("Created device %s in Nautobot", device_info.uuid)
    return nautobot_device


def _get_record_value(record, attr: str = "value") -> str | None:
    """Extract value from pynautobot Record object.

    pynautobot returns Record objects for choice fields (status, etc.)
    and related objects (location, rack, tenant). This helper extracts
    the comparable value.

    Args:
        record: pynautobot Record object or primitive value
        attr: Attribute to extract ("value" for choices, "id" for relations)

    Returns:
        String value or None
    """
    if record is None:
        return None
    if hasattr(record, attr):
        return getattr(record, attr)
    # Already a primitive value
    return str(record) if record else None


def _update_nautobot_device(
    device_info: DeviceInfo,
    nautobot_device,
) -> bool:
    """Update existing Nautobot device with current info.

    Returns True if any changes were made.
    """
    updated = False

    # Status (Record with .name for display name e.g., "Staged", "Active")
    # ProvisionStateMapper returns display names like "Staged", "Active"
    if device_info.status:
        current_status = _get_record_value(nautobot_device.status, "name")
        if current_status != device_info.status:
            nautobot_device.status = device_info.status
            updated = True
            logger.debug(
                "Updating status: %s -> %s", current_status, device_info.status
            )

    # Name (can change on chassis swap)
    if device_info.name and nautobot_device.name != device_info.name:
        nautobot_device.name = device_info.name
        updated = True
        logger.debug("Updating name: %s", device_info.name)

    # Serial number (can change on chassis swap)
    if (
        device_info.serial_number
        and nautobot_device.serial != device_info.serial_number
    ):
        nautobot_device.serial = device_info.serial_number
        updated = True
        logger.debug("Updating serial: %s", device_info.serial_number)

    # Location (Record with .id attribute)
    if device_info.location_id:
        current_location = _get_record_value(nautobot_device.location, "id")
        if current_location != device_info.location_id:
            nautobot_device.location = device_info.location_id
            updated = True
            logger.debug("Updating location: %s", device_info.location_id)

    # Rack (Record with .id attribute)
    rack_changed = False
    if device_info.rack_id:
        current_rack = _get_record_value(nautobot_device.rack, "id")
        if current_rack != device_info.rack_id:
            nautobot_device.rack = device_info.rack_id
            rack_changed = True
            updated = True
            logger.debug("Updating rack: %s", device_info.rack_id)

    # Position (preserved from old device on recreate)
    if device_info.position is not None:
        if nautobot_device.position != device_info.position:
            nautobot_device.position = device_info.position
            updated = True
            logger.debug("Updating position: %s", device_info.position)
        # Face is required when position is set. Fall back to whatever the
        # device already has so a rear-mounted device isn't flipped to front.
        current_face = _get_record_value(nautobot_device.face, "value")
        target_face = device_info.face or current_face or "front"
        if current_face != target_face:
            nautobot_device.face = target_face
            updated = True
            logger.debug("Updating face: %s", target_face)
    elif rack_changed and nautobot_device.position is not None:
        # A position belongs to a particular rack. When switch-derived
        # placement moves the device to another rack without supplying a new
        # position, keep it assigned to the rack but clear the stale rack unit.
        nautobot_device.position = None
        updated = True
        logger.debug("Clearing position after rack change")

    # Tenant (Record with .id attribute, from Ironic lessee)
    if device_info.tenant_id:
        current_tenant = _get_record_value(nautobot_device.tenant, "id")
        if current_tenant != str(device_info.tenant_id):
            nautobot_device.tenant = str(device_info.tenant_id)
            updated = True
            logger.debug("Updating tenant: %s", device_info.tenant_id)

    # Custom fields (merge, don't replace)
    # pynautobot tracks custom_fields specially - we need to modify in place
    cf_updated = False
    current_cf = (
        dict(nautobot_device.custom_fields) if nautobot_device.custom_fields else {}
    )

    # Map external_cmdb_id to custom_fields
    new_value = device_info.external_cmdb_id or None
    current_value = current_cf.get("external_cmdb_id") or None
    if new_value != current_value:
        current_cf["external_cmdb_id"] = new_value
        cf_updated = True
        logger.debug(
            "Updating custom field external_cmdb_id: %s -> %s",
            current_value,
            new_value,
        )

    # Merge any additional custom fields from device_info
    if device_info.custom_fields:
        for key, value in device_info.custom_fields.items():
            if current_cf.get(key) != value:
                current_cf[key] = value
                cf_updated = True
                logger.debug("Updating custom field %s: %s", key, value)

    if cf_updated:
        nautobot_device.custom_fields = current_cf
        updated = True

    if updated:
        result = nautobot_device.save()
        logger.info(
            "Updated device %s in Nautobot, save result: %s", device_info.uuid, result
        )
    else:
        logger.debug("No changes for device %s", device_info.uuid)

    return updated


def _preserve_location_from_device(device_info: DeviceInfo, nautobot_device) -> None:
    """Preserve location, rack, position and face from existing Nautobot device."""
    if nautobot_device.location:
        old_location_id = _get_record_value(nautobot_device.location, "id")
        if old_location_id and not device_info.location_id:
            device_info.location_id = old_location_id
            logger.info("Preserving location %s from old device", old_location_id)

    if nautobot_device.rack:
        old_rack_id = _get_record_value(nautobot_device.rack, "id")
        if old_rack_id and not device_info.rack_id:
            device_info.rack_id = old_rack_id
            logger.info("Preserving rack %s from old device", old_rack_id)

    if nautobot_device.position is not None and device_info.position is None:
        device_info.position = nautobot_device.position
        logger.info("Preserving position %s from old device", nautobot_device.position)

    if nautobot_device.face and device_info.face is None:
        device_info.face = _get_record_value(nautobot_device.face, "value")
        logger.info("Preserving face %s from old device", device_info.face)


class DeviceNotReadyError(Exception):
    """Raised when device cannot be synced yet (e.g., awaiting inspection)."""


def _delete_old_device_by_name(ironic_node_info: DeviceInfo, nautobot_client: Nautobot):
    """Handle re-enrollment scenario where device exists with different UUID.

    When a device is found by name but has a different UUID (re-enrollment),
    preserves location data and deletes the old device.
    """
    if not ironic_node_info.name:
        return

    nautobot_device = nautobot_client.dcim.devices.get(name=ironic_node_info.name)
    if not nautobot_device or isinstance(nautobot_device, list):
        return

    # UUID mismatch - need to recreate
    # Preserve location, rack, position, face from old device
    _preserve_location_from_device(ironic_node_info, nautobot_device)

    # Now safe to delete old device (location preserved from old device)
    logger.warning(
        "Device %s has mismatched UUID (Nautobot: %s, Ironic: %s), deleting old device",
        ironic_node_info.name,
        nautobot_device.id,
        ironic_node_info.uuid,
    )
    nautobot_device.delete()


def _find_or_create_nautobot_device(
    ironic_node_info: DeviceInfo, nautobot_client: Nautobot
):
    """Find existing device in Nautobot or create a new one.

    Handles UUID mismatches during re-enrollment by preserving location
    data from the old device before deleting it.

    Returns the existing or newly created device.

    Raises:
        DeviceNotReadyError: If device doesn't exist and can't be created yet
    """
    # First try by UUID
    nautobot_device = nautobot_client.dcim.devices.get(id=ironic_node_info.uuid)
    if nautobot_device:
        return nautobot_device

    # Handle re-enrollment: delete old device by name if exists with different UUID
    _delete_old_device_by_name(ironic_node_info, nautobot_client)

    # No existing device - check if we have enough data to create one
    if not ironic_node_info.location_id:
        raise DeviceNotReadyError(
            f"No location yet for node {ironic_node_info.uuid} (awaiting inspection)"
        )

    # Create new device
    return _create_nautobot_device(ironic_node_info, nautobot_client)


def _device_type_for_part_number(part_number: str, nautobot_client: Nautobot):
    """Return the one Nautobot device type with this part number, or None."""
    device_types = list(
        nautobot_client.dcim.device_types.filter(part_number=part_number)
    )
    if len(device_types) != 1:
        # No device type for a model is common and would warn on every
        # event; more than one is a Nautobot data problem.
        log = logger.warning if device_types else logger.info
        log(
            "Part number %s matched %d Nautobot device types, not checking it",
            part_number,
            len(device_types),
        )
        return None
    return device_types[0]


def _update_switch_device(
    device_info: DeviceInfo, nautobot_device, nautobot_client: Nautobot
) -> bool:
    """Update a switch's Nautobot device with what the switch reports.

    Only the serial and custom fields from device_info are changed; the
    device type is checked against the inspected part number. Name, status,
    role, location, rack, platform, tenant and the rest are owned by whoever
    created the device.

    Returns True if any changes were made.
    """
    updated = False

    if (
        device_info.serial_number
        and nautobot_device.serial != device_info.serial_number
    ):
        logger.info(
            "[node:%s] Updating serial: %s -> %s",
            device_info.uuid,
            nautobot_device.serial,
            device_info.serial_number,
        )
        nautobot_device.serial = device_info.serial_number
        updated = True

    # The device type is only checked: changing it does not rebuild the
    # device's interfaces and can be refused if it no longer fits the rack.
    if device_info.part_number:
        device_type = _device_type_for_part_number(
            device_info.part_number, nautobot_client
        )
        current = _get_record_value(nautobot_device.device_type, "id")
        if device_type and device_type.id != current:
            logger.warning(
                "[node:%s] Nautobot device type %s does not match device type "
                "%s for inspected part number %s; not changing it",
                device_info.uuid,
                current,
                device_type.id,
                device_info.part_number,
            )

    current_cf = dict(nautobot_device.custom_fields or {})
    cf_updated = False
    for key, value in device_info.custom_fields.items():
        if current_cf.get(key) != value:
            logger.info(
                "[node:%s] Updating custom field %s: %s -> %s",
                device_info.uuid,
                key,
                current_cf.get(key),
                value,
            )
            current_cf[key] = value
            cf_updated = True
    if cf_updated:
        nautobot_device.custom_fields = current_cf
        updated = True

    if updated:
        nautobot_device.save()
    return updated


def _update_switch_interfaces(
    node_uuid: str, inventory: dict, nautobot_client: Nautobot
) -> None:
    """Set the MAC of each existing switch interface from the inventory.

    Interfaces are matched by name, and only those on the switch's own
    device: Nautobot's device filter also returns the interfaces of the
    other members when the device is a virtual chassis master. None are
    created or deleted, and cables are left alone.
    """
    macs = {
        i["name"]: str(i["mac_address"]).upper()
        for i in ((inventory or {}).get("inventory") or {}).get("interfaces") or []
        if i.get("name") and i.get("mac_address")
    }
    if not macs:
        return

    interfaces: list[Any] = list(
        nautobot_client.dcim.interfaces.filter(device=node_uuid)
    )
    for intf in interfaces:
        device = getattr(intf, "device", None)
        if device is None or str(device.id) != node_uuid:
            continue
        mac = macs.pop(intf.name, None)
        if mac is None:
            continue
        current = str(intf.mac_address).upper() if intf.mac_address else None
        if current != mac:
            logger.info(
                "[node:%s] Interface %s MAC %s -> %s",
                node_uuid,
                intf.name,
                current,
                mac,
            )
            intf.mac_address = mac
            intf.save()

    if macs:
        logger.warning(
            "[node:%s] Inventory interfaces with no Nautobot interface: %s",
            node_uuid,
            ", ".join(sorted(macs)),
        )


def _sync_switch_to_nautobot(
    device_info: DeviceInfo,
    inventory: dict,
    nautobot_client: Nautobot,
    sync_interfaces: bool = True,
) -> int:
    """Sync a switch node to its existing Nautobot device.

    The device must already exist with the node's UUID as its ID; it is
    never created, deleted or renamed, its status is not touched, and its
    interfaces and cables are not created or removed.
    """
    nautobot_device = nautobot_client.dcim.devices.get(id=device_info.uuid)
    if not nautobot_device:
        logger.warning(
            "[node:%s] No Nautobot device with this ID; switch devices are not "
            "created by the sync",
            device_info.uuid,
        )
        return EXIT_STATUS_FAILURE

    _update_switch_device(device_info, nautobot_device, nautobot_client)
    if sync_interfaces:
        _update_switch_interfaces(device_info.uuid, inventory, nautobot_client)
    return EXIT_STATUS_SUCCESS


@tenacity.retry(
    retry=tenacity.retry_if_exception(_is_retryable_error),
    wait=tenacity.wait_random_exponential(
        multiplier=1, min=RETRY_WAIT_MIN, max=RETRY_WAIT_MAX
    ),
    stop=tenacity.stop_after_attempt(RETRY_ATTEMPTS),
    before_sleep=tenacity.before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def sync_device_to_nautobot(
    node_uuid: str,
    nautobot_client: Nautobot,
    location: Record,
    sync_interfaces: bool = True,
) -> int:
    """Sync an Ironic node to Nautobot.

    This is the main entry point. It:
    1. Fetches current state from Ironic (node + inventory + ports)
    2. Creates or updates the device in Nautobot
    3. Optionally syncs interfaces (ports) to Nautobot

    Can be called from any event handler. Automatically retries on transient
    failures (503, connection errors) with exponential backoff.

    Args:
        node_uuid: Ironic node UUID
        nautobot_client: Nautobot API client
        location: Nautobot Location for this deployment's region, used to scope
            location-scoped Nautobot lookups
        sync_interfaces: Whether to also sync interfaces (default: True)

    Returns:
        EXIT_STATUS_SUCCESS on success, EXIT_STATUS_FAILURE on failure
    """
    if not node_uuid:
        logger.error("Missing node UUID")
        return EXIT_STATUS_FAILURE

    try:
        ironic_client = IronicClient()

        ironic_node_info, inventory, ports, node = fetch_node_details(
            node_uuid, ironic_client, nautobot_client, location
        )

        if _is_switch(node):
            return _sync_switch_to_nautobot(
                ironic_node_info, inventory, nautobot_client, sync_interfaces
            )

        nautobot_device = _find_or_create_nautobot_device(
            ironic_node_info, nautobot_client
        )

        _update_nautobot_device(ironic_node_info, nautobot_device)

        if sync_interfaces:
            interface_result = sync_interfaces_from_data(
                node_uuid, inventory, ports, nautobot_client, node
            )
            if interface_result != EXIT_STATUS_SUCCESS:
                logger.warning(
                    "Interface sync failed for node %s, device sync succeeded",
                    node_uuid,
                )

        return EXIT_STATUS_SUCCESS

    except DeviceNotReadyError as e:
        logger.info(str(e))
        return EXIT_STATUS_FAILURE

    except Exception as e:
        # Re-raise retryable errors to trigger tenacity retry
        if _is_retryable_error(e):
            raise
        logger.exception("Failed to sync device %s to Nautobot", node_uuid)
        return EXIT_STATUS_FAILURE


def _extract_node_uuid_from_event(event_data: dict[str, Any]) -> str | None:
    """Extract node UUID from any Ironic node event payload.

    Supports:
    - NodeSetProvisionStatePayload (provision_set events)
    - NodeCRUDPayload (create/update/delete events)
    - NodeSetPowerStatePayload (power_set events)
    - NodeCorrectedPowerStatePayload (power_state_corrected events)
    - NodePayload (maintenance events)

    All these payloads have 'uuid' in ironic_object.data or at top level.
    """
    return _node_data_from_event(event_data).get("uuid")


def _node_data_from_event(event_data: dict[str, Any]) -> dict[str, Any]:
    """Return the node fields of an Ironic node event, or {} if none.

    Uses payload.ironic_object.data (the standard notification format) or
    else a top-level ironic_object (some event formats), whichever has the
    node UUID, so the UUID and the other fields come from the same place.
    """
    payload = event_data.get("payload", {})
    if isinstance(payload, dict):
        ironic_data = payload.get("ironic_object.data", {})
        if isinstance(ironic_data, dict) and ironic_data.get("uuid"):
            return ironic_data

    ironic_object = event_data.get("ironic_object", {})
    if isinstance(ironic_object, dict) and ironic_object.get("uuid"):
        return ironic_object

    return {}


def handle_node_event(
    conn: Connection, nautobot_client: Nautobot, event_data: dict[str, Any]
) -> int:
    """Handle any Ironic node event and sync to Nautobot.

    This is a generic handler that works with:
    - baremetal.node.provision_set.end
    - baremetal.node.update.end
    - baremetal.node.power_set.end
    - baremetal.node.power_state_corrected.success
    - baremetal.node.maintenance_set.end

    Args:
        conn: OpenStack connection; its region resolves the Nautobot Location
            used to scope location-scoped lookups to the region this deployment
            manages
        nautobot_client: Nautobot API client
        event_data: Raw event data dict

    Returns:
        EXIT_STATUS_SUCCESS on success, EXIT_STATUS_FAILURE on failure
    """
    node_uuid = _extract_node_uuid_from_event(event_data)
    if not node_uuid:
        logger.error("Could not extract node UUID from event: %s", event_data)
        return EXIT_STATUS_FAILURE

    event_type = event_data.get("event_type", "unknown")
    logger.info("Handling %s for node %s", event_type, node_uuid)

    location = get_location_for_region(nautobot_client, conn.config.region_name)
    return sync_device_to_nautobot(node_uuid, nautobot_client, location)


def delete_device_from_nautobot(node_uuid: str, nautobot_client: Nautobot) -> int:
    """Delete a device from Nautobot.

    Args:
        node_uuid: Ironic node UUID (used as device ID in Nautobot)
        nautobot_client: Nautobot API client

    Returns:
        EXIT_STATUS_SUCCESS on success, EXIT_STATUS_FAILURE on failure
    """
    if not node_uuid:
        logger.error("Missing node UUID for delete")
        return EXIT_STATUS_FAILURE

    try:
        nautobot_device = nautobot_client.dcim.devices.get(id=node_uuid)

        if not nautobot_device or isinstance(nautobot_device, list):
            logger.info("Device %s not found in Nautobot, nothing to delete", node_uuid)
            return EXIT_STATUS_SUCCESS

        nautobot_device.delete()
        logger.info("Deleted device %s from Nautobot", node_uuid)
        return EXIT_STATUS_SUCCESS

    except Exception:
        logger.exception("Failed to delete device %s from Nautobot", node_uuid)
        return EXIT_STATUS_FAILURE


def handle_node_delete_event(
    _conn: Connection, nautobot_client: Nautobot, event_data: dict[str, Any]
) -> int:
    """Handle Ironic node delete event and remove from Nautobot.

    Args:
        _conn: OpenStack connection (unused, kept for handler signature)
        nautobot_client: Nautobot API client
        event_data: Raw event data dict

    Returns:
        EXIT_STATUS_SUCCESS on success, EXIT_STATUS_FAILURE on failure
    """
    node_data = _node_data_from_event(event_data)
    node_uuid = node_data.get("uuid")
    if not node_uuid:
        logger.error("Could not extract node UUID from delete event: %s", event_data)
        return EXIT_STATUS_FAILURE

    driver = node_data.get("driver")
    if driver in SWITCH_DRIVERS:
        logger.info(
            "Node %s is a %s switch, leaving its Nautobot device", node_uuid, driver
        )
        return EXIT_STATUS_SUCCESS

    logger.info("Handling node delete for %s", node_uuid)
    return delete_device_from_nautobot(node_uuid, nautobot_client)
