import argparse
import json
import secrets
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock
from unittest.mock import call
from urllib.parse import quote

import pytest
from ironicclient import exc as ironic_exc
from ironicclient.common.apiclient import exceptions as ironic_exceptions
from ironicclient.v1.node import Node

from understack_workflows.bmc_chassis_info import ChassisInfo
from understack_workflows.bmc_chassis_info import InterfaceInfo
from understack_workflows.ironic_node import NodeInterface
from understack_workflows.ironic_node import get_lldp_connected_interfaces
from understack_workflows.main import enroll_server


@pytest.fixture(autouse=True)
def no_sleep(mocker):
    """Never really wait in enrolment's LLDP retry loop."""
    return mocker.patch.object(enroll_server.time, "sleep")


def random_mac() -> str:
    return ":".join(f"{b:02x}" for b in secrets.token_bytes(6))


DEFAULT_INTERFACE_NAMES = [
    "NIC.Embedded.1-1-1",
    "NIC.Embedded.2-1-1",
    "NIC.Integrated.1-2",
    "NIC.Integrated.1-1",
    "NIC.Slot.1-2",
    "NIC.Slot.1-1",
]


def make_node_inventory(
    *,
    interfaces: list[dict] | None = None,
    connected_interface_names: list[str] | None = None,
    serial_number: str = "FL6PC14",
    storage_controllers: list[dict] | None = None,
) -> dict:
    """Build a realistic Ironic node inventory dict, suitable for mocking."""
    if interfaces is None:
        interfaces = [
            {"mac_address": random_mac(), "name": name, "speed_mbps": 0}
            for name in DEFAULT_INTERFACE_NAMES
        ]
    if connected_interface_names is None:
        connected_interface_names = [iface["name"] for iface in interfaces]
    all_interfaces = {
        iface["name"]: {**iface, "pxe_enabled": False, "ipv6_address": None}
        for iface in interfaces
    }
    parsed_lldp = {
        name: {
            "switch_chassis_id": random_mac(),
            "switch_port_id": "Ethernet1/1",
        }
        for name in connected_interface_names
    }
    return {
        "inventory": {
            "interfaces": interfaces,
            "storage_controllers": storage_controllers or [],
            "system_vendor": {
                "product_name": "PowerEdge R7615",
                "serial_number": serial_number,
                "manufacturer": "Dell Inc.",
            },
        },
        "plugin_data": {
            "all_interfaces": all_interfaces,
            "parsed_lldp": parsed_lldp,
            "macs": [iface["mac_address"] for iface in interfaces],
        },
    }


def make_device_info(
    *,
    power_on: bool = True,
    serial_number: str = "ABC123",
) -> ChassisInfo:
    return ChassisInfo(
        manufacturer="Dell",
        model_number="R760",
        serial_number=serial_number,
        bmc_ip_address="10.0.0.10",
        bios_version="1.0.0",
        power_on=power_on,
        memory_gib=64,
        cpu="Xeon",
        bmc_interface=InterfaceInfo("iDRAC", "bmc", "00:00:00:00:00:01"),
    )


def make_bmc(mocker, fake_sushy=None):
    bmc = mocker.MagicMock()
    bmc.ip_address = "10.0.0.10"
    bmc.username = "root"
    bmc.password = "calvin"
    bmc.url.return_value = "https://10.0.0.10"
    bmc.get_system_path.return_value = "/redfish/v1/Systems/System.Embedded.1"
    if fake_sushy is not None:
        bmc.sushy.return_value = fake_sushy
    return bmc


def make_raid_hardware():
    controller = SimpleNamespace(
        identity="RAID.Integrated.1-1",
        drives=[SimpleNamespace(identity="Disk1"), SimpleNamespace(identity="Disk2")],
    )
    system = SimpleNamespace(storage=SimpleNamespace(get_members=lambda: [controller]))
    return SimpleNamespace(
        get_system_collection=lambda: SimpleNamespace(get_members=lambda: [system])
    )


def make_ironic_client(
    *,
    node_name: str,
    node_uuid: str = "node-123",
    existing_node=None,
    inspect_interfaces: list[str] | None = None,
    traits: list[str] | None = None,
    runbook_ids: dict[str, str] | None = None,
    inventory: dict | None = None,
    driver: str = "idrac",
    ports: list | None = None,
    power_state: str = "power on",
):
    if inspect_interfaces is None:
        inspect_interfaces = ["idrac-redfish"]
    if traits is None:
        traits = []
    if runbook_ids is None:
        runbook_ids = {}

    created_node = SimpleNamespace(
        maintenance=False,
        uuid=node_uuid,
        name=node_name,
        provision_state="enroll",
        driver=driver,
        inspect_interface="idrac-redfish",
    )
    inspect_interface_iter = iter(inspect_interfaces)
    fake_client = MagicMock()
    fake_client.runbook.get.side_effect = lambda trait: SimpleNamespace(
        uuid=runbook_ids[trait]
    )
    fake_client.node.create.return_value = created_node
    fake_client.node.get_traits.return_value = traits
    if inventory is not None:
        fake_client.node.get_inventory.return_value = inventory
    fake_client.port.list.return_value = list(ports or [])

    def get_node(ident, fields=None):
        if ident == node_name and fields is None:
            if existing_node is None:
                raise ironic_exceptions.NotFound()
            return existing_node
        if ident == node_uuid and fields == ["driver"]:
            return SimpleNamespace(driver=driver)
        if ident == node_uuid and fields == ["inspect_interface"]:
            return SimpleNamespace(inspect_interface=next(inspect_interface_iter))
        if ident == node_uuid and fields == ["power_state"]:
            return SimpleNamespace(power_state=power_state)
        raise AssertionError(
            f"Unexpected node lookup ident={ident!r} fields={fields!r}"
        )

    fake_client.node.get.side_effect = get_node
    return fake_client, created_node


def make_port(*, address: str, pxe_enabled: bool, bios_name: str | None):
    extra = {"bios_name": bios_name} if bios_name else {}
    return SimpleNamespace(
        address=address,
        pxe_enabled=pxe_enabled,
        extra=extra,
        physical_network="abc1234",
    )


