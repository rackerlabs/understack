import pytest

from understack_workflows.main import configure_tenant_user as cli

NODE_UUID = "6d9a2f0e-3c1b-4f5a-9e8d-7b6c5a4f3e2d"


@pytest.mark.parametrize(
    ("argv", "runbook"),
    [
        ([], "bmc-configure-tenant-user"),
        (["--action", "remove"], "bmc-remove-tenant-users"),
    ],
)
def test_main_runs_tenant_runbook(mocker, argv, runbook):
    mocker.patch("sys.argv", ["configure-tenant-user", "--node", NODE_UUID, *argv])
    client = mocker.patch.object(cli, "IronicClient").return_value
    client.get_node.return_value.uuid = NODE_UUID
    run = mocker.patch.object(cli, "run_bmc_runbook")

    cli.main()

    client.get_node.assert_called_once_with(NODE_UUID)
    run.assert_called_once_with(client, NODE_UUID, runbook)


@pytest.mark.parametrize(
    ("argv", "runbook"),
    [
        ([], "bmc-configure-tenant-user"),
        (["--action", "remove"], "bmc-remove-tenant-users"),
    ],
)
@pytest.mark.parametrize("error_type", [cli.RunbookNotFound, cli.RunbookTraitMismatch])
def test_main_skips_node_without_runbook(mocker, argv, runbook, error_type):
    mocker.patch("sys.argv", ["configure-tenant-user", "--node", NODE_UUID, *argv])
    client = mocker.patch.object(cli, "IronicClient").return_value
    client.get_node.return_value.uuid = NODE_UUID
    error = error_type("not applicable")
    run = mocker.patch.object(cli, "run_bmc_runbook", side_effect=error)
    log = mocker.patch.object(cli.logger, "info")

    cli.main()

    run.assert_called_once_with(client, NODE_UUID, runbook)
    log.assert_called_once_with("Skipping node %s: %s", NODE_UUID, error)


def test_main_reports_other_failures(mocker):
    mocker.patch("sys.argv", ["configure-tenant-user", "--node", NODE_UUID])
    mocker.patch.object(cli, "IronicClient")
    mocker.patch.object(
        cli, "run_bmc_runbook", side_effect=ValueError("Node is in maintenance")
    )

    with pytest.raises(ValueError, match="maintenance"):
        cli.main()


@pytest.mark.parametrize(
    "node",
    [
        "Dell-ABC1234",
        NODE_UUID.upper(),
        NODE_UUID.replace("-", ""),
        f"{{{NODE_UUID}}}",
    ],
)
def test_main_rejects_non_canonical_node_uuid(mocker, capsys, node):
    mocker.patch("sys.argv", ["configure-tenant-user", "--node", node])
    ironic = mocker.patch.object(cli, "IronicClient")

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "is not a node UUID in canonical form" in capsys.readouterr().err
    ironic.assert_not_called()
