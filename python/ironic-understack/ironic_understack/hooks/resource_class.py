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
    return Machine(
        memory_mb=parse_memory(inventory),
        cpu=parse_cpu_model(inventory),
        cpu_cores=parse_cpu_cores(inventory),
        disk_gb=parse_disk_gb(inventory),
        manufacturer=parse_manufacturer(inventory),
        model=parse_model(inventory),
    )


def parse_memory(inventory: dict) -> int:
    memory = inventory.get("memory", {}).get("physical_mb")
    if not memory:
        raise _InventoryError("inventory is missing memory information")
    return memory


def parse_cpu_model(inventory: dict) -> str:
    model = inventory.get("cpu", {}).get("model_name")
    if not model:
        raise _InventoryError("inventory is missing CPU information")
    return model


def parse_cpu_cores(inventory: dict) -> int:
    return int(inventory.get("cpu", {}).get("count", 0))


def parse_disk_gb(inventory: dict) -> int:
    disks = inventory.get("disks", [])
    if not disks:
        raise _InventoryError("inventory is missing disk information")
    size_bytes = disks[0].get("size")
    if not size_bytes:
        raise _InventoryError("inventory is missing disk size information")
    return int(size_bytes) // 10**9


def parse_manufacturer(inventory: dict) -> str:
    manufacturer = inventory.get("system_vendor", {}).get("manufacturer", "")
    manufacturer = manufacturer.replace("Inc.", "").strip()
    if manufacturer == "HP":
        manufacturer = "HPE"
    return manufacturer


def parse_model(inventory: dict) -> str:
    model_name = inventory.get("system_vendor", {}).get("product_name", "")
    # trim model info of SKUs by taking everything before the (
    model_name = model_name.split("(")[0].strip()
    return model_name