def test_enrol_happy_path_uses_redfish_inspection_only(mocker):
    device_info = make_device_info()
    fake_bmc = make_bmc(mocker, fake_sushy=make_raid_hardware())
    inventory = make_node_inventory(
        connected_interface_names=["NIC.Integrated.1-1", "NIC.Integrated.1-2"],
        storage_controllers=[
            {
                "id": "RAID.Integrated.1-1",
                "drives": [
                    {"id": "Disk1", "size": 479559942144},
                    {"id": "Disk2", "size": 479559942144},
                ],
            }
        ],
    )
    # The understack-ports hook has run during redfish inspection: it stamped
    # extra.bios_name and flagged pxe_enabled on LLDP-connected ports.
    ports = [
        make_port(
            address="aa:aa:aa:aa:aa:01",
            pxe_enabled=True,
            bios_name="NIC.Integrated.1-1",
        ),
        make_port(
            address="aa:aa:aa:aa:aa:02",
            pxe_enabled=True,
            bios_name="NIC.Integrated.1-2",
        ),
        make_port(
            address="aa:aa:aa:aa:aa:03",
            pxe_enabled=False,
            bios_name="NIC.Slot.1-1",
        ),
    ]
    fake_ironic, created_node = make_ironic_client(
        node_name="Dell-ABC123",
        inventory=inventory,
        ports=ports,
        power_state="power off",
    )

    mocker.patch.object(enroll_server, "bmc_for_ip_address", return_value=fake_bmc)
    mocker.patch.object(enroll_server, "chassis_info", return_value=device_info)
    set_bmc_password = mocker.patch.object(enroll_server, "set_bmc_password")
    update_dell_drac_settings = mocker.patch.object(
        enroll_server, "update_dell_drac_settings"
    )
    bmc_set_hostname = mocker.patch.object(enroll_server, "bmc_set_hostname")
    update_dell_bios_settings = mocker.patch.object(
        enroll_server, "update_dell_bios_settings"
    )
    mocker.patch(
        "understack_workflows.ironic.client.get_ironic_client",
        return_value=fake_ironic,
    )

    enroll_server.enroll(
        ip_address="10.0.0.10",
        firmware_update=False,
        raid_configure=True,
        old_password="old-password",
        external_cmdb_id="cmdb-1",
        post_inspection_runbooks=[],
    )

    set_bmc_password.assert_called_once_with(
        ip_address="10.0.0.10",
        new_password="calvin",
        old_password="old-password",
    )
    update_dell_drac_settings.assert_called_once_with(fake_bmc)
    bmc_set_hostname.assert_called_once_with(fake_bmc, "None", "Dell-ABC123")

    # BIOS settings configured exactly once, using pxe_enabled port BIOS names.
    update_dell_bios_settings.assert_called_once_with(
        fake_bmc,
        pxe_interface="NIC.Integrated.1-1",
    )

    fake_ironic.node.create.assert_called_once_with(
        name="Dell-ABC123",
        driver="idrac",
        driver_info={
            "redfish_address": "https://10.0.0.10",
            "redfish_verify_ca": False,
            "redfish_username": "root",
            "redfish_password": "calvin",
        },
        boot_interface="http-ipxe",
        deploy_interface="direct",
        inspect_interface="idrac-redfish",
        extra={"external_cmdb_id": "cmdb-1"},
    )

    fake_ironic.node.set_target_raid_config.assert_called_once_with(
        created_node.uuid,
        {
            "logical_disks": [
                {
                    "controller": "RAID.Integrated.1-1",
                    "is_root_volume": True,
                    "physical_disks": ["Disk1", "Disk2"],
                    "raid_level": "1",
                    "size_gb": "MAX",
                }
            ]
        },
    )

    fake_ironic.node.set_provision_state.assert_has_calls(
        [
            call(
                created_node.uuid,
                "manage",
                cleansteps=None,
                runbook=None,
                disable_ramdisk=None,
            ),
            call(
                created_node.uuid,
                "inspect",  # OOB redfish inspect: ports, LLDP, basic info
                cleansteps=None,
                runbook=None,
                disable_ramdisk=None,
            ),
            call(
                created_node.uuid,
                "clean",
                cleansteps=[
                    {"interface": "raid", "step": "delete_configuration"},
                    {"interface": "raid", "step": "create_configuration"},
                ],
                runbook=None,
                disable_ramdisk=False,
            ),
            call(
                created_node.uuid,
                "inspect",  # OOB redfish inspect to refresh disks post-RAID
                cleansteps=None,
                runbook=None,
                disable_ramdisk=None,
            ),
            call(
                created_node.uuid,
                "provide",
                cleansteps=None,
                runbook=None,
                disable_ramdisk=None,
            ),
        ]
    )
    # Powered off, so powered on through Ironic, parked in BIOS setup.
    fake_ironic.node.set_boot_device.assert_called_once_with(
        created_node.uuid, "bios", persistent=False
    )
    fake_ironic.node.set_power_state.assert_called_once_with(created_node.uuid, "on")

    # Only redfish inspection: never agent inspection.
    assert [
        c.args[1] for c in fake_ironic.node.set_provision_state.call_args_list
    ].count("inspect") == 2

    expected_reset = [{"op": "remove", "path": "/inspect_interface"}]
    initial_update = fake_ironic.node.update.call_args_list[0]
    assert initial_update.args[0] == created_node.uuid
    assert {
        "op": "add",
        "path": "/name",
        "value": "Dell-ABC123",
    } in initial_update.args[1]
    assert fake_ironic.node.update.call_args_list[1:] == [
        call(created_node.uuid, expected_reset),  # OOB inspect prep
        call(created_node.uuid, expected_reset),  # Post-RAID OOB inspect prep
    ]


def test_enrol_existing_failed_node_recovers_and_updates(mocker):
    device_info = make_device_info()
    existing_node = SimpleNamespace(
        maintenance=False,
        uuid="node-999",
        name="Dell-ABC123",
        provision_state="inspect failed",
        driver="idrac",
        inspect_interface="idrac-redfish",
    )
    inventory = make_node_inventory(
        connected_interface_names=["NIC.Integrated.1-1"],
    )
    ports = [
        make_port(
            address="aa:aa:aa:aa:aa:01",
            pxe_enabled=True,
            bios_name="NIC.Integrated.1-1",
        ),
    ]
    fake_bmc = make_bmc(mocker)
    fake_ironic, _ = make_ironic_client(
        node_name="Dell-ABC123",
        node_uuid="node-999",
        existing_node=existing_node,
        inventory=inventory,
        ports=ports,
    )

    mocker.patch.object(enroll_server, "bmc_for_ip_address", return_value=fake_bmc)
    mocker.patch.object(enroll_server, "chassis_info", return_value=device_info)
    mocker.patch.object(enroll_server, "set_bmc_password")
    mocker.patch.object(enroll_server, "update_dell_drac_settings")
    mocker.patch.object(enroll_server, "bmc_set_hostname")
    mocker.patch.object(enroll_server, "update_dell_bios_settings")
    mocker.patch(
        "understack_workflows.ironic.client.get_ironic_client",
        return_value=fake_ironic,
    )

    enroll_server.enroll(
        ip_address="10.0.0.10",
        firmware_update=False,
        raid_configure=False,
        old_password=None,
        external_cmdb_id="cmdb-1",
        post_inspection_runbooks=[],
    )

    fake_ironic.node.create.assert_not_called()
    fake_ironic.node.set_target_raid_config.assert_not_called()
    fake_ironic.node.set_provision_state.assert_has_calls(
        [
            call(
                existing_node.uuid,
                "manage",
                cleansteps=None,
                runbook=None,
                disable_ramdisk=None,
            ),
            call(
                existing_node.uuid,
                "inspect",  # OOB inspect
                cleansteps=None,
                runbook=None,
                disable_ramdisk=None,
            ),
            call(
                existing_node.uuid,
                "provide",
                cleansteps=None,
                runbook=None,
                disable_ramdisk=None,
            ),
        ]
    )
    assert [
        c.args[1] for c in fake_ironic.node.set_provision_state.call_args_list
    ].count("inspect") == 1
    # Already powered on: power is left alone.
    fake_ironic.node.set_power_state.assert_not_called()


