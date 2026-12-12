import logging
from importlib.metadata import entry_points

import ironic.objects
import pytest
from ironic.common import exception
from oslo_utils import uuidutils

from ironic_understack.conf import CONF
from ironic_understack.hooks import inspect_hook_lldp_switch_name
from ironic_understack.hooks.inspect_hook_lldp_switch_name import (
    InspectHookLldpSwitchName,
)
from ironic_understack.hooks.inspect_hook_lldp_switch_name import switch_names_by_mac

ironic.objects.register_all()

MODULE = "ironic_understack.hooks.inspect_hook_lldp_switch_name"

SWITCH_1_MAC = "c4:7e:e0:e4:10:7f"
SWITCH_2_MAC = "c4:7e:e0:e4:32:df"

# Shaped like idrac-redfish inspection of a Dell: an interface per NIC, and
# LLDP with only the chassis and port IDs (no system name).
INVENTORY = {
    "interfaces": [
        {"name": "NIC.Integrated.1-1", "mac_address": "6C:92:CF:83:7E:40"},
        {"name": "NIC.Slot.1-1", "mac_address": "6c:92:cf:70:75:80"},
    ]
}


def _plugin_data() -> dict[str, dict[str, dict[str, str | None]]]:
    return {
        "parsed_lldp": {
            "NIC.Integrated.1-1": {
                "switch_chassis_id": SWITCH_1_MAC.upper(),
                "switch_port_id": "Ethernet1/8",
            },
            "NIC.Slot.1-1": {
                "switch_chassis_id": SWITCH_2_MAC,
                "switch_port_id": "Ethernet1/8",
            },
        }
    }


def _switch(mocker, name, mac):
    properties = {"chassis_mac": mac} if mac else {}
    switch = mocker.Mock(uuid=uuidutils.generate_uuid(), properties=properties)
    switch.name = name
    return switch


def _port(mocker, address, llc=None):
    return mocker.Mock(
        uuid=uuidutils.generate_uuid(),
        address=address,
        local_link_connection=llc if llc is not None else {},
    )


@pytest.fixture
def task(mocker):
    node = mocker.Mock(id=1234, uuid=uuidutils.generate_uuid())
    return mocker.Mock(node=node, context=mocker.Mock())


@pytest.fixture
def node_list(mocker):
    return mocker.patch(
        f"{MODULE}.objects.Node.list",
        return_value=[
            _switch(mocker, "f20-2-1.iad3", SWITCH_1_MAC),
            _switch(mocker, "f20-2-2.iad3", SWITCH_2_MAC),
        ],
    )


@pytest.fixture
def ports(mocker):
    found = [
        _port(mocker, "6c:92:cf:83:7e:40"),
        _port(mocker, "6c:92:cf:70:75:80"),
    ]
    mocker.patch(f"{MODULE}.ironic_ports_for_node", return_value=found)
    return found


def test_depends_on_ports():
    assert InspectHookLldpSwitchName.dependencies == ["ports"]


def test_entry_point():
    hooks = {e.name: e.value for e in entry_points(group="ironic.inspection.hooks")}
    assert hooks["lldp-switch-name"] == (
        "ironic_understack.hooks.inspect_hook_lldp_switch_name"
        ":InspectHookLldpSwitchName"
    )


def test_sets_local_link_connection_from_switch_node(task, node_list, ports):
    plugin_data = _plugin_data()

    InspectHookLldpSwitchName()(task, INVENTORY, plugin_data)

    assert ports[0].local_link_connection == {
        "port_id": "Ethernet1/8",
        "switch_id": SWITCH_1_MAC,
        "switch_info": "f20-2-1.iad3",
    }
    assert ports[1].local_link_connection == {
        "port_id": "Ethernet1/8",
        "switch_id": SWITCH_2_MAC,
        "switch_info": "f20-2-2.iad3",
    }
    ports[0].save.assert_called_once_with()
    ports[1].save.assert_called_once_with()


def test_records_switch_name_in_lldp(task, node_list, ports):
    plugin_data = _plugin_data()

    InspectHookLldpSwitchName()(task, INVENTORY, plugin_data)

    lldp = plugin_data["parsed_lldp"]
    assert lldp["NIC.Integrated.1-1"]["switch_system_name"] == "f20-2-1.iad3"
    assert lldp["NIC.Slot.1-1"]["switch_system_name"] == "f20-2-2.iad3"


def test_reads_switch_nodes_once_by_driver(task, node_list, ports):
    InspectHookLldpSwitchName()(task, INVENTORY, _plugin_data())

    node_list.assert_called_once_with(
        task.context,
        filters={"driver": "cisco_nxos"},
        fields=["uuid", "name", "properties"],
    )


def test_uses_system_name_from_lldp_without_lookup(task, node_list, ports):
    plugin_data = _plugin_data()
    for lldp in plugin_data["parsed_lldp"].values():
        lldp["switch_system_name"] = "F20-2-9.iad3"

    InspectHookLldpSwitchName()(task, INVENTORY, plugin_data)

    node_list.assert_not_called()
    assert ports[0].local_link_connection["switch_info"] == "f20-2-9.iad3"


