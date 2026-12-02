"""Management interface for Cisco NX-OS switches."""

import requests
from ironic.common import exception
from ironic.drivers import base
from ironic.drivers.modules import inspect_utils
from ironic.drivers.modules import noop_mgmt
from oslo_log import log

from ironic_understack.drivers import cisco_nxos_base
from ironic_understack.drivers.cisco_nxos_base import CiscoNxosInterface
from ironic_understack.utils import nxos_api

LOG = log.getLogger(__name__)

# Host key sizes the step accepts for each ``ssh key`` algorithm, and the
# default. NX-OS takes any RSA size from 768 bits, but only the standard sizes
# are offered; 3072 and 4096 need NX-OS 10.5(2)F or later, so the default is
# 2048, which every release accepts. ed25519 is unsupported by NX-OS and DSA
# is deprecated, so neither is offered.
SSH_KEY_SIZES = {
    "rsa": ((1024, 2048, 3072, 4096), 2048),
    "ecdsa": ((256, 384, 521), 256),
}

SSH_KEY_ARGSINFO = {
    "algorithm": {
        "description": "Host key algorithm: 'rsa' or 'ecdsa'. Defaults to 'rsa'.",
        "required": False,
    },
    "bits": {
        "description": "Key size. RSA: 1024, 2048, 3072 or 4096 (3072 and "
        "4096 need NX-OS 10.5(2)F or later), default 2048. ECDSA: 256, 384 "
        "or 521, default 256.",
        "required": False,
    },
}


class CiscoNxosManagement(CiscoNxosInterface, noop_mgmt.NoopManagement):
    """Lifecycle steps for NX-OS switches.

    Boot device methods don't apply to a switch, so those are inherited from
    NoopManagement.
    """

    @base.clean_step(priority=0, requires_ramdisk=False, argsinfo=SSH_KEY_ARGSINFO)
    @base.deploy_step(priority=0, argsinfo=SSH_KEY_ARGSINFO)
    @base.service_step(requires_ramdisk=False, argsinfo=SSH_KEY_ARGSINFO)
    def regenerate_ssh_host_key(self, task, algorithm="rsa", bits=None):
        """Replace the switch's SSH host key for one algorithm.

        NX-OS keeps one host key per algorithm, so only that algorithm's key
        changes; the others are left as they are. SSH is disabled while the
        key is generated, which drops open SSH sessions; NX-API, which runs
        over HTTPS, is unaffected. The new keys are recorded in the node's
        inspection data, as inspection would.
        """
        node = task.node
        algorithm, bits = ssh_key_args(algorithm, bits)
        client = cisco_nxos_base.client(node)
        try:
            with client:
                _generate_host_key(node, client, algorithm, bits)
                keys = client.show_ssh_host_keys()
        except (nxos_api.NxosApiError, requests.RequestException) as e:
            raise exception.IronicException(
                f"Cannot regenerate the {algorithm} SSH host key over NX-API "
                f"{client.url}: {nxos_api.describe_error(e)}"
            ) from e

        new = keys.get(algorithm)
        if not new:
            LOG.warning(
                "[node:%s] Generated a %s-bit %s SSH host key, but show ssh key "
                "did not report it",
                node.uuid,
                bits,
                algorithm,
            )
        else:
            LOG.info(
                "[node:%s] New %s SSH host key %s",
                node.uuid,
                algorithm,
                new["fingerprint"],
            )
        record_ssh_host_keys(task, keys)


def ssh_key_args(algorithm, bits) -> tuple[str, int]:
    """Return the step's algorithm and key size, checked and defaulted."""
    if not isinstance(algorithm, str) or algorithm.lower() not in SSH_KEY_SIZES:
        raise exception.InvalidParameterValue(
            f"algorithm must be one of {', '.join(SSH_KEY_SIZES)}, not {algorithm!r}"
        )
    algorithm = algorithm.lower()
    allowed, default = SSH_KEY_SIZES[algorithm]
    if bits is None:
        return algorithm, default
    if isinstance(bits, str) and bits.strip().isdigit():
        bits = int(bits)
    if isinstance(bits, bool) or bits not in allowed:
        raise exception.InvalidParameterValue(
            f"bits for {algorithm} must be one of "
            f"{', '.join(map(str, allowed))}, not {bits!r}"
        )
    return algorithm, int(bits)


def _generate_host_key(node, client, algorithm: str, bits: int) -> None:
    """Generate the key with SSH disabled, as NX-OS requires.

    Each command is its own request, so SSH is re-enabled even when the key
    could not be generated.
    """
    client.configure(["no feature ssh"])
    try:
        client.configure([f"ssh key {algorithm} {bits} force"])
    finally:
        try:
            client.configure(["feature ssh"])
        except (nxos_api.NxosApiError, requests.RequestException) as e:
            LOG.error(
                "[node:%s] SSH is disabled on the switch and could not be "
                "re-enabled; run 'feature ssh' on it: %s",
                node.uuid,
                nxos_api.describe_error(e),
            )
            raise


def record_ssh_host_keys(task, keys: dict[str, dict]) -> None:
    """Replace the SSH host keys in the node's stored inspection data.

    The rest of the inspection data is kept. A node that has not been
    inspected has none to update; its keys are recorded when it is.
    """
    node = task.node
    try:
        data = inspect_utils.get_inspection_data(node, task.context)
    except exception.NodeInventoryNotFound:
        LOG.warning(
            "[node:%s] No inspection data to record the SSH host keys in; "
            "inspect the node to record them",
            node.uuid,
        )
        return
    plugin_data = dict(data.get("plugin_data") or {})
    plugin_data["ssh_host_keys"] = keys
    inspect_utils.store_inspection_data(
        node, data["inventory"], plugin_data, task.context
    )
