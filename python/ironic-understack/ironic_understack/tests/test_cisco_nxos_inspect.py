from unittest.mock import MagicMock
from unittest.mock import Mock

import pytest
import requests
from ironic.common import exception
from ironic.common import states

from ironic_understack.drivers import cisco_nxos_inspect
from ironic_understack.drivers.cisco_nxos_inspect import CiscoNxosInspect
from ironic_understack.utils import nxos_api

VERSION = {
    "host_name": "leaf-example-1",
    "nxos_ver_str": "10.3(4a)",
    "chassis_id": "cisco Nexus9000 C93180YC-FX Chassis",
    "proc_board_id": "FDO00000001",
    "cpu_name": "Intel(R) Xeon(R) CPU D-1526 @ 1.80GHz",
    "memory": 16312092,
    "mem_type": "kB",
}
SHOW_INTERFACE = {
    "TABLE_interface": {
        "ROW_interface": [
            {"interface": "Ethernet1/1", "eth_bia_addr": "00de.fb00.0101"},
            {"interface": "Ethernet1/2", "eth_bia_addr": "00de.fb00.0102"},
        ]
    }
}
SHOW_VDC = {"TABLE_vdc": {"ROW_vdc": {"vdc_id": "1", "mac": "00de.fb00.0000"}}}
SHOW_RESOURCES = {
    "TABLE_cpu_usage": {"ROW_cpu_usage": [{"cpuid": n} for n in range(8)]}
}
SHOW_INVENTORY = {
    "TABLE_inv": {
        "ROW_inv": [
            {
                "name": '"Chassis"',
                "desc": '"Nexus9000 C93180YC-FX Chassis"',
                "productid": "N9K-C93180YC-FX",
                "vendorid": "V06",
                "serialnum": "FDO00000001",
            },
            {
                "name": '"Fan 1"',
                "desc": '"Nexus9000 C93180YC-FX Chassis Fan Module"',
                "productid": "NXA-FAN-30CFM-B",
                "vendorid": "V01",
                "serialnum": "N/A",
            },
        ]
    }
}
SHOW_TRANSCEIVER = {
    "TABLE_interface": {
        "ROW_interface": [
            {
                "interface": "Ethernet1/1",
                "sfp": "present",
                "type": "SFP-H25GB-CU3M",
                "name": "ExampleVendor",
                "partnum": "ON-0001",
                "rev": "A0",
                "serialnum": "XCVR0001",
            },
            {"interface": "Ethernet1/2", "sfp": "not present"},
        ]
    }
}
SSH_HOST_KEYS = {
    "rsa": {
        "public_key": "ssh-rsa AAAAB3NzaC1yc2E=",
        "fingerprint": "SHA256:example",
        "bits": 2048,
    }
}
OUTPUTS = [
    VERSION,
    SHOW_INTERFACE,
    SHOW_VDC,
    SHOW_RESOURCES,
    SHOW_INVENTORY,
    SHOW_TRANSCEIVER,
]


@pytest.fixture
def task():
    task = Mock()
    task.node.uuid = "node-uuid"
    task.node.driver_info = {
        "nxos_address": "192.0.2.20",
        "nxos_username": "svc",
        "nxos_password": "example-pw",
    }
    task.node.properties = {}
    task.node.extra = {}
    return task


@pytest.fixture
def client(mocker):
    client = MagicMock()
    client.__enter__.return_value = client
    client.url = "https://192.0.2.20/ins"
    client.show_many.return_value = list(OUTPUTS)
    client.show_ssh_host_keys.return_value = dict(SSH_HOST_KEYS)
    mocker.patch.object(nxos_api, "NxosClient", return_value=client)
    mocker.patch.object(cisco_nxos_inspect.cisco_nxos_firmware, "record_versions")
    return client


def _switch_reports(client, **outputs):
    """Replace the batched output of the named commands."""
    names = ["version", "interface", "vdc", "resources", "inventory", "transceiver"]
    current = client.show_many.return_value
    client.show_many.return_value = [
        outputs.get(name, current[n]) for n, name in enumerate(names)
    ]


