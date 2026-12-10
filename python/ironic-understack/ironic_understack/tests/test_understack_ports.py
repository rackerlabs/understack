"""Tests for the understack-ports inspection hook.

The inventory and plugin_data here have the shape left by redfish (iDRAC)
inspection, not agent inspection: interfaces have only a name, MAC and speed,
MACs may be upper case, and parsed_lldp comes from the BMC, with no switch
name and possibly an entry for the BMC's own port.
"""

import logging

import ironic.objects
import pytest
from ironic.common import exception
from oslo_utils import uuidutils

from ironic_understack.hooks.understack_ports import UnderstackPortsHook
from ironic_understack.utils.vlan_group_name_convention import TopologyError

# load some metaprogramming normally taken care of during Ironic initialization:
ironic.objects.register_all()

MODULE = "ironic_understack.hooks.understack_ports"

MAPPING = {
    "1": "network",
    "2": "network",
    "1f": "storage",
    "2f": "storage",
    "-1d": "bmc",
}

# Switch nodes (driver cisco_nxos) with the chassis MAC that an inspection
# rule copied into extra.
SWITCHES = {
    "f20-3-1.iad3": "aa:00:00:00:01:01",
    "f20-3-2.iad3": "aa:00:00:00:01:02",
    "f20-3-1f.iad3": "aa:00:00:00:01:1f",
    "f20-3-2f.iad3": "AA:00:00:00:01:2F",  # stored differently, still matches
}

_INVENTORY = {
    "interfaces": [
        {"mac_address": "11:11:11:11:11:11", "name": "NIC.Integrated.1-1-1"},
        {"mac_address": "22:22:22:22:22:22", "name": "NIC.Integrated.1-2-1"},
        {"mac_address": "33:33:33:33:33:33", "name": "NIC.Slot.1-1-1"},
        {"mac_address": "44:44:44:44:44:44", "name": "NIC.Slot.1-2-1"},
    ],
}


def _all_interfaces(inventory):
    return {
        i["name"]: {
            "name": i["name"],
            "mac_address": i["mac_address"],
            "pxe_enabled": False,
            "ipv6_address": None,
        }
        for i in inventory["interfaces"]
    }


_PLUGIN_DATA = {
    "all_interfaces": _all_interfaces(_INVENTORY),
    "parsed_lldp": {
        # The BMC's own port: not a node interface, so ignored.
        "iDRAC.Embedded.1": {
            "switch_chassis_id": "bb:00:00:00:00:01",
            "switch_port_id": "Gi1/0/11",
        },
        "NIC.Integrated.1-1-1": {
            "switch_chassis_id": "aa:00:00:00:01:01",
            "switch_port_id": "Ethernet1/18",
        },
        "NIC.Integrated.1-2-1": {
            "switch_chassis_id": "aa:00:00:00:01:02",
            "switch_port_id": "Ethernet1/18",
        },
        "NIC.Slot.1-1-1": {
            "switch_chassis_id": "aa:00:00:00:01:1f",
            "switch_port_id": "Ethernet1/18",
        },
        "NIC.Slot.1-2-1": {
            "switch_chassis_id": "aa:00:00:00:01:2f",
            "switch_port_id": "Ethernet1/18",
        },
    },
}


def _make_task(mocker, traits=("CUSTOM_BMC_SWITCH", "bar")):
    node = mocker.Mock(
        id=1234,
        uuid=uuidutils.generate_uuid(),
        extra={},
        inspect_interface="idrac-redfish",
    )
    node.name = "Dell-CR1MB0"
    node.traits.get_trait_names.return_value = list(traits)
    return mocker.Mock(node=node, context=mocker.Mock())


def _make_port(mocker, mac, **kwargs):
    attrs = {
        "uuid": uuidutils.generate_uuid(),
        "address": mac,
        "extra": {},
        "pxe_enabled": False,
        "physical_network": None,
        "category": None,
        "local_link_connection": {},
    }
    attrs.update(kwargs)
    name = attrs.pop("name", "some-arbitrary-name")
    port = mocker.Mock(**attrs)
    port.name = name
    return port


