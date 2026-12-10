from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ironicclient.common.apiclient import exceptions as ironic_exceptions
from ironicclient.v1.node import Node

from understack_workflows import ironic_node


@pytest.mark.parametrize("state", ["enroll", "inspect failed", "manageable"])
def test_make_manageable(mocker, state):
    node = MagicMock(spec=Node, uuid="node-123", provision_state=state)
    transition = mocker.patch.object(ironic_node, "transition")

    ironic_node.make_manageable(node)

    if state == "manageable":
        transition.assert_not_called()
    else:
        transition.assert_called_once_with(
            node, target_state="manage", expected_state="manageable"
        )


@pytest.mark.parametrize(
    ("created", "maintenance"), [(True, False), (False, False), (False, True)]
)
def test_find_or_create_does_not_update_or_transition_node(
    mocker, created, maintenance
):
    node = SimpleNamespace(
        uuid="node-123",
        provision_state="enroll",
        maintenance=maintenance,
        maintenance_reason="operator hold" if maintenance else None,
    )
    client = mocker.patch.object(ironic_node, "IronicClient").return_value
    if created:
        client.get_node.side_effect = ironic_exceptions.NotFound()
        mocker.patch.object(ironic_node, "_create_ironic_node", return_value=node)
    else:
        client.get_node.return_value = node
    update = mocker.patch.object(ironic_node, "update_ironic_node")
    transition = mocker.patch.object(ironic_node, "transition")

    result = ironic_node.find_or_create(
        ironic_node.NodeAttributes(
            bmc=MagicMock(),
            name="server",
            manufacturer="Dell",
            external_cmdb_id=None,
        )
    )

    assert result is node
    update.assert_not_called()
    transition.assert_not_called()


def test_set_maintenance_uses_node_uuid_and_reason(mocker):
    node = MagicMock(spec=Node, uuid="node-123")
    client = mocker.patch.object(ironic_node, "IronicClient").return_value

    ironic_node.set_maintenance(node, "enrollment failed")

    client.client.node.set_maintenance.assert_called_once_with(
        "node-123", True, maint_reason="enrollment failed"
    )


def test_clear_maintenance_uses_node_uuid(mocker):
    node = MagicMock(spec=Node, uuid="node-123")
    client = mocker.patch.object(ironic_node, "IronicClient").return_value

    ironic_node.clear_maintenance(node)

    client.client.node.set_maintenance.assert_called_once_with("node-123", False)