@pytest.fixture(autouse=True)
def hooks(mocker):
    return mocker.patch.object(cisco_nxos_inspect.inspect_utils, "run_inspection_hooks")


@pytest.fixture(autouse=True)
def rules(mocker):
    return mocker.patch.object(cisco_nxos_inspect.engine, "apply_rules")


@pytest.fixture(autouse=True)
def store(mocker):
    return mocker.patch.object(
        cisco_nxos_inspect.inspect_utils, "store_inspection_data"
    )


def _inventory(store):
    return store.call_args.args[1]


def test_validate_requires_nxos_address(task):
    task.node.driver_info = {}
    with pytest.raises(exception.MissingParameterValue):
        CiscoNxosInspect().validate(task)


def test_inspect_reads_the_switch(task, client):
    assert CiscoNxosInspect().inspect_hardware(task) == states.MANAGEABLE

    nxos_api.NxosClient.assert_called_once_with(
        "https://192.0.2.20/ins", "svc", "example-pw", verify=False
    )
    client.show_many.assert_called_once_with(cisco_nxos_inspect.COMMANDS)
    client.show_ssh_host_keys.assert_called_once_with()
    client.__exit__.assert_called_once()
    # Everything goes in the inspection data, nothing on the node itself.
    assert task.node.properties == {}
    assert task.node.extra == {}
    cisco_nxos_inspect.cisco_nxos_firmware.record_versions.assert_called_once_with(
        task, VERSION
    )
    task.node.save.assert_called_once()


def test_inspect_creates_no_ports(task, client, mocker):
    port = mocker.patch("ironic.objects.port.Port")
    CiscoNxosInspect().inspect_hardware(task)
    port.assert_not_called()


def test_inspect_stores_inspection_data(task, client, store, rules, hooks):
    CiscoNxosInspect().inspect_hardware(task)

    inventory = {
        "interfaces": [
            {
                "name": "Ethernet1/1",
                "mac_address": "00:de:fb:00:01:01",
                "transceiver": {
                    "type": "SFP-H25GB-CU3M",
                    "vendor": "ExampleVendor",
                    "part_number": "ON-0001",
                    "revision": "A0",
                    "serial_number": "XCVR0001",
                },
            },
            {"name": "Ethernet1/2", "mac_address": "00:de:fb:00:01:02"},
        ],
        "system_vendor": {
            "manufacturer": "Cisco Systems, Inc.",
            "product_name": "C93180YC-FX",
            "serial_number": "FDO00000001",
        },
        "cpu": {"model_name": "Intel(R) Xeon(R) CPU D-1526 @ 1.80GHz", "count": 8},
        "memory": {"total": 16703582208, "physical_mb": 15929},
        "chassis": {
            "hostname": "leaf-example-1",
            "mac_address": "00:de:fb:00:00:00",
        },
        "components": [
            {
                "name": "Chassis",
                "description": "Nexus9000 C93180YC-FX Chassis",
                "product_id": "N9K-C93180YC-FX",
                "version_id": "V06",
                "serial_number": "FDO00000001",
            },
            {
                "name": "Fan 1",
                "description": "Nexus9000 C93180YC-FX Chassis Fan Module",
                "product_id": "NXA-FAN-30CFM-B",
                "version_id": "V01",
            },
        ],
    }
    plugin_data = {"ssh_host_keys": SSH_HOST_KEYS}
    hooks.assert_called_once_with(task, inventory, plugin_data, [], None)
    store.assert_called_once_with(task.node, inventory, plugin_data, task.context)
    rules.assert_called_once_with(task, inventory, plugin_data, "main")


