from types import SimpleNamespace
from uuid import uuid4

from understack_workflows.main import reconcile_idrac_users
from understack_workflows.oslo_event import bmc_tenant_user


def test_reconciles_without_initializing_storage_or_nautobot(mocker):
    project = uuid4()
    mocker.patch("sys.argv", ["reconcile-idrac-users", "--project", project.hex])
    client = mocker.patch.object(reconcile_idrac_users, "get_openstack_client")
    client.return_value.identity.get_project.return_value.tags = []
    client.return_value.baremetal.nodes.return_value = [
        SimpleNamespace(id="node-1", lessee=project.hex),
    ]
    save_output = mocker.patch.object(bmc_tenant_user, "save_output")
    netapp = mocker.patch(
        "understack_workflows.netapp.config.NetAppConfig.get_all_backends",
        side_effect=RuntimeError("NetApp unavailable"),
    )
    nautobot = mocker.patch(
        "pynautobot.api", side_effect=RuntimeError("Nautobot unavailable")
    )

    assert reconcile_idrac_users.main() == 0

    save_output.assert_any_call("bmc_tenant_user_action", "remove")
    save_output.assert_any_call("bmc_tenant_user_nodes", '["node-1"]')
    netapp.assert_not_called()
    nautobot.assert_not_called()
