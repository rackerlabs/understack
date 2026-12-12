from importlib.metadata import entry_points

import pytest
from ironic.common import exception
from oslo_utils import uuidutils

from ironic_understack.hooks.inspect_hook_node_name import InspectHookNodeName

INVENTORY = {
    "chassis": {"hostname": "f20-2-1.iad3", "mac_address": "c4:7e:e0:e4:10:7f"}
}


def _task(mocker, driver: str = "cisco_nxos", name: str | None = "enrolled-name"):
    node = mocker.Mock(uuid=uuidutils.generate_uuid(), driver=driver)
    node.name = name
    return mocker.Mock(node=node)


def test_renames_cisco_nxos_node_to_hostname(mocker):
    task = _task(mocker)

    InspectHookNodeName()(task, INVENTORY, {})

    assert task.node.name == "f20-2-1.iad3"
    task.node.save.assert_called_once_with()


def test_renames_unnamed_node(mocker):
    task = _task(mocker, name=None)

    InspectHookNodeName()(task, INVENTORY, {})

    assert task.node.name == "f20-2-1.iad3"


@pytest.mark.parametrize("driver", ["redfish", "idrac", "panos", "netdev"])
def test_other_drivers_are_left_alone(mocker, driver):
    task = _task(mocker, driver=driver, name="Dell-650WNM4")

    InspectHookNodeName()(task, INVENTORY, {})

    assert task.node.name == "Dell-650WNM4"
    task.node.save.assert_not_called()


def test_same_name_is_not_saved(mocker):
    task = _task(mocker, name="f20-2-1.iad3")

    InspectHookNodeName()(task, INVENTORY, {})

    task.node.save.assert_not_called()


@pytest.mark.parametrize(
    "inventory",
    [{}, {"chassis": {}}, {"chassis": None}, {"chassis": {"hostname": ""}}],
)
def test_no_hostname_keeps_name(mocker, inventory, caplog):
    task = _task(mocker)

    InspectHookNodeName()(task, inventory, {})

    assert task.node.name == "enrolled-name"
    task.node.save.assert_not_called()
    assert "No hostname" in caplog.text


def test_invalid_hostname_keeps_name(mocker, caplog):
    task = _task(mocker)

    InspectHookNodeName()(task, {"chassis": {"hostname": "bad name/1"}}, {})

    assert task.node.name == "enrolled-name"
    task.node.save.assert_not_called()
    assert "not a valid node name" in caplog.text


def test_duplicate_name_restores_old_name(mocker, caplog):
    task = _task(mocker)
    task.node.save.side_effect = exception.DuplicateName(name="f20-2-1.iad3")

    InspectHookNodeName()(task, INVENTORY, {})

    assert task.node.name == "enrolled-name"
    assert "another node has that name" in caplog.text


def test_entry_point():
    hooks = {e.name: e.value for e in entry_points(group="ironic.inspection.hooks")}
    assert hooks["node_name"] == (
        "ironic_understack.hooks.inspect_hook_node_name:InspectHookNodeName"
    )