@pytest.mark.parametrize(
    "keys",
    [
        {},
        nxos_api.NxosApiError("'show ssh key': % Invalid command"),
        requests.ConnectionError("reset"),
    ],
    ids=["not-reported", "rejected", "unreachable"],
)
def test_missing_ssh_host_keys_do_not_fail_inspection(task, client, store, keys):
    if isinstance(keys, Exception):
        client.show_ssh_host_keys.side_effect = keys
    else:
        client.show_ssh_host_keys.return_value = keys

    assert CiscoNxosInspect().inspect_hardware(task) == states.MANAGEABLE
    assert store.call_args.args[2] == {}


@pytest.mark.parametrize(
    "vdc",
    [
        {},
        nxos_api.NxosApiError("'show vdc detail': % Invalid command"),
        {"TABLE_vdc": {"ROW_vdc": {"vdc_id": "1", "max_mac": 100}}},
    ],
    ids=["not-reported", "unsupported", "no-mac-field"],
)
def test_missing_chassis_mac_does_not_fail_inspection(task, client, store, vdc):
    _switch_reports(client, vdc=vdc)

    assert CiscoNxosInspect().inspect_hardware(task) == states.MANAGEABLE
    assert _inventory(store)["chassis"] == {"hostname": "leaf-example-1"}


@pytest.mark.parametrize("output", [{}, nxos_api.NxosApiError("% Invalid command")])
def test_missing_details_do_not_fail_inspection(task, client, store, output):
    _switch_reports(client, resources=output, inventory=output, transceiver=output)

    assert CiscoNxosInspect().inspect_hardware(task) == states.MANAGEABLE
    inventory = _inventory(store)
    assert "components" not in inventory
    assert inventory["cpu"] == {"model_name": "Intel(R) Xeon(R) CPU D-1526 @ 1.80GHz"}
    assert all("transceiver" not in i for i in inventory["interfaces"])


def test_interfaces_are_always_in_the_inventory(task, client, store):
    _switch_reports(client, interface={})

    assert CiscoNxosInspect().inspect_hardware(task) == states.MANAGEABLE
    assert _inventory(store)["interfaces"] == []


def test_no_firmware_version_does_not_fail_inspection(task, client):
    record = cisco_nxos_inspect.cisco_nxos_firmware.record_versions
    record.side_effect = exception.UnsupportedDriverExtension(
        driver="cisco_nxos", extension="firmware components"
    )

    assert CiscoNxosInspect().inspect_hardware(task) == states.MANAGEABLE
    task.node.save.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [nxos_api.NxosApiError("rejected"), requests.ConnectionError("unreachable")],
)
def test_inspect_failure(task, client, store, error):
    client.show_many.side_effect = error

    with pytest.raises(
        exception.HardwareInspectionFailure, match=r"https://192\.0\.2\.20/ins: "
    ):
        CiscoNxosInspect().inspect_hardware(task)
    store.assert_not_called()
    task.node.save.assert_not_called()


@pytest.mark.parametrize("failed", ["version", "interface"])
def test_failed_required_command_fails_inspection(task, client, store, failed):
    _switch_reports(client, **{failed: nxos_api.NxosApiError(f"{failed} failed")})

    with pytest.raises(exception.HardwareInspectionFailure, match=f"{failed} failed"):
        CiscoNxosInspect().inspect_hardware(task)
    store.assert_not_called()


def test_system_vendor_uses_the_reported_manufacturer():
    assert cisco_nxos_inspect.system_vendor(
        {**VERSION, "manufacturer": "Cisco Systems Inc"}
    ) == {
        "manufacturer": "Cisco Systems Inc",
        "product_name": "C93180YC-FX",
        "serial_number": "FDO00000001",
    }


def test_inventory_leaves_out_what_is_not_reported(task, client, store):
    _switch_reports(client, version={"nxos_ver_str": "10.3(4a)"}, resources={})

    CiscoNxosInspect().inspect_hardware(task)

    inventory = _inventory(store)
    assert inventory["system_vendor"] == {"manufacturer": "Cisco Systems, Inc."}
    assert "cpu" not in inventory
    assert "memory" not in inventory
    assert inventory["chassis"] == {"mac_address": "00:de:fb:00:00:00"}


