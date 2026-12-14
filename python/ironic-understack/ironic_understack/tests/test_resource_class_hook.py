import copy

import pytest

from ironic_understack.flavor_matcher.machine import Machine
from ironic_understack.hooks.resource_class import _InventoryError
from ironic_understack.hooks.resource_class import parse_inventory

_DELETE = object()

_VALID_INVENTORY = {
    "memory": {"physical_mb": 98304},
    "cpu": {"model_name": "AMD EPYC 9124 16-Core Processor", "count": 32},
    "disks": [{"size": 480103981056}],
    "system_vendor": {
        "manufacturer": "Dell Inc.",
        "product_name": "PowerEdge R7615 (SKU=0AF7;ModelName=PowerEdge R7615)",
    },
}


def _inventory(**overrides):
    inventory = copy.deepcopy(_VALID_INVENTORY)
    for key, value in overrides.items():
        if value is _DELETE:
            del inventory[key]
        else:
            inventory[key] = value
    return inventory


def test_parse_valid_inventory():
    assert parse_inventory(_inventory()) == Machine(
        memory_mb=98304,
        cpu="AMD EPYC 9124 16-Core Processor",
        cpu_cores=32,
        disk_gb=480,
        manufacturer="Dell",
        model="PowerEdge R7615",
    )


def test_parse_numeric_strings_and_missing_optional_fields():
    machine = parse_inventory(
        _inventory(
            memory={"physical_mb": "98304"},
            cpu={"model_name": "Some CPU"},
            disks=[{"size": "480103981056"}],
            system_vendor=None,
        )
    )
    assert machine.memory_mb == 98304
    assert machine.cpu_cores == 0
    assert machine.disk_gb == 480
    assert machine.manufacturer == ""
    assert machine.model == ""


def test_hp_manufacturer_is_normalised():
    inventory = _inventory(system_vendor={"manufacturer": "HP", "product_name": "X"})
    assert parse_inventory(inventory).manufacturer == "HPE"


@pytest.mark.parametrize(
    ("inventory", "message"),
    [
        (None, "inventory must be a dict"),
        ([], "inventory must be a dict"),
        ("inventory", "inventory must be a dict"),
        # memory
        (_inventory(memory=_DELETE), "missing memory"),
        (_inventory(memory=None), "missing memory"),
        (_inventory(memory={}), "missing memory"),
        (_inventory(memory=[1024]), "'memory' must be a dict"),
        (_inventory(memory="1024"), "'memory' must be a dict"),
        (_inventory(memory={"physical_mb": "lots"}), "physical_mb is not a number"),
        (_inventory(memory={"physical_mb": [1]}), "physical_mb is not a number"),
        (_inventory(memory={"physical_mb": True}), "physical_mb is not a number"),
        (_inventory(memory={"physical_mb": 1.5}), "physical_mb is not a whole"),
        (_inventory(memory={"physical_mb": 0}), "physical_mb is invalid"),
        (_inventory(memory={"physical_mb": -1}), "physical_mb is invalid"),
        # cpu
        (_inventory(cpu=_DELETE), "missing CPU"),
        (_inventory(cpu=None), "missing CPU"),
        (_inventory(cpu={"count": 4}), "missing CPU"),
        (_inventory(cpu={"model_name": "  ", "count": 4}), "missing CPU"),
        (_inventory(cpu=["x"]), "'cpu' must be a dict"),
        (_inventory(cpu={"model_name": 42}), "model_name must be a string"),
        (_inventory(cpu={"model_name": "X", "count": "many"}), "count is not a number"),
        (_inventory(cpu={"model_name": "X", "count": {}}), "count is not a number"),
        (_inventory(cpu={"model_name": "X", "count": -2}), "count is negative"),
        # disks
        (_inventory(disks=_DELETE), "missing disk information"),
        (_inventory(disks=None), "missing disk information"),
        (_inventory(disks=[]), "missing disk information"),
        (_inventory(disks={"size": 1}), "'disks' must be a list"),
        (_inventory(disks="sda"), "'disks' must be a list"),
        (_inventory(disks=[None]), "disk entry must be a dict"),
        (_inventory(disks=["sda"]), "disk entry must be a dict"),
        (_inventory(disks=[{}]), "missing disk size"),
        (_inventory(disks=[{"size": "big"}]), "disk size is not a number"),
        (_inventory(disks=[{"size": 0}]), "disk size is invalid"),
        (_inventory(disks=[{"size": -10}]), "disk size is invalid"),
        # system_vendor
        (_inventory(system_vendor="Dell"), "'system_vendor' must be a dict"),
        (
            _inventory(system_vendor={"manufacturer": 7}),
            "manufacturer must be a string",
        ),
        (
            _inventory(system_vendor={"manufacturer": "Dell", "product_name": ["R"]}),
            "product_name must be a string",
        ),
    ],
)
def test_invalid_inventory_raises_inventory_error(inventory, message):
    with pytest.raises(_InventoryError, match=message):
        parse_inventory(inventory)
