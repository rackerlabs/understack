from understack_workflows.main import configure_snmpv3_user as cli


def test_configure_runs_snmpv3_runbook(mocker):
    client = mocker.Mock()
    run = mocker.patch.object(cli, "run_bmc_runbook")

    cli.configure_snmpv3_user(client, "node-uuid")

    run.assert_called_once_with(client, "node-uuid", "bmc-configure-snmpv3-user")


def test_main_resolves_node(mocker):
    mocker.patch("sys.argv", ["configure-snmpv3-user", "--node", "Dell-ABC1234"])
    client = mocker.patch.object(cli, "IronicClient").return_value
    client.get_node.return_value.uuid = "node-uuid"
    configure = mocker.patch.object(cli, "configure_snmpv3_user")
    cli.main()
    configure.assert_called_once_with(client, "node-uuid")
