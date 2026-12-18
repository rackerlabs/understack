# from ironic.drivers.modules.inspector.hooks import base
from pathlib import Path

from ironic.drivers.modules.inspector.hooks import base
from oslo_log import log as logging

from ironic_understack.conf import CONF
from ironic_understack.flavor_matcher.device_type import DeviceType
from ironic_understack.flavor_matcher.machine import Machine
from ironic_understack.flavor_matcher.matcher import Matcher

LOG = logging.getLogger(__name__)

DEVICE_TYPES = DeviceType.from_directory(Path(CONF.ironic_understack.device_types_dir))
LOG.info("Loaded %d device types.", len(DEVICE_TYPES))


class _InventoryError(Exception):
    """Inventory is missing information needed to pick a resource class."""


class ResourceClassHook(base.InspectionHook):
    """Hook to set the node's resource_class based on the inventory."""

    def __call__(self, task, inventory, plugin_data):
        """Update node resource_class with matched resource class."""
        try:
            machine = parse_inventory(inventory)
        except _InventoryError as e:
            LOG.error(
                "Cannot determine resource class for node %s: %s",
                task.node.uuid,
                e,
            )
            task.node.resource_class = None
            task.node.save()
            return

        matcher = Matcher(device_types=DEVICE_TYPES)
        match_result = matcher.match(machine)
        if not match_result:
            LOG.error(
                "No matching resource class found for node %s, %s",
                task.node.uuid,
                machine,
            )
            task.node.resource_class = None
        else:
            _device_type, resource_class = match_result
            resource_class_name = resource_class.name
            LOG.info(
                "Discovered resource_class: %s for node %s %s",
                resource_class_name,
                task.node.uuid,
                machine,
            )
            task.node.resource_class = resource_class_name
        task.node.save()


def parse_inventory(inventory: dict) -> Machine:
    if not isinstance(inventory, dict):
        raise _InventoryError(
            f"inventory must be a dict, got {type(inventory).__name__}"
        )
    return Machine(
        memory_mb=parse_memory(inventory),
        cpu=parse_cpu_model(inventory),
        cpu_cores=parse_cpu_cores(inventory),
        disk_gb=parse_disk_gb(inventory),
        manufacturer=parse_manufacturer(inventory),
        model=parse_model(inventory),
    )


def _section(inventory: dict, key: str) -> dict:
    """Return inventory[key] as a dict, treating missing/None as empty."""
    value = inventory.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _InventoryError(
            f"inventory '{key}' must be a dict, got {type(value).__name__}"
        )
    return value


def _to_int(value, description: str) -> int:
    """Convert value to int, rejecting bools, fractions and junk."""
    if isinstance(value, bool):
        raise _InventoryError(f"inventory {description} is not a number: {value!r}")
    if isinstance(value, float):
        if not value.is_integer():
            raise _InventoryError(
                f"inventory {description} is not a whole number: {value!r}"
            )
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise _InventoryError(
            f"inventory {description} is not a number: {value!r}"
        ) from None


def _to_str(value, description: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _InventoryError(
            f"inventory {description} must be a string, got {type(value).__name__}"
        )
    return value


def parse_memory(inventory: dict) -> int:
    memory = _section(inventory, "memory").get("physical_mb")
    if memory is None:
        raise _InventoryError("inventory is missing memory information")
    memory_mb = _to_int(memory, "memory physical_mb")
    if memory_mb <= 0:
        raise _InventoryError(f"inventory memory physical_mb is invalid: {memory!r}")
    return memory_mb


def parse_cpu_model(inventory: dict) -> str:
    model = _to_str(_section(inventory, "cpu").get("model_name"), "CPU model_name")
    if not model.strip():
        raise _InventoryError("inventory is missing CPU information")
    return model


def parse_cpu_cores(inventory: dict) -> int:
    count = _section(inventory, "cpu").get("count")
    if count is None:
        return 0
    cores = _to_int(count, "CPU count")
    if cores < 0:
        raise _InventoryError(f"inventory CPU count is negative: {count!r}")
    return cores


def parse_disk_gb(inventory: dict) -> int:
    disks = inventory.get("disks")
    if not disks:
        raise _InventoryError("inventory is missing disk information")
    if not isinstance(disks, list):
        raise _InventoryError(
            f"inventory 'disks' must be a list, got {type(disks).__name__}"
        )
    disk = disks[0]
    if not isinstance(disk, dict):
        raise _InventoryError(
            f"inventory disk entry must be a dict, got {type(disk).__name__}"
        )
    size_bytes = disk.get("size")
    if size_bytes is None:
        raise _InventoryError("inventory is missing disk size information")
    size = _to_int(size_bytes, "disk size")
    if size <= 0:
        raise _InventoryError(f"inventory disk size is invalid: {size_bytes!r}")
    return size // 10**9


def parse_manufacturer(inventory: dict) -> str:
    manufacturer = _to_str(
        _section(inventory, "system_vendor").get("manufacturer"),
        "system_vendor manufacturer",
    )
    manufacturer = manufacturer.replace("Inc.", "").strip()
    if manufacturer == "HP":
        manufacturer = "HPE"
    return manufacturer


def parse_model(inventory: dict) -> str:
    model_name = _to_str(
        _section(inventory, "system_vendor").get("product_name"),
        "system_vendor product_name",
    )
    # trim model info of SKUs by taking everything before the (
    model_name = model_name.split("(")[0].strip()
    return model_name