def test_enrol_fails_when_redfish_inspection_finds_no_pxe_port(mocker):
    """No LLDP-connected network port: BIOS is left alone and enrol fails."""
    node = SimpleNamespace(
        maintenance=False,
        uuid="node-123",
        name="Dell-ABC123",
        provision_state="manageable",
    )
    mocker.patch.object(
        enroll_server, "bmc_for_ip_address", return_value=make_bmc(mocker)
    )
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    mocker.patch.object(enroll_server, "inspect_until_lldp", return_value={})
    mocker.patch.object(enroll_server.ironic_node, "inspect_out_of_band")
    mocker.patch.object(
        enroll_server.ironic_node, "pxe_enabled_bios_name", return_value=None
    )
    mocker.patch.object(enroll_server.ironic_node, "refresh", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "set_maintenance")
    bios = mocker.patch.object(enroll_server, "update_dell_bios_settings")
    runbook = mocker.patch.object(
        enroll_server.ironic_node, "run_post_inspection_runbook"
    )
    transition = mocker.patch.object(enroll_server.ironic_node, "transition")

    with pytest.raises(
        RuntimeError, match="Redfish inspection produced no pxe_enabled"
    ):
        enroll_server.enroll(
            ip_address="10.0.0.10",
            firmware_update=False,
            raid_configure=False,
            old_password=None,
            external_cmdb_id=None,
            post_inspection_runbooks=["first"],
        )

    bios.assert_not_called()
    runbook.assert_not_called()
    transition.assert_not_called()


def test_apply_firmware_updates_runs_traits_in_numeric_order(mocker):
    fake_ironic, _ = make_ironic_client(
        node_name="unused",
        node_uuid="node-789",
        traits=[
            "CUSTOM_FIRMWARE_UPDATE_20_BIOS",
            "CUSTOM_FIRMWARE_UPDATE_3_NIC",
            "CUSTOM_FIRMWARE_UPDATE_100_STORAGE",
            "CUSTOM_UNRELATED",
        ],
        runbook_ids={
            "CUSTOM_FIRMWARE_UPDATE_3_NIC": "runbook-3",
            "CUSTOM_FIRMWARE_UPDATE_20_BIOS": "runbook-20",
            "CUSTOM_FIRMWARE_UPDATE_100_STORAGE": "runbook-100",
        },
    )
    mocker.patch(
        "understack_workflows.ironic.client.get_ironic_client",
        return_value=fake_ironic,
    )
    node = cast(Node, SimpleNamespace(uuid="node-789"))

    enroll_server.ironic_node.apply_firmware_updates(node)

    fake_ironic.runbook.get.assert_has_calls(
        [
            call("CUSTOM_FIRMWARE_UPDATE_3_NIC"),
            call("CUSTOM_FIRMWARE_UPDATE_20_BIOS"),
            call("CUSTOM_FIRMWARE_UPDATE_100_STORAGE"),
        ]
    )
    fake_ironic.node.set_provision_state.assert_has_calls(
        [
            call(
                "node-789",
                "clean",
                cleansteps=None,
                runbook="runbook-3",
                disable_ramdisk=None,
            ),
            call(
                "node-789",
                "clean",
                cleansteps=None,
                runbook="runbook-20",
                disable_ramdisk=None,
            ),
            call(
                "node-789",
                "clean",
                cleansteps=None,
                runbook="runbook-100",
                disable_ramdisk=None,
            ),
        ]
    )


def test_get_node_interfaces_parses_inventory(mocker):
    mac1 = random_mac()
    mac2 = random_mac()
    inventory = make_node_inventory(
        interfaces=[
            {"name": "NIC.Embedded.1-1-1", "mac_address": mac1, "speed_mbps": 25000},
            {"name": "NIC.Slot.1-1", "mac_address": mac2, "speed_mbps": 0},
        ]
    )
    fake_ironic, node = make_ironic_client(
        node_name="Dell-TEST01",
        node_uuid="node-abc",
        inventory=inventory,
    )
    mocker.patch(
        "understack_workflows.ironic.client.get_ironic_client",
        return_value=fake_ironic,
    )

    result = enroll_server.ironic_node.get_node_interfaces(cast(Node, node))

    assert result == [
        NodeInterface(name="NIC.Embedded.1-1-1", mac_address=mac1, speed_mbps=25000),
        NodeInterface(name="NIC.Slot.1-1", mac_address=mac2, speed_mbps=0),
    ]
    fake_ironic.node.get_inventory.assert_called_once_with("node-abc")


def test_get_lldp_connected_interfaces_returns_matched():
    mac = random_mac()
    interfaces = [
        NodeInterface(name="NIC.Embedded.1-1-1", mac_address=mac, speed_mbps=0),
        NodeInterface(name="NIC.Slot.1-1", mac_address=random_mac(), speed_mbps=0),
    ]
    parsed_lldp = {
        "NIC.Embedded.1-1-1": {
            "switch_chassis_id": "aa:bb:cc:dd:ee:ff",
            "switch_port_id": "Ethernet1/5",
        },
    }

    result = get_lldp_connected_interfaces(interfaces, parsed_lldp)

    assert result == [
        NodeInterface(name="NIC.Embedded.1-1-1", mac_address=mac, speed_mbps=0)
    ]


def test_get_lldp_connected_interfaces_excludes_not_available():
    interfaces = [
        NodeInterface(name="NIC.Slot.1-1", mac_address=random_mac(), speed_mbps=0),
        NodeInterface(name="NIC.Slot.1-2", mac_address=random_mac(), speed_mbps=0),
    ]
    parsed_lldp = {
        "NIC.Slot.1-1": {
            "switch_chassis_id": "Not Available",
            "switch_port_id": "Not Available",
        },
        "NIC.Slot.1-2": {
            "switch_chassis_id": "Not Available",
            "switch_port_id": "Not Available",
        },
    }

    result = get_lldp_connected_interfaces(interfaces, parsed_lldp)

    assert result == []


def test_pxe_enabled_bios_name_filters_pxe_and_bios_name(mocker):
    fake_ironic, node = make_ironic_client(
        node_name="Dell-TEST01",
        node_uuid="node-abc",
        ports=[
            make_port(
                address="aa:01", pxe_enabled=True, bios_name="NIC.Integrated.1-1"
            ),
            make_port(address="aa:02", pxe_enabled=False, bios_name="NIC.Slot.1-1"),
            make_port(address="aa:03", pxe_enabled=True, bios_name=None),
            make_port(
                address="aa:04", pxe_enabled=True, bios_name="NIC.Integrated.1-2"
            ),
        ],
    )
    mocker.patch(
        "understack_workflows.ironic.client.get_ironic_client",
        return_value=fake_ironic,
    )

    result = enroll_server.ironic_node.pxe_enabled_bios_name(cast(Node, node))

    assert result == "NIC.Integrated.1-1"
    fake_ironic.port.list.assert_called_once_with(node="node-abc", detail=True)


