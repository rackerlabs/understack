import pytest

from understack_workflows.main import configure_tenant_user as cli


@pytest.mark.parametrize(
    ("argv", "runbook"),
    [
        ([], "bmc-configure-tenant-user"),
        (["--action", "remove"], "bmc-remove-tenant-users"),
    ],
)
def test_main_runs_tenant_runbook(mocker, argv, runbook):
    mocker.patch("sys.argv", ["configure-tenant-user", "--node", "Dell-ABC1234", *argv])
    client = mocker.patch.object(cli, "IronicClient").return_value
    client.get_node.return_value.uuid = "node-uuid"
    run = mocker.patch.object(cli, "run_bmc_runbook")

    cli.main()

    run.assert_called_once_with(client, "node-uuid", runbook)


def test_main_skips_missing_runbook(mocker):
    mocker.patch("sys.argv", ["configure-tenant-user", "--node", "node-uuid"])
    mocker.patch.object(cli, "IronicClient")
    mocker.patch.object(
        cli, "run_bmc_runbook", side_effect=cli.RunbookNotFound("not installed")
    )

    cli.main()


def test_main_skips_untargeted_hardware(mocker):
    mocker.patch("sys.argv", ["configure-tenant-user", "--node", "node-uuid"])
    mocker.patch.object(cli, "IronicClient")
    mocker.patch.object(
        cli, "run_bmc_runbook", side_effect=cli.RunbookTraitMismatch("no trait")
    )

    cli.main()


def test_main_reports_other_failures(mocker):
    mocker.patch("sys.argv", ["configure-tenant-user", "--node", "node-uuid"])
    mocker.patch.object(cli, "IronicClient")
    mocker.patch.object(
        cli, "run_bmc_runbook", side_effect=ValueError("Node is in maintenance")
    )

    with pytest.raises(ValueError, match="maintenance"):
        cli.main()
