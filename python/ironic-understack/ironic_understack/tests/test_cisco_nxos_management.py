from unittest.mock import MagicMock
from unittest.mock import Mock
from unittest.mock import call

import pytest
import requests
from ironic.common import exception

from ironic_understack.drivers import cisco_nxos_management
from ironic_understack.drivers.cisco_nxos_management import CiscoNxosManagement
from ironic_understack.utils import nxos_api

NEW_KEYS = {
    "rsa": {
        "public_key": "ssh-rsa AAAAB3NzaC1yc2E=",
        "fingerprint": "SHA256:new",
        "bits": 2048,
    }
}
STORED = {
    "inventory": {"interfaces": []},
    "plugin_data": {
        "ssh_host_keys": {"rsa": {"fingerprint": "SHA256:old"}},
        "other": "kept",
    },
}


@pytest.fixture
def task():
    task = Mock()
    task.node.uuid = "node-uuid"
    task.node.driver_info = {
        "nxos_address": "192.0.2.20",
        "nxos_username": "svc",
        "nxos_password": "example-pw",
    }
    return task


@pytest.fixture
def client(mocker):
    client = MagicMock()
    client.__enter__.return_value = client
    client.url = "https://192.0.2.20/ins"
    client.show_ssh_host_keys.return_value = dict(NEW_KEYS)
    mocker.patch.object(nxos_api, "NxosClient", return_value=client)
    return client


@pytest.fixture
def inspection(mocker):
    utils = cisco_nxos_management.inspect_utils
    mocker.patch.object(utils, "get_inspection_data", return_value=STORED)
    return mocker.patch.object(utils, "store_inspection_data")


def _configured(client):
    return [c.args[0] for c in client.configure.call_args_list]


def test_step_is_a_clean_deploy_and_service_step():
    mgmt = CiscoNxosManagement()
    for steps in (
        mgmt.get_clean_steps(Mock()),
        mgmt.get_deploy_steps(Mock()),
        mgmt.get_service_steps(Mock()),
    ):
        (step,) = steps
        assert step["step"] == "regenerate_ssh_host_key"
        assert step["priority"] == 0
        assert set(step["argsinfo"]) == {"algorithm", "bits"}


@pytest.mark.parametrize(
    ("args", "command"),
    [
        ({}, "ssh key rsa 2048 force"),
        ({"bits": 4096}, "ssh key rsa 4096 force"),
        ({"algorithm": "RSA", "bits": "1024"}, "ssh key rsa 1024 force"),
        ({"algorithm": "ecdsa"}, "ssh key ecdsa 256 force"),
        ({"algorithm": "ecdsa", "bits": 521}, "ssh key ecdsa 521 force"),
    ],
)
def test_regenerates_with_ssh_disabled(task, client, inspection, args, command):
    CiscoNxosManagement().regenerate_ssh_host_key(task, **args)

    assert _configured(client) == [["no feature ssh"], [command], ["feature ssh"]]
    client.__exit__.assert_called_once()


@pytest.mark.parametrize(
    "args",
    [
        {"algorithm": "ed25519"},
        {"algorithm": "dsa"},
        {"algorithm": None},
        {"bits": 768},
        {"bits": 2056},
        {"bits": True},
        {"bits": "big"},
        {"algorithm": "ecdsa", "bits": 2048},
    ],
)
def test_bad_arguments_never_reach_the_switch(task, client, args):
    with pytest.raises(exception.InvalidParameterValue):
        CiscoNxosManagement().regenerate_ssh_host_key(task, **args)
    nxos_api.NxosClient.assert_not_called()


def test_records_the_new_keys_in_the_inspection_data(task, client, inspection):
    CiscoNxosManagement().regenerate_ssh_host_key(task)

    inspection.assert_called_once_with(
        task.node,
        STORED["inventory"],
        {"ssh_host_keys": NEW_KEYS, "other": "kept"},
        task.context,
    )
    # The stored data is not changed in place.
    assert STORED["plugin_data"]["ssh_host_keys"] == {
        "rsa": {"fingerprint": "SHA256:old"}
    }


def test_uninspected_node_still_gets_a_new_key(task, client, mocker):
    utils = cisco_nxos_management.inspect_utils
    mocker.patch.object(
        utils,
        "get_inspection_data",
        side_effect=exception.NodeInventoryNotFound(node="node-uuid"),
    )
    store = mocker.patch.object(utils, "store_inspection_data")

    CiscoNxosManagement().regenerate_ssh_host_key(task)

    assert len(_configured(client)) == 3
    store.assert_not_called()


def test_unreported_new_key_is_not_a_failure(task, client, inspection):
    client.show_ssh_host_keys.return_value = {}

    CiscoNxosManagement().regenerate_ssh_host_key(task, algorithm="ecdsa")

    assert inspection.call_args.args[2]["ssh_host_keys"] == {}


def _fail_on(command, error):
    def configure(commands):
        if commands == [command]:
            raise error

    return configure


def test_ssh_is_re_enabled_when_the_key_is_rejected(task, client, inspection):
    client.configure.side_effect = _fail_on(
        "ssh key rsa 4096 force", nxos_api.NxosApiError("% Invalid number")
    )

    with pytest.raises(exception.IronicException, match="Invalid number"):
        CiscoNxosManagement().regenerate_ssh_host_key(task, bits=4096)

    assert client.configure.call_args_list[-1] == call(["feature ssh"])
    inspection.assert_not_called()


def test_ssh_left_disabled_is_reported(task, client, inspection):
    client.configure.side_effect = _fail_on(
        "feature ssh", requests.ConnectionError("reset")
    )

    with pytest.raises(exception.IronicException, match="cannot connect"):
        CiscoNxosManagement().regenerate_ssh_host_key(task)
    inspection.assert_not_called()


def test_ssh_not_disabled_generates_nothing(task, client, inspection):
    client.configure.side_effect = _fail_on(
        "no feature ssh", nxos_api.NxosApiError("% Permission denied")
    )

    with pytest.raises(exception.IronicException, match="Permission denied"):
        CiscoNxosManagement().regenerate_ssh_host_key(task)
    assert _configured(client) == [["no feature ssh"]]