def _make_switch(mocker, name, chassis_mac):
    switch = mocker.Mock(extra={"chassis_mac_address": chassis_mac})
    switch.name = name
    return switch


@pytest.fixture
def switches(mocker):
    return mocker.patch(
        f"{MODULE}.objects.Node.list",
        return_value=[_make_switch(mocker, n, m) for n, m in SWITCHES.items()],
    )


@pytest.fixture(autouse=True)
def switch_name_suffix(mocker):
    return mocker.patch(
        "ironic_understack.utils.switch_name.CONF.ironic_understack.switch_name_suffix",
        ".rackspace.net",
    )


@pytest.fixture
def trait_create(mocker):
    mocker.patch(
        f"{MODULE}.CONF.ironic_understack.switch_name_vlan_group_mapping", MAPPING
    )
    return mocker.patch(f"{MODULE}.objects.TraitList.create")


def _run(mocker, ports, inventory=_INVENTORY, plugin_data=_PLUGIN_DATA, task=None):
    task = task or _make_task(mocker)
    mocker.patch(f"{MODULE}.ironic_ports_for_node", return_value=ports)
    UnderstackPortsHook()(task, inventory, plugin_data)
    return task


def test_primary_network_port(mocker, switches, trait_create):
    port = _make_port(mocker, "11:11:11:11:11:11", physical_network="original_value")

    _run(mocker, [port])

    switches.assert_called_once_with(mocker.ANY, filters={"driver": "cisco_nxos"})
    assert port.local_link_connection == {
        "port_id": "Ethernet1/18",
        "switch_id": "aa:00:00:00:01:01",
        "switch_info": "f20-3-1.iad3.rackspace.net",
    }
    assert port.physical_network == "f20-3-network"
    assert port.category == "network"
    assert port.pxe_enabled is True
    assert port.name == "Dell-CR1MB0:NIC.Integrated.1-1-1"
    assert port.extra == {"bios_name": "NIC.Integrated.1-1-1"}
    port.save.assert_called_once()


def test_secondary_network_port_has_pxe_disabled(mocker, switches, trait_create):
    port = _make_port(mocker, "22:22:22:22:22:22", pxe_enabled=True)

    _run(mocker, [port])

    assert port.local_link_connection["switch_info"] == "f20-3-2.iad3.rackspace.net"
    assert port.physical_network == "f20-3-network"
    assert port.pxe_enabled is False


def test_storage_port(mocker, switches, trait_create):
    port = _make_port(mocker, "33:33:33:33:33:33", pxe_enabled=True)

    _run(mocker, [port])

    assert port.local_link_connection == {
        "port_id": "Ethernet1/18",
        "switch_id": "aa:00:00:00:01:1f",
        "switch_info": "f20-3-1f.iad3.rackspace.net",
    }
    assert port.physical_network == "f20-3-storage"
    assert port.category == "storage"
    assert port.pxe_enabled is False


def test_upper_case_inventory_macs_match_ports(mocker, switches, trait_create):
    """Redfish reports upper case MACs; Ironic stores ports in lower case."""
    inventory = {
        "interfaces": [
            {**i, "mac_address": i["mac_address"].replace("1", "A")}
            for i in _INVENTORY["interfaces"]
        ]
    }
    plugin_data = {**_PLUGIN_DATA, "all_interfaces": _all_interfaces(inventory)}
    port = _make_port(mocker, "aa:aa:aa:aa:aa:aa")

    _run(mocker, [port], inventory=inventory, plugin_data=plugin_data)

    assert port.extra == {"bios_name": "NIC.Integrated.1-1-1"}
    assert port.physical_network == "f20-3-network"


def test_non_realized_physnet_is_nulled(mocker, switches, trait_create):
    """A "-storage-appliance" physnet is nulled; only its category survives."""
    mocker.patch(
        f"{MODULE}.CONF.ironic_understack.switch_name_vlan_group_mapping",
        {
            "1": "network",
            "2": "network",
            "1f": "storage-appliance",
            "2f": "storage-appliance",
        },
    )
    port = _make_port(mocker, "33:33:33:33:33:33", physical_network="original_value")

    _run(mocker, [port])

    assert port.physical_network is None
    assert port.category == "appliance"