def test_no_chassis_when_neither_hostname_nor_mac_is_reported(task, client, store):
    _switch_reports(client, version={"nxos_ver_str": "10.3(4a)"}, vdc={})

    CiscoNxosInspect().inspect_hardware(task)

    assert "chassis" not in _inventory(store)


@pytest.mark.parametrize(
    ("host_name", "expected"),
    [
        ("leaf-example-1", {"hostname": "leaf-example-1"}),
        ("  leaf-example-1 ", {"hostname": "leaf-example-1"}),
        ("   ", {}),
        (None, {}),
        (42, {}),
    ],
)
def test_chassis_hostname(host_name, expected):
    assert cisco_nxos_inspect.chassis({"host_name": host_name}, None) == expected


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ({"memory": 1024, "mem_type": "kB"}, {"total": 1048576, "physical_mb": 1}),
        ({"memory": 1024, "mem_type": " KB "}, {"total": 1048576, "physical_mb": 1}),
        ({"memory": 1024, "mem_type": "MB"}, {}),
        ({"memory": 1024}, {}),
        ({"memory": "1024", "mem_type": "kB"}, {"total": 1048576, "physical_mb": 1}),
        ({"memory": " 1024 ", "mem_type": "kB"}, {"total": 1048576, "physical_mb": 1}),
        ({"memory": "16 GB", "mem_type": "kB"}, {}),
        ({"memory": True, "mem_type": "kB"}, {}),
        ({"memory": 1024.0, "mem_type": "kB"}, {}),
        ({"memory": 0, "mem_type": "kB"}, {}),
        ({}, {}),
    ],
)
def test_memory(version, expected):
    assert cisco_nxos_inspect.memory(version) == expected


def test_no_inspection_hooks_by_default(mocker):
    validate = mocker.patch.object(
        cisco_nxos_inspect.inspect_utils, "validate_inspection_hooks"
    )
    assert CiscoNxosInspect().hooks is validate.return_value
    validate.assert_called_once_with("cisco_nxos", [])


def test_configured_inspection_hooks_are_loaded(mocker):
    conf = cisco_nxos_inspect.CONF
    conf.set_override("inspection_hooks", " first, ,second ", group="cisco_nxos")
    validate = mocker.patch.object(
        cisco_nxos_inspect.inspect_utils, "validate_inspection_hooks"
    )
    try:
        CiscoNxosInspect()
    finally:
        conf.clear_override("inspection_hooks", group="cisco_nxos")
    validate.assert_called_once_with("cisco_nxos", ["first", "second"])


@pytest.mark.parametrize(
    ("chassis_id", "expected"),
    [
        ("cisco Nexus9000 C93180YC-FX3 Chassis", "C93180YC-FX3"),
        ("Nexus9000 C9336C-FX2 Chassis", "C9336C-FX2"),
        ("cisco Nexus 3000 C3172PQ chassis", "C3172PQ"),
        ("Nexus 5548 Chassis", "Nexus 5548"),
        ('cisco Nexus 3064 Chassis ("48x10GE Supervisor")', "Nexus 3064"),
        ('cisco Nexus3000 C3064PQ Chassis ("48x10GE Supervisor")', "C3064PQ"),
        ("cisco Nexus7000 C7009 (9 Slot) Chassis", "C7009 (9 Slot)"),
        ("  cisco Nexus9000 C93180YC-FX3 Chassis  ", "C93180YC-FX3"),
        ("C93180YC-FX Chassis", "C93180YC-FX"),
        ("C93180YC-FX", "C93180YC-FX"),
        ("cisco Nexus9000", "Nexus9000"),
        ("  Chassis ", "Chassis"),
        ("   ", None),
        ("", None),
        (None, None),
    ],
)
def test_product_name_is_the_bare_model(chassis_id, expected):
    assert cisco_nxos_inspect.product_name(chassis_id) == expected