def test_get_lldp_connected_interfaces_absent_from_lldp():
    interfaces = [
        NodeInterface(
            name="NIC.Embedded.2-1-1", mac_address=random_mac(), speed_mbps=0
        ),
    ]

    result = get_lldp_connected_interfaces(interfaces, parsed_lldp={})

    assert result == []


@pytest.mark.parametrize("runbooks", [[], ["first", "second"]])
def test_post_inspection_runbook_order(mocker, runbooks):
    node = SimpleNamespace(
        maintenance=False,
        uuid="node-123",
        name="Dell-ABC123",
        provision_state="manageable",
    )
    bmc = make_bmc(mocker)
    mocker.patch.object(enroll_server, "bmc_for_ip_address", return_value=bmc)
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    mocker.patch.object(enroll_server, "inspect_until_lldp", return_value={})
    mocker.patch.object(enroll_server.ironic_node, "inspect_out_of_band")
    mocker.patch.object(
        enroll_server.ironic_node, "pxe_enabled_bios_name", return_value="NIC.1"
    )
    events = MagicMock()
    for name in ("update_dell_bios_settings", "configure_raid"):
        events.attach_mock(mocker.patch.object(enroll_server, name), name)
    for name in ("run_post_inspection_runbook", "apply_firmware_updates", "transition"):
        events.attach_mock(mocker.patch.object(enroll_server.ironic_node, name), name)

    result = enroll_server.enroll(
        ip_address=bmc.ip_address,
        firmware_update=True,
        raid_configure=True,
        old_password=None,
        external_cmdb_id=None,
        post_inspection_runbooks=runbooks,
    )

    expected = [
        call.update_dell_bios_settings(bmc, pxe_interface="NIC.1"),
    ]
    expected.extend(
        call.run_post_inspection_runbook(node, runbook) for runbook in runbooks
    )
    expected.extend(
        [
            call.configure_raid(node, {}),
            call.apply_firmware_updates(node),
            call.transition(node, target_state="provide", expected_state="available"),
        ]
    )
    assert events.mock_calls == expected
    assert result == node.uuid


def test_post_inspection_runbook_uses_uuid_and_waits(mocker):
    client = mocker.patch.object(enroll_server.ironic_node, "IronicClient").return_value
    client.get_runbook.return_value = SimpleNamespace(
        uuid="runbook-123", traits=["CUSTOM_DELL", "CUSTOM_OTHER"], disable_ramdisk=True
    )
    client.get_node_traits.return_value = ["CUSTOM_DELL"]
    node = cast(Node, SimpleNamespace(uuid="node-123"))

    enroll_server.ironic_node.run_post_inspection_runbook(node, "post-inspection")

    client.get_runbook.assert_called_once_with("post-inspection")
    client.get_node_traits.assert_called_once_with(node.uuid)
    client.set_node_provision_state.assert_called_once_with(
        node.uuid,
        "clean",
        clean_steps=None,
        runbook="runbook-123",
        disable_ramdisk=None,
    )
    client.wait_for_node_provision_state.assert_called_once_with(
        node.uuid,
        "manageable",
        timeout=enroll_server.ironic_node.NODE_STATE_TIMEOUT_SECS,
    )


@pytest.mark.parametrize("traits", [[], ["CUSTOM_OTHER"], None])
def test_post_inspection_runbook_rejects_ineligible_node(mocker, traits):
    client = mocker.patch.object(enroll_server.ironic_node, "IronicClient").return_value
    client.get_runbook.return_value = SimpleNamespace(uuid="runbook-123", traits=traits)
    client.get_node_traits.return_value = ["CUSTOM_DELL"]
    node = cast(Node, SimpleNamespace(uuid="node-123"))
    client.get_node.return_value = SimpleNamespace(
        maintenance=False, provision_state="manageable"
    )

    with pytest.raises(ValueError, match=r"traits metadata|matching node trait"):
        enroll_server.run_post_inspection_runbooks(node, ["first", "second"])

    client.get_runbook.assert_called_once_with("first")
    client.set_node_provision_state.assert_not_called()


def test_post_inspection_runbooks_reject_missing_runbook(mocker):
    client = mocker.patch.object(enroll_server.ironic_node, "IronicClient").return_value
    client.get_runbook.side_effect = ironic_exceptions.NotFound()
    client.get_node.return_value = SimpleNamespace(
        maintenance=False, provision_state="manageable"
    )
    node = cast(Node, SimpleNamespace(uuid="node-123"))

    with pytest.raises(ironic_exceptions.NotFound):
        enroll_server.run_post_inspection_runbooks(node, ["first", "second"])

    client.get_runbook.assert_called_once_with("first")
    client.set_node_provision_state.assert_not_called()


def test_post_inspection_runbook_failure_propagates(mocker):
    client = mocker.patch.object(enroll_server.ironic_node, "IronicClient").return_value
    client.get_runbook.return_value = SimpleNamespace(
        uuid="runbook-123", traits=["CUSTOM_DELL"]
    )
    client.get_node_traits.return_value = ["CUSTOM_DELL"]
    client.wait_for_node_provision_state.side_effect = RuntimeError("clean failed")
    node = cast(Node, SimpleNamespace(uuid="node-123"))

    with pytest.raises(RuntimeError, match="clean failed"):
        enroll_server.ironic_node.run_post_inspection_runbook(node, "post-inspection")


def test_post_inspection_runbook_cli(mocker):
    mocker.patch(
        "sys.argv",
        [
            "enroll-server",
            "--ip-address",
            "10.0.0.10",
            "--post-inspection-runbooks",
            '["first", "second"]',
        ],
    )
    mocker.patch.object(enroll_server.helpers, "setup_logger")
    enroll = mocker.patch.object(enroll_server, "enroll")

    enroll_server.main()

    assert enroll.call_args.kwargs["post_inspection_runbooks"] == ["first", "second"]


@pytest.mark.parametrize(
    "value", ["invalid", '"first"', "{}", "null", "[null]", "[1]", '[""]', '[" "]']
)
def test_post_inspection_runbooks_reject_invalid_cli(value):
    with pytest.raises(argparse.ArgumentTypeError, match="JSON array"):
        enroll_server.parse_runbooks(value)


