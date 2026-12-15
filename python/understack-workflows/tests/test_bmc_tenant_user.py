import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from openstack.exceptions import HttpException
from openstack.exceptions import NotFoundException

from understack_workflows.oslo_event import bmc_tenant_user

PROJECT = uuid.uuid4()


def _node(node_id, lessee):
    return SimpleNamespace(id=node_id, lessee=lessee)


@pytest.mark.parametrize(
    ("tags", "action"),
    [(["UNDERSTACK_BMC_TENANT_USER"], "configure"), ([], "remove")],
)
def test_reconciles_project_active_nodes(mocker, tags, action):
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    conn = MagicMock()
    conn.identity.get_project.return_value.tags = tags
    conn.baremetal.nodes.return_value = [
        # Ironic may store the lessee with or without dashes.
        _node("node-1", PROJECT.hex),
        _node("node-2", str(PROJECT)),
        _node("other-project", uuid.uuid4().hex),
        _node("no-lessee", None),
        # Ironic lessee is free-form; a non-UUID value must not stop reconcile.
        _node("bad-lessee", "not-a-uuid"),
    ]

    assert bmc_tenant_user.reconcile_project(conn, PROJECT.hex) == 0

    runbook = (
        "bmc-configure-tenant-user"
        if action == "configure"
        else "bmc-remove-tenant-users"
    )
    conn.baremetal.get_runbook.assert_called_once_with(runbook)
    conn.identity.get_project.assert_called_once_with(PROJECT.hex)
    conn.baremetal.nodes.assert_called_once_with(details=True, provision_state="active")
    save_output.assert_any_call("bmc_tenant_user_action", action)
    save_output.assert_any_call(
        "bmc_tenant_user_nodes", json.dumps(["node-1", "node-2"])
    )


@pytest.mark.parametrize("tags", [["UNDERSTACK_BMC_TENANT_USER"], []])
def test_site_without_runbook_does_not_schedule_nodes(mocker, tags):
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    conn = MagicMock()
    conn.identity.get_project.return_value.tags = tags
    conn.baremetal.get_runbook.side_effect = NotFoundException()

    assert bmc_tenant_user.reconcile_project(conn, PROJECT.hex) == 0

    conn.baremetal.nodes.assert_not_called()
    save_output.assert_any_call("bmc_tenant_user_nodes", "[]")


def test_runbook_api_failure_is_not_treated_as_uninstalled(mocker):
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    conn = MagicMock()
    conn.identity.get_project.return_value.tags = []
    conn.baremetal.get_runbook.side_effect = HttpException("Ironic unavailable")

    with pytest.raises(HttpException):
        bmc_tenant_user.reconcile_project(conn, PROJECT.hex)

    conn.baremetal.nodes.assert_not_called()
    save_output.assert_not_called()


def _node_conn(lessee, tags=("UNDERSTACK_BMC_TENANT_USER",)):
    conn = MagicMock()
    conn.baremetal.get_node.return_value = _node("node-1", lessee)
    conn.identity.get_project.return_value.tags = list(tags)
    return conn


@pytest.mark.parametrize("lessee", [PROJECT.hex, str(PROJECT)])
def test_reconcile_node_configures_tagged_project(mocker, lessee):
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    conn = _node_conn(lessee)

    assert bmc_tenant_user.reconcile_node(conn, "node-1") == 0

    conn.baremetal.get_node.assert_called_once_with("node-1")
    conn.identity.get_project.assert_called_once_with(PROJECT.hex)
    conn.baremetal.get_runbook.assert_called_once_with("bmc-configure-tenant-user")
    save_output.assert_any_call("bmc_tenant_user_action", "configure")
    save_output.assert_any_call("bmc_tenant_user_nodes", '["node-1"]')


def test_reconcile_node_skips_untagged_project(mocker):
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    conn = _node_conn(PROJECT.hex, tags=[])

    assert bmc_tenant_user.reconcile_node(conn, "node-1") == 0

    conn.baremetal.get_runbook.assert_not_called()
    save_output.assert_any_call("bmc_tenant_user_action", "configure")
    save_output.assert_any_call("bmc_tenant_user_nodes", "[]")


@pytest.mark.parametrize("lessee", [None, "", "not-a-uuid"])
def test_reconcile_node_skips_node_without_project(mocker, lessee):
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    conn = _node_conn(lessee)

    assert bmc_tenant_user.reconcile_node(conn, "node-1") == 0

    conn.identity.get_project.assert_not_called()
    conn.baremetal.get_runbook.assert_not_called()
    save_output.assert_any_call("bmc_tenant_user_nodes", "[]")


def test_reconcile_node_skips_site_without_runbook(mocker):
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    conn = _node_conn(PROJECT.hex)
    conn.baremetal.get_runbook.side_effect = NotFoundException()

    assert bmc_tenant_user.reconcile_node(conn, "node-1") == 0

    save_output.assert_any_call("bmc_tenant_user_nodes", "[]")


def test_reconcile_node_runbook_api_failure_propagates(mocker):
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    conn = _node_conn(PROJECT.hex)
    conn.baremetal.get_runbook.side_effect = HttpException("Ironic unavailable")

    with pytest.raises(HttpException):
        bmc_tenant_user.reconcile_node(conn, "node-1")

    save_output.assert_not_called()
