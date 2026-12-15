import argparse
import logging

from understack_workflows import helpers
from understack_workflows.ironic.client import IronicClient
from understack_workflows.main.configure_snmpv3_user import RunbookNotFound
from understack_workflows.main.configure_snmpv3_user import RunbookTraitMismatch
from understack_workflows.main.configure_snmpv3_user import run_bmc_runbook

logger = logging.getLogger(__name__)

RUNBOOKS = {
    "configure": "bmc-configure-tenant-user",
    "remove": "bmc-remove-tenant-users",
}


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Configure or remove the node project's BMC tenant user "
        "through its Ironic runbook."
    )
    parser.add_argument("--node", required=True, help="Node name or UUID")
    parser.add_argument("--action", choices=RUNBOOKS, default="configure")
    return parser


def main() -> None:
    helpers.setup_logger()
    args = argument_parser().parse_args()
    client = IronicClient()
    node = client.get_node(args.node)
    try:
        run_bmc_runbook(client, node.uuid, RUNBOOKS[args.action])
    except (RunbookTraitMismatch, RunbookNotFound) as error:
        # Projects can hold hardware the tenant runbooks do not target, and
        # sites can run without the tenant runbooks installed.
        logger.info("Skipping node %s: %s", node.uuid, error)
        return
    logger.info("Tenant user %s finished on node %s", args.action, node.uuid)


if __name__ == "__main__":
    main()