@pytest.mark.parametrize(
    ("state", "maintenance", "fault", "reason", "failure", "expected_error"),
    [
        ("manageable", False, None, None, None, "runbook failed"),
        ("clean failed", False, None, None, None, None),
        ("clean failed", False, None, None, "manage", "manage failed"),
        (
            "clean failed",
            True,
            "clean failure",
            "runbook failed",
            None,
            "runbook failed",
        ),
        ("clean failed", True, None, "operator hold", None, "runbook failed"),
        (
            "clean failed",
            True,
            "clean failure",
            "operator hold",
            None,
            "runbook failed",
        ),
        ("clean failed", True, "clean failure", None, None, "runbook failed"),
        ("manageable", True, None, "operator hold", None, "runbook failed"),
        ("cleaning", False, None, None, None, "runbook failed"),
        ("clean wait", False, None, None, None, "runbook failed"),
        ("servicing", False, None, None, None, "runbook failed"),
        ("service failed", False, None, None, None, "runbook failed"),
    ],
)
def test_post_inspection_runbook_failure_handling(
    mocker, caplog, state, maintenance, fault, reason, failure, expected_error
):
    current = SimpleNamespace(
        uuid="node-123",
        provision_state=state,
        maintenance=maintenance,
        fault=fault,
        maintenance_reason=reason,
        last_error="runbook failed",
    )
    mocker.patch.object(enroll_server.ironic_node, "refresh", return_value=current)
    set_maintenance = mocker.patch.object(enroll_server.ironic_node, "set_maintenance")
    node = SimpleNamespace(
        maintenance=False,
        uuid="node-123",
        name="Dell-ABC123",
        provision_state="manageable",
    )
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    mocker.patch.object(enroll_server, "inspect_until_lldp", return_value={})
    mocker.patch.object(enroll_server.ironic_node, "inspect_out_of_band")
    mocker.patch.object(
        enroll_server.ironic_node, "pxe_enabled_bios_name", return_value="NIC.1"
    )
    mocker.patch.object(enroll_server, "update_dell_bios_settings")

    events = MagicMock()
    mocker.patch.object(
        enroll_server.ironic_node, "run_post_inspection_runbook", events.runbook
    )
    events.runbook.side_effect = [
        ironic_exc.StateTransitionFailed("runbook failed"),
        None,
        None,
    ]
    mocker.patch.object(enroll_server.ironic_node, "clear_maintenance", events.clear)
    mocker.patch.object(enroll_server.ironic_node, "transition", events.transition)
    if failure == "manage":
        events.transition.side_effect = RuntimeError("manage failed")
    raid = mocker.patch.object(enroll_server, "configure_raid")
    firmware = mocker.patch.object(enroll_server.ironic_node, "apply_firmware_updates")

    def run_enrollment():
        return enroll_server.enroll(
            ip_address="10.0.0.10",
            firmware_update=True,
            raid_configure=True,
            old_password=None,
            external_cmdb_id=None,
            post_inspection_runbooks=["first", "second"],
        )

    if expected_error:
        expected_type = (
            RuntimeError
            if maintenance or failure == "manage"
            else ironic_exc.StateTransitionFailed
        )
        with pytest.raises(expected_type, match=expected_error):
            run_enrollment()
        raid.assert_not_called()
        firmware.assert_not_called()
        if current.maintenance:
            set_maintenance.assert_not_called()
            assert current.maintenance_reason == reason
            assert current.fault == fault
        elif state in ("cleaning", "clean wait", "servicing"):
            set_maintenance.assert_not_called()
        else:
            set_maintenance.assert_called_once_with(node, f"enroll: {expected_error}")
    else:
        assert run_enrollment() == node.uuid
        set_maintenance.assert_not_called()
        raid.assert_called_once_with(node, {})
        firmware.assert_called_once_with(node)

    expected = [call.runbook(node, "first")]
    if state == "clean failed" and not maintenance:
        expected.append(
            call.transition(current, target_state="manage", expected_state="manageable")
        )
    if not expected_error:
        expected.extend(
            [
                call.runbook(node, "first"),
                call.runbook(node, "second"),
                call.transition(
                    node, target_state="provide", expected_state="available"
                ),
            ]
        )
    assert events.mock_calls == expected
    failure_logs = [
        record
        for record in caplog.records
        if "Post-inspection runbook first failed" in record.getMessage()
    ]
    assert len(failure_logs) == 1
    assert failure_logs[0].levelname == "ERROR"
    assert failure_logs[0].exc_info is not None
    assert "node-123" in failure_logs[0].getMessage()


def test_runbook_failure_preserves_operator_maintenance_without_reason(mocker):
    node = cast(Node, SimpleNamespace(uuid="node-123"))
    current = SimpleNamespace(maintenance=False)

    def fail_runbook(*args):
        # An operator enables maintenance without a reason while cleaning runs.
        current.maintenance = True
        current.maintenance_reason = None
        # Ironic then records the cleaning failure, filling the empty reason.
        current.provision_state = "clean failed"
        current.fault = "clean failure"
        current.last_error = "runbook failed"
        current.maintenance_reason = current.last_error
        raise ironic_exc.StateTransitionFailed("runbook failed")

    runbook = mocker.patch.object(
        enroll_server.ironic_node,
        "run_post_inspection_runbook",
        side_effect=fail_runbook,
    )
    mocker.patch.object(enroll_server.ironic_node, "refresh", return_value=current)
    clear = mocker.patch.object(enroll_server.ironic_node, "clear_maintenance")
    manage = mocker.patch.object(enroll_server.ironic_node, "make_manageable")

    with pytest.raises(RuntimeError, match="runbook failed"):
        enroll_server.run_post_inspection_runbooks(node, ["first", "second"])

    runbook.assert_called_once_with(node, "first")
    clear.assert_not_called()
    manage.assert_not_called()
    assert current.maintenance is True


def test_main_emits_node_uuid_only_after_success(mocker, tmp_path):
    output = tmp_path / "node-uuid"
    mocker.patch(
        "sys.argv",
        [
            "enroll-server",
            "--ip-address",
            "192.0.2.1",
            "--node-uuid-output",
            str(output),
        ],
    )
    mocker.patch.object(enroll_server.helpers, "setup_logger")
    enroll = mocker.patch.object(enroll_server, "enroll", return_value="node-123")
    enroll_server.main()
    assert output.read_text() == "node-123\n"
    output.unlink()
    enroll.side_effect = RuntimeError("enrollment failed")
    with pytest.raises(RuntimeError, match="enrollment failed"):
        enroll_server.main()
    assert not output.exists()


@pytest.mark.parametrize("state", ["active", "available"])
def test_enroll_refuses_ineligible_node_without_maintenance(mocker, state):
    node = SimpleNamespace(maintenance=False, uuid="node-123", provision_state=state)
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    maintenance = mocker.patch.object(enroll_server.ironic_node, "set_maintenance")
    update = mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    manageable = mocker.patch.object(enroll_server.ironic_node, "make_manageable")

    with pytest.raises(Exception, match="Re-enroll cannot proceed"):
        enroll_server.enroll("10.0.0.10", False, False, None, None, [])

    maintenance.assert_not_called()
    update.assert_not_called()
    manageable.assert_not_called()


def test_manageable_failure_records_reason_and_preserves_error(mocker):
    node = SimpleNamespace(maintenance=False, uuid="node-123", provision_state="enroll")
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    mocker.patch.object(
        enroll_server.ironic_node, "make_manageable", side_effect=RuntimeError("failed")
    )
    maintenance = mocker.patch.object(enroll_server.ironic_node, "set_maintenance")
    mocker.patch.object(
        enroll_server.ironic_node,
        "refresh",
        return_value=SimpleNamespace(provision_state="enroll", maintenance=False),
    )

    with pytest.raises(RuntimeError, match="failed"):
        enroll_server.enroll("10.0.0.10", False, False, None, None, [])
    maintenance.assert_called_once_with(node, "enroll: failed")