def test_unconnected_port_is_cleared(mocker, switches, trait_create):
    port = _make_port(
        mocker,
        "55:55:55:55:55:55",
        pxe_enabled=True,
        physical_network="f20-3-network",
        category="network",
        local_link_connection={"port_id": "Ethernet1/1"},
    )

    _run(mocker, [port])

    assert port.local_link_connection == {}
    assert port.physical_network is None
    assert port.category is None
    assert port.pxe_enabled is False


def test_node_traits_updated(mocker, switches, trait_create):
    task = _run(mocker, [_make_port(mocker, "11:11:11:11:11:11")])

    task.node.save.assert_called_once()
    trait_create.assert_called_once_with(
        task.context, 1234, {"CUSTOM_STORAGE_SWITCH", "CUSTOM_NETWORK_SWITCH", "bar"}
    )


def test_unknown_switch_fails_inspection(mocker, switches, trait_create):
    """A chassis ID with no matching switch node fails, changing no ports."""
    plugin_data = {
        **_PLUGIN_DATA,
        "parsed_lldp": {
            **_PLUGIN_DATA["parsed_lldp"],
            "NIC.Slot.1-2-1": {
                "switch_chassis_id": "cc:00:00:00:00:99",
                "switch_port_id": "Ethernet1/18",
            },
        },
    }
    connection = {"port_id": "Ethernet1/18", "switch_id": "aa:00:00:00:01:2f"}
    port = _make_port(
        mocker,
        "44:44:44:44:44:44",
        physical_network="f20-3-storage",
        local_link_connection=connection,
    )
    other = _make_port(mocker, "11:11:11:11:11:11")

    with pytest.raises(exception.HardwareInspectionFailure) as e:
        _run(mocker, [port, other], plugin_data=plugin_data)

    assert "NIC.Slot.1-2-1 (chassis cc:00:00:00:00:99, port Ethernet1/18)" in str(
        e.value
    )
    assert port.physical_network == "f20-3-storage"
    assert port.local_link_connection == connection
    port.save.assert_not_called()
    other.save.assert_not_called()
    trait_create.assert_not_called()


def test_switch_system_name_fallback(mocker, switches, trait_create):
    """Standard redfish LLDP may name the switch; used if the MAC is unknown."""
    plugin_data = {
        "all_interfaces": _PLUGIN_DATA["all_interfaces"],
        "parsed_lldp": {
            name: {
                **lldp,
                "switch_chassis_id": "cc:00:00:00:00:0" + str(n),
                "switch_system_name": switch,
            }
            for n, ((name, lldp), switch) in enumerate(
                zip(
                    list(_PLUGIN_DATA["parsed_lldp"].items())[1:], SWITCHES, strict=True
                )
            )
        },
    }
    port = _make_port(mocker, "11:11:11:11:11:11")

    _run(mocker, [port], plugin_data=plugin_data)

    assert port.local_link_connection["switch_info"] == "f20-3-1.iad3.rackspace.net"
    assert port.physical_network == "f20-3-network"


def test_invalid_topology_raises(mocker, switches, trait_create):
    """Only one network switch connected: inspection fails, as before."""
    plugin_data = {
        **_PLUGIN_DATA,
        "parsed_lldp": {
            k: v
            for k, v in _PLUGIN_DATA["parsed_lldp"].items()
            if k != "NIC.Integrated.1-2-1"
        },
    }

    with pytest.raises(TopologyError):
        _run(mocker, [_make_port(mocker, "11:11:11:11:11:11")], plugin_data=plugin_data)


