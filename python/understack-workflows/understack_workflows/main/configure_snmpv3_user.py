import argparse
import logging

from understack_workflows import helpers
from understack_workflows.ironic.client import IronicClient
from understack_workflows.ironic.runbooks import run_bmc_runbook

logger = logging.getLogger(__name__)
RUNBOOK = "bmc-configure-snmpv3-user"


def configure_snmpv3_user(client: IronicClient, node_uuid: str) -> None:
    """Run the SNMP runbook on a manageable or active node."""
    run_bmc_runbook(client, node_uuid, RUNBOOK)


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Configure BMC SNMPv3 through its Ironic runbook."
    )
    parser.add_argument("--node", required=True, help="Node name or UUID")
    return parser


def main() -> None:
    helpers.setup_logger()
    args = argument_parser().parse_args()
    client = IronicClient()
    node = client.get_node(args.node)
    configure_snmpv3_user(client, node.uuid)
    logger.info("SNMPv3 configured on node %s", node.uuid)


if __name__ == "__main__":
    main()