def test_suffix_is_configurable(task, node_list, ports):
    CONF.set_override("switch_name_suffix", ".example.net", group="ironic_understack")
    try:
        InspectHookLldpSwitchName()(task, INVENTORY, _plugin_data())
    finally:
        CONF.clear_override("switch_name_suffix", group="ironic_understack")

    assert ports[0].local_link_connection["switch_info"] == "f20-2-1.iad3.example.net"


def test_unknown_switch_leaves_port_alone(mocker, task, ports, caplog):
    caplog.set_level(logging.WARNING)
    mocker.patch(
        f"{MODULE}.objects.Node.list",
        return_value=[_switch(mocker, "f20-2-1.iad3", SWITCH_1_MAC)],
    )
    existing = {
        "port_id": "Ethernet1/8",
        "switch_id": SWITCH_2_MAC,
        "switch_info": "f20-2-2.iad3",
    }
    ports[1].local_link_connection = dict(existing)
    plugin_data = _plugin_data()

    InspectHookLldpSwitchName()(task, INVENTORY, plugin_data)

    assert ports[1].local_link_connection == existing
    ports[1].save.assert_not_called()
    assert "switch_system_name" not in plugin_data["parsed_lldp"]["NIC.Slot.1-1"]
    assert SWITCH_2_MAC in caplog.text
    # the other port is still named
    ports[0].save.assert_called_once_with()


def test_unchanged_connection_is_not_saved(task, node_list, ports):
    ports[0].local_link_connection = {
        "port_id": "Ethernet1/8",
        "switch_id": SWITCH_1_MAC,
        "switch_info": "f20-2-1.iad3",
    }

    InspectHookLldpSwitchName()(task, INVENTORY, _plugin_data())

    ports[0].save.assert_not_called()
    ports[1].save.assert_called_once_with()


def test_port_without_lldp_is_left_alone(mocker, task, node_list, ports):
    other = _port(mocker, "aa:bb:cc:dd:ee:ff", {"switch_info": "None"})
    ports.append(other)

    InspectHookLldpSwitchName()(task, INVENTORY, _plugin_data())

    assert other.local_link_connection == {"switch_info": "None"}
    other.save.assert_not_called()


def test_no_lldp_data_does_nothing(task, node_list, ports):
    InspectHookLldpSwitchName()(task, INVENTORY, {})

    node_list.assert_not_called()
    for port in ports:
        port.save.assert_not_called()


def test_lldp_without_chassis_or_port_id_is_skipped(task, node_list, ports):
    plugin_data = _plugin_data()
    del plugin_data["parsed_lldp"]["NIC.Integrated.1-1"]["switch_port_id"]
    plugin_data["parsed_lldp"]["NIC.Slot.1-1"]["switch_chassis_id"] = None

    InspectHookLldpSwitchName()(task, INVENTORY, plugin_data)

    for port in ports:
        port.save.assert_not_called()


def test_interface_missing_from_inventory_is_skipped(task, node_list, ports):
    inventory = {"interfaces": INVENTORY["interfaces"][1:]}

    InspectHookLldpSwitchName()(task, inventory, _plugin_data())

    ports[0].save.assert_not_called()
    ports[1].save.assert_called_once_with()


def test_port_save_failure_is_logged(task, node_list, ports, caplog):
    ports[0].save.side_effect = exception.IronicException("boom")

    InspectHookLldpSwitchName()(task, INVENTORY, _plugin_data())

    assert "boom" in caplog.text
    ports[1].save.assert_called_once_with()


class TestSwitchNamesByMac:
    def test_keyed_by_lower_case_mac(self, mocker):
        mocker.patch(
            f"{MODULE}.objects.Node.list",
            return_value=[_switch(mocker, "f20-2-1.iad3", SWITCH_1_MAC.upper())],
        )
        assert switch_names_by_mac(mocker.Mock()) == {SWITCH_1_MAC: "f20-2-1.iad3"}

    def test_skips_nodes_without_name_or_mac(self, mocker):
        mocker.patch(
            f"{MODULE}.objects.Node.list",
            return_value=[
                _switch(mocker, "f20-2-1.iad3", None),
                _switch(mocker, None, SWITCH_2_MAC),
            ],
        )
        assert switch_names_by_mac(mocker.Mock()) == {}

    def test_mac_on_two_switches_is_left_out(self, mocker, caplog):
        mocker.patch(
            f"{MODULE}.objects.Node.list",
            return_value=[
                _switch(mocker, "f20-2-1.iad3", SWITCH_1_MAC),
                _switch(mocker, "f20-2-9.iad3", SWITCH_1_MAC),
                _switch(mocker, "f20-2-2.iad3", SWITCH_2_MAC),
            ],
        )
        assert switch_names_by_mac(mocker.Mock()) == {SWITCH_2_MAC: "f20-2-2.iad3"}
        assert "More than one switch node" in caplog.text

    def test_queries_each_switch_driver(self, mocker):
        mocker.patch.object(inspect_hook_lldp_switch_name, "SWITCH_DRIVERS", ("a", "b"))
        node_list = mocker.patch(f"{MODULE}.objects.Node.list", return_value=[])
        switch_names_by_mac(mocker.Mock())
        assert [c.kwargs["filters"] for c in node_list.call_args_list] == [
            {"driver": "a"},
            {"driver": "b"},
        ]