def test_update_failure_records_reason_and_stops_enrollment(mocker):
    node = SimpleNamespace(
        maintenance=False, uuid="node-123", provision_state="manageable"
    )
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(
        enroll_server.ironic_node,
        "update_ironic_node",
        side_effect=RuntimeError("update failed"),
    )
    maintenance = mocker.patch.object(enroll_server.ironic_node, "set_maintenance")
    mocker.patch.object(
        enroll_server.ironic_node,
        "refresh",
        return_value=SimpleNamespace(provision_state="manageable", maintenance=False),
    )
    destructive_enroll = mocker.patch.object(enroll_server, "do_destructive_enroll")

    with pytest.raises(enroll_server.NodeUpdateError) as excinfo:
        enroll_server.enroll("10.0.0.10", False, False, None, None, [])

    # The original error is kept for the logs, but only a generic reason is
    # recorded on the node.
    assert str(excinfo.value.__cause__) == "update failed"
    maintenance.assert_called_once_with(
        node,
        "enroll: failed to update Ironic node node-123 attributes (RuntimeError), "
        "see workflow logs",
    )
    destructive_enroll.assert_not_called()


def test_maintenance_failure_does_not_hide_enrollment_error(mocker):
    node = SimpleNamespace(maintenance=False, uuid="node-123", provision_state="enroll")
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    mocker.patch.object(
        enroll_server.ironic_node, "make_manageable", side_effect=ValueError("original")
    )
    mocker.patch.object(
        enroll_server.ironic_node,
        "set_maintenance",
        side_effect=RuntimeError("API error"),
    )

    with pytest.raises(ValueError, match="original"):
        enroll_server.enroll("10.0.0.10", False, False, None, None, [])


def test_maintenance_reason_is_prefixed_and_truncated():
    reason = enroll_server.maintenance_reason(RuntimeError("x" * 500))

    assert reason.startswith("enroll: x")
    assert len(reason) == 200


def test_maintenance_reason_without_message_uses_exception_type():
    assert enroll_server.maintenance_reason(RuntimeError()) == (
        "enroll: failed with RuntimeError"
    )


@pytest.mark.parametrize(
    ("state", "expected_order"),
    [
        ("enroll", ["update_ironic_node", "make_manageable"]),
        ("inspect failed", ["make_manageable", "update_ironic_node"]),
        ("clean failed", ["make_manageable", "update_ironic_node"]),
        ("manageable", ["make_manageable", "update_ironic_node"]),
    ],
)
def test_enroll_orders_update_and_manage_by_state(mocker, state, expected_order):
    node = SimpleNamespace(
        maintenance=False, uuid="node-123", name="Dell-ABC123", provision_state=state
    )
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    order = MagicMock()
    mocker.patch.object(
        enroll_server.ironic_node, "make_manageable", order.make_manageable
    )
    mocker.patch.object(
        enroll_server.ironic_node, "update_ironic_node", order.update_ironic_node
    )
    mocker.patch.object(
        enroll_server, "do_destructive_enroll", order.do_destructive_enroll
    )

    enroll_server.enroll("10.0.0.10", False, False, None, None, [])

    assert [c[0] for c in order.mock_calls] == [
        *expected_order,
        "do_destructive_enroll",
    ]


@pytest.mark.parametrize("state", ["enroll", "clean failed", "manageable"])
def test_enroll_clears_maintenance_before_touching_node(mocker, state):
    node = SimpleNamespace(
        uuid="node-123",
        name="Dell-ABC123",
        provision_state=state,
        maintenance=True,
        maintenance_reason="enroll: previous failure",
    )
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    order = MagicMock()
    for name in ("clear_maintenance", "make_manageable", "update_ironic_node"):
        mocker.patch.object(enroll_server.ironic_node, name, getattr(order, name))
    mocker.patch.object(
        enroll_server, "do_destructive_enroll", order.do_destructive_enroll
    )

    enroll_server.enroll("10.0.0.10", False, False, None, None, [])

    assert order.mock_calls[0] == call.clear_maintenance(node)
    assert [c[0] for c in order.mock_calls].count("clear_maintenance") == 1


@pytest.mark.parametrize("reason", ["operator: bad DIMM", "", None])
def test_enroll_refuses_node_in_someone_elses_maintenance(mocker, reason):
    node = SimpleNamespace(
        uuid="node-123",
        name="Dell-ABC123",
        provision_state="manageable",
        maintenance=True,
        maintenance_reason=reason,
    )
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    clear = mocker.patch.object(enroll_server.ironic_node, "clear_maintenance")
    maintenance = mocker.patch.object(enroll_server.ironic_node, "set_maintenance")
    update = mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    manageable = mocker.patch.object(enroll_server.ironic_node, "make_manageable")
    destructive_enroll = mocker.patch.object(enroll_server, "do_destructive_enroll")

    with pytest.raises(Exception, match="should clear maintenance mode"):
        enroll_server.enroll("10.0.0.10", False, False, None, None, [])

    clear.assert_not_called()
    maintenance.assert_not_called()
    update.assert_not_called()
    manageable.assert_not_called()
    destructive_enroll.assert_not_called()


def test_enroll_does_not_clear_maintenance_when_not_set(mocker):
    node = SimpleNamespace(
        uuid="node-123",
        name="Dell-ABC123",
        provision_state="manageable",
        maintenance=False,
    )
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "make_manageable")
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    mocker.patch.object(enroll_server, "do_destructive_enroll")
    clear = mocker.patch.object(enroll_server.ironic_node, "clear_maintenance")

    enroll_server.enroll("10.0.0.10", False, False, None, None, [])

    clear.assert_not_called()


def _enroll_timing_out_in_provide(mocker, state_after_timeout):
    """Run enroll where the final "provide" wait times out.

    Exercises the real transition() and refresh() against a fake Ironic whose
    wait_for_node_provision_state raises like ironicclient does on timeout.
    """
    node = SimpleNamespace(
        maintenance=False,
        uuid="node-123",
        name="Dell-ABC123",
        provision_state="manageable",
    )
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "make_manageable")
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    client = mocker.patch.object(enroll_server.ironic_node, "IronicClient").return_value
    client.wait_for_node_provision_state.side_effect = (
        ironic_exc.StateTransitionTimeout("timed out waiting for available")
    )
    client.get_node.return_value = SimpleNamespace(
        uuid=node.uuid, provision_state=state_after_timeout, maintenance=False
    )
    mocker.patch.object(
        enroll_server,
        "do_destructive_enroll",
        side_effect=lambda *args: enroll_server.ironic_node.transition(
            cast(Node, node), target_state="provide", expected_state="available"
        ),
    )
    maintenance = mocker.patch.object(enroll_server.ironic_node, "set_maintenance")

    with pytest.raises(ironic_exc.StateTransitionTimeout):
        enroll_server.enroll("10.0.0.10", False, False, None, None, [])

    client.get_node.assert_called_once_with(
        node.uuid, fields=["provision_state", "maintenance"]
    )
    return node, maintenance