@pytest.mark.parametrize(
    "parsed_lldp",
    [
        None,
        {},
        # Only the BMC has a neighbour (seen on real iDRAC inspection data).
        {
            "iDRAC.Embedded.1": {
                "switch_chassis_id": "bb:00:00:00:00:01",
                "switch_port_id": "Gi1/0/11",
            }
        },
    ],
)
def test_no_lldp_connections(mocker, switches, trait_create, caplog, parsed_lldp):
    """Without LLDP connections, existing connections are kept; no placeholder."""
    caplog.set_level(logging.DEBUG)
    plugin_data = {"all_interfaces": _PLUGIN_DATA["all_interfaces"]}
    if parsed_lldp is not None:
        plugin_data["parsed_lldp"] = parsed_lldp
    connected = _make_port(
        mocker,
        "11:11:11:11:11:11",
        pxe_enabled=True,
        physical_network="f20-1-network",
        local_link_connection={"port_id": "Ethernet1/19"},
    )
    new_port = _make_port(mocker, "22:22:22:22:22:22", pxe_enabled=True)
    other = _make_port(mocker, "33:33:33:33:33:33")

    _run(mocker, [connected, new_port, other], plugin_data=plugin_data)

    assert "No LLDP connections" in caplog.text
    assert connected.pxe_enabled is True
    assert connected.physical_network == "f20-1-network"
    assert connected.local_link_connection == {"port_id": "Ethernet1/19"}
    # The ports hook's PXE flag on a never-connected port is cleared...
    assert new_port.pxe_enabled is False
    # ...and no port is given the old "enrol" placeholder.
    assert other.pxe_enabled is False
    assert other.physical_network is None
    assert new_port.name == "Dell-CR1MB0:NIC.Integrated.1-2-1"
    trait_create.assert_not_called()


def test_removing_bios_name(mocker, switches, trait_create):
    """A port whose MAC is not in the inventory loses its bios_name."""
    port = _make_port(
        mocker,
        "66:66:66:66:66:66",
        extra={"bios_name": "old_name_no_longer_valid", "client-id": "x"},
        name="original-name",
    )

    _run(mocker, [port], plugin_data={"all_interfaces": {}})

    assert port.name == "original-name"
    assert port.extra == {"client-id": "x"}


@pytest.mark.parametrize(
    ("suffix", "switch_info"),
    [("", "f20-3-1.iad3"), (".Example.NET", "f20-3-1.iad3.example.net")],
)
def test_switch_name_suffix_is_configurable(
    mocker, switches, trait_create, switch_name_suffix, suffix, switch_info
):
    mocker.patch(
        "ironic_understack.utils.switch_name.CONF.ironic_understack.switch_name_suffix",
        suffix,
    )
    port = _make_port(mocker, "11:11:11:11:11:11")

    _run(mocker, [port])

    assert port.local_link_connection["switch_info"] == switch_info


def test_unchanged_port_is_not_saved(mocker, switches, trait_create):
    port = _make_port(mocker, "11:11:11:11:11:11")
    port.obj_what_changed.return_value = set()

    _run(mocker, [port])

    port.save.assert_not_called()


@pytest.mark.parametrize("inspect_interface", ["redfish", "redfish-understack"])
def test_lldp_ignored_for_generic_redfish(
    mocker, switches, trait_create, caplog, inspect_interface
):
    """Generic redfish LLDP can't be matched to interfaces: warn and ignore it."""
    task = _make_task(mocker)
    task.node.inspect_interface = inspect_interface
    port = _make_port(
        mocker,
        "11:11:11:11:11:11",
        pxe_enabled=True,
        physical_network="f20-3-network",
        local_link_connection={"port_id": "Ethernet1/9"},
    )

    _run(mocker, [port], task=task)

    assert f"inspect interface {inspect_interface}" in caplog.text
    switches.assert_not_called()
    trait_create.assert_not_called()
    assert port.local_link_connection == {"port_id": "Ethernet1/9"}
    assert port.physical_network == "f20-3-network"
    assert port.name == "Dell-CR1MB0:NIC.Integrated.1-1-1"


def test_no_ports(mocker, switches, trait_create, caplog):
    _run(mocker, [])

    assert "No baremetal ports" in caplog.text
    switches.assert_not_called()