@pytest.mark.parametrize("state", ["clean wait", "cleaning"])
def test_timeout_while_still_in_progress_does_not_set_maintenance(mocker, state):
    _, maintenance = _enroll_timing_out_in_provide(mocker, state)

    maintenance.assert_not_called()


def test_timeout_after_cleaning_failed_sets_maintenance(mocker):
    node, maintenance = _enroll_timing_out_in_provide(mocker, "clean failed")

    maintenance.assert_called_once_with(node, "enroll: timed out waiting for available")


def test_refresh_failure_skips_maintenance_and_preserves_error(mocker):
    node = SimpleNamespace(
        maintenance=False, uuid="node-123", provision_state="manageable"
    )
    mocker.patch.object(enroll_server, "bmc_for_ip_address")
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(enroll_server.ironic_node, "make_manageable")
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    mocker.patch.object(
        enroll_server, "do_destructive_enroll", side_effect=ValueError("original")
    )
    mocker.patch.object(
        enroll_server.ironic_node, "refresh", side_effect=RuntimeError("API error")
    )
    maintenance = mocker.patch.object(enroll_server.ironic_node, "set_maintenance")

    with pytest.raises(ValueError, match="original"):
        enroll_server.enroll("10.0.0.10", False, False, None, None, [])

    maintenance.assert_not_called()


# Characters that JSON, repr and URL encoding all escape differently.
BMC_PASSWORD = "n3w\"P\\a$s w/rd'&é"
OLD_BMC_PASSWORD = "old-Secret-123"


def _password_forms(password):
    """Ways the password could appear in an error message."""
    return {
        password,
        json.dumps(password)[1:-1],
        json.dumps(password, ensure_ascii=False)[1:-1],
        repr(password)[1:-1],
        quote(password, safe=""),
    }


def _enroll_with_bmc_password(mocker, **failure):
    """Run enroll with a real BMC password and return the recorded reason."""
    node = SimpleNamespace(maintenance=False, uuid="node-123", provision_state="enroll")
    bmc = make_bmc(mocker)
    bmc.password = BMC_PASSWORD
    mocker.patch.object(enroll_server, "bmc_for_ip_address", return_value=bmc)
    mocker.patch.object(
        enroll_server, "initialize_bmc", return_value=make_device_info()
    )
    mocker.patch.object(enroll_server.ironic_node, "find_or_create", return_value=node)
    mocker.patch.object(
        enroll_server.ironic_node,
        "refresh",
        return_value=SimpleNamespace(provision_state="manageable", maintenance=False),
    )
    mocker.patch.object(enroll_server.ironic_node, "make_manageable")
    mocker.patch.object(enroll_server, "do_destructive_enroll")
    mocker.patch.object(enroll_server.ironic_node, "update_ironic_node")
    for name, exc in failure.items():
        target = (
            enroll_server
            if name == "do_destructive_enroll"
            else enroll_server.ironic_node
        )
        mocker.patch.object(target, name, side_effect=exc)
    maintenance = mocker.patch.object(enroll_server.ironic_node, "set_maintenance")

    with pytest.raises(Exception):  # noqa: B017, PT011
        enroll_server.enroll("10.0.0.10", False, False, OLD_BMC_PASSWORD, None, [])

    maintenance.assert_called_once()
    return maintenance.call_args.args[1]


def _assert_no_password(reason):
    for password in (BMC_PASSWORD, OLD_BMC_PASSWORD):
        for form in _password_forms(password):
            assert form not in reason


def test_update_failure_echoing_patch_does_not_leak_password(mocker):
    # As if Ironic rejected the patch and echoed it back in the error.
    patch = [
        {"op": "add", "path": "/driver_info/redfish_password", "value": BMC_PASSWORD}
    ]
    error = ironic_exceptions.BadRequest(f"Invalid patch {json.dumps(patch)}")

    reason = _enroll_with_bmc_password(mocker, update_ironic_node=error)

    _assert_no_password(reason)
    assert reason.startswith("enroll: failed to update Ironic node node-123")


@pytest.mark.parametrize(
    "message",
    [f"raw {BMC_PASSWORD}", f"login failed for {OLD_BMC_PASSWORD}"]
    + [f"encoded {form} here" for form in _password_forms(BMC_PASSWORD)],
)
@pytest.mark.parametrize("failing", ["make_manageable", "do_destructive_enroll"])
def test_other_failures_scrub_bmc_passwords_from_reason(mocker, failing, message):
    reason = _enroll_with_bmc_password(mocker, **{failing: RuntimeError(message)})

    _assert_no_password(reason)
    assert enroll_server.REDACTED in reason


def test_password_straddling_truncation_point_is_scrubbed():
    # Without scrubbing first, the password would be cut at the 200 char limit,
    # leaving a prefix that no longer matches the full password.
    prefix = "x" * (
        enroll_server.MAINTENANCE_REASON_MAX_LENGTH
        - len(enroll_server.MAINTENANCE_REASON_PREFIX)
        - 3
    )
    reason = enroll_server.maintenance_reason(
        RuntimeError(prefix + BMC_PASSWORD), [BMC_PASSWORD]
    )

    assert BMC_PASSWORD[:3] not in reason[len(prefix) :]
    assert reason.endswith(enroll_server.REDACTED[:3])


def test_maintenance_reason_ignores_empty_secrets():
    reason = enroll_server.maintenance_reason(RuntimeError("boom"), [None, ""])

    assert reason == "enroll: boom"


def test_non_cleaning_error_is_not_recovered_from_clean_failed(mocker):
    node = cast(Node, SimpleNamespace(uuid="node-123"))
    mocker.patch.object(
        enroll_server.ironic_node,
        "run_post_inspection_runbook",
        side_effect=ValueError("no matching node trait"),
    )
    refresh = mocker.patch.object(enroll_server.ironic_node, "refresh")
    manage = mocker.patch.object(enroll_server.ironic_node, "make_manageable")

    with pytest.raises(ValueError, match="no matching node trait"):
        enroll_server.run_post_inspection_runbooks(node, ["first"])

    refresh.assert_not_called()
    manage.assert_not_called()


def test_runbook_retry_failure_stops_enrollment(mocker):
    node = cast(Node, SimpleNamespace(uuid="node-123"))
    runbook = mocker.patch.object(
        enroll_server.ironic_node,
        "run_post_inspection_runbook",
        side_effect=ironic_exc.StateTransitionFailed("again"),
    )
    mocker.patch.object(
        enroll_server.ironic_node,
        "refresh",
        return_value=SimpleNamespace(maintenance=False, provision_state="clean failed"),
    )
    mocker.patch.object(enroll_server.ironic_node, "make_manageable")

    with pytest.raises(ironic_exc.StateTransitionFailed, match="again"):
        enroll_server.run_post_inspection_runbooks(node, ["first", "second"])

    assert runbook.call_count == 2


def test_runbook_failure_survives_refresh_error(mocker):
    node = cast(Node, SimpleNamespace(uuid="node-123"))
    mocker.patch.object(
        enroll_server.ironic_node,
        "run_post_inspection_runbook",
        side_effect=ironic_exc.StateTransitionFailed("runbook failed"),
    )
    mocker.patch.object(
        enroll_server.ironic_node, "refresh", side_effect=RuntimeError("API down")
    )

    with pytest.raises(ironic_exc.StateTransitionFailed, match="runbook failed"):
        enroll_server.run_post_inspection_runbooks(node, ["first"])


def test_runbook_retry_failure_with_maintenance_gives_operator_message(mocker):
    node = cast(Node, SimpleNamespace(uuid="node-123"))
    runbook = mocker.patch.object(
        enroll_server.ironic_node,
        "run_post_inspection_runbook",
        side_effect=ironic_exc.StateTransitionFailed("again"),
    )
    mocker.patch.object(
        enroll_server.ironic_node,
        "refresh",
        side_effect=[
            SimpleNamespace(maintenance=False, provision_state="clean failed"),
            SimpleNamespace(maintenance=True, provision_state="clean failed"),
        ],
    )
    mocker.patch.object(enroll_server.ironic_node, "make_manageable")

    with pytest.raises(RuntimeError, match="clear maintenance"):
        enroll_server.run_post_inspection_runbooks(node, ["first", "second"])

    assert runbook.call_count == 2


def _lldp_inventory(connected: bool) -> dict:
    """Inventory as stored by redfish inspection, with or without LLDP."""
    return make_node_inventory(
        connected_interface_names=["NIC.Integrated.1-1"] if connected else []
    )


@pytest.fixture
def lldp_loop(mocker):
    """Mock the Ironic calls made by inspect_until_lldp."""
    node = SimpleNamespace(uuid="node-123", provision_state="manageable")
    current = SimpleNamespace(
        uuid="node-123",
        provision_state="manageable",
        maintenance=False,
        maintenance_reason=None,
        last_error=None,
    )
    m = SimpleNamespace(
        node=node,
        current=current,
        power_on=mocker.patch.object(
            enroll_server.ironic_node, "power_on_parked", return_value=True
        ),
        inspect=mocker.patch.object(enroll_server.ironic_node, "inspect_out_of_band"),
        inventory=mocker.patch.object(enroll_server.ironic_node, "get_node_inventory"),
        refresh=mocker.patch.object(
            enroll_server.ironic_node, "refresh", return_value=current
        ),
        manage=mocker.patch.object(enroll_server.ironic_node, "make_manageable"),
        clock=mocker.patch.object(enroll_server.time, "monotonic", return_value=0),
    )
    return m


def test_inspect_until_lldp_first_time(lldp_loop, no_sleep):
    lldp_loop.inventory.return_value = _lldp_inventory(connected=True)

    result = enroll_server.inspect_until_lldp(lldp_loop.node)

    assert result == lldp_loop.inventory.return_value
    lldp_loop.power_on.assert_called_once_with(lldp_loop.node)
    lldp_loop.inspect.assert_called_once()
    no_sleep.assert_not_called()


def test_inspect_until_lldp_ignores_bmc_neighbour(lldp_loop):
    """The iDRAC's own LLDP neighbour doesn't count as the server's."""
    inventory = _lldp_inventory(connected=False)
    inventory["plugin_data"]["parsed_lldp"] = {
        "iDRAC.Embedded.1": {"switch_chassis_id": "aa:bb", "switch_port_id": "Gi1/0/1"}
    }
    lldp_loop.inventory.side_effect = [inventory, _lldp_inventory(connected=True)]

    enroll_server.inspect_until_lldp(lldp_loop.node)

    assert lldp_loop.inspect.call_count == 2


def test_inspect_until_lldp_waits_for_lldp(lldp_loop, no_sleep):
    lldp_loop.inventory.side_effect = [
        _lldp_inventory(connected=False),
        _lldp_inventory(connected=False),
        _lldp_inventory(connected=True),
    ]

    enroll_server.inspect_until_lldp(lldp_loop.node)

    assert lldp_loop.inspect.call_count == 3
    assert no_sleep.call_args_list == [
        call(enroll_server.LLDP_RETRY_DELAY_SECS),
        call(enroll_server.LLDP_RETRY_DELAY_SECS),
    ]
    # The node is re-checked before each retry.
    assert lldp_loop.refresh.call_count == 2


def test_inspect_until_lldp_times_out(lldp_loop):
    lldp_loop.inventory.return_value = _lldp_inventory(connected=False)
    lldp_loop.clock.side_effect = [0, 0, enroll_server.LLDP_TIMEOUT_SECS]

    with pytest.raises(enroll_server.LldpTimeoutError, match="no LLDP neighbours"):
        enroll_server.inspect_until_lldp(lldp_loop.node)

    assert lldp_loop.inspect.call_count == 2


def test_inspect_until_lldp_stops_if_maintenance_set(lldp_loop):
    """E.g. Ironic set maintenance after a power failure: don't clear it."""
    lldp_loop.inventory.return_value = _lldp_inventory(connected=False)
    lldp_loop.current.maintenance = True
    lldp_loop.current.maintenance_reason = "power failure"

    with pytest.raises(RuntimeError, match=r"maintenance.*power failure"):
        enroll_server.inspect_until_lldp(lldp_loop.node)

    lldp_loop.inspect.assert_called_once()


def test_inspect_until_lldp_retries_topology_error_once(lldp_loop, no_sleep):
    lldp_loop.inspect.side_effect = [ironic_exc.StateTransitionFailed("failed"), None]
    lldp_loop.current.provision_state = "inspect failed"
    lldp_loop.current.last_error = "Unexpected exception TopologyError during ..."
    lldp_loop.inventory.return_value = _lldp_inventory(connected=True)

    enroll_server.inspect_until_lldp(lldp_loop.node)

    assert lldp_loop.inspect.call_count == 2
    # Ironic refuses the inspect_interface reset in "inspect failed".
    lldp_loop.manage.assert_called_once_with(lldp_loop.current)
    no_sleep.assert_called_once_with(enroll_server.LLDP_RETRY_DELAY_SECS)


def test_inspect_until_lldp_repeated_topology_error_fails(lldp_loop):
    lldp_loop.inspect.side_effect = ironic_exc.StateTransitionFailed("failed")
    lldp_loop.current.last_error = "Unexpected exception TopologyError during ..."

    with pytest.raises(ironic_exc.StateTransitionFailed):
        enroll_server.inspect_until_lldp(lldp_loop.node)

    assert lldp_loop.inspect.call_count == 1 + enroll_server.TOPOLOGY_ERROR_RETRIES


def test_inspect_until_lldp_other_failure_not_retried(lldp_loop, no_sleep):
    """E.g. an unknown switch: waiting won't fix it."""
    lldp_loop.inspect.side_effect = ironic_exc.StateTransitionFailed("failed")
    lldp_loop.current.last_error = "LLDP shows interface(s) connected to unknown ..."

    with pytest.raises(ironic_exc.StateTransitionFailed):
        enroll_server.inspect_until_lldp(lldp_loop.node)

    lldp_loop.inspect.assert_called_once()
    lldp_loop.manage.assert_not_called()
    no_sleep.assert_not_called()
