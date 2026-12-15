import argparse
import logging
import uuid

from understack_workflows import helpers
from understack_workflows.ironic.client import IronicClient
from understack_workflows.ironic.runbooks import RunbookNotFound
from understack_workflows.ironic.runbooks import RunbookTraitMismatch
from understack_workflows.ironic.runbooks import run_bmc_runbook

logger = logging.getLogger(__name__)

RUNBOOKS = {
    "configure": "bmc-configure-tenant-user",
    "remove": "bmc-remove-tenant-users",
}


def node_uuid(value: str) -> str:
    """Accept only a canonical node UUID.

    The bmc-tenant-user workflow keys its per-node mutex on this value, so a
    node name or a differently formatted UUID would get a separate mutex and
    could run against the same node at the same time.
    """
    try:
        canonical = str(uuid.UUID(value))
    except ValueError:
        canonical = None
    if canonical != value:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a node UUID in canonical form (lowercase, with dashes)"
        )
    return value


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Configure or remove the node project's BMC tenant user "
        "through its Ironic runbook."
    )
    parser.add_argument(
        "--node",
        required=True,
        type=node_uuid,
        help="Node UUID in canonical form (lowercase, with dashes)",
    )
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
        # sites can run without the tenant runbooks installed. Neither case
        # has a tenant account to configure or remove.
        logger.info("Skipping node %s: %s", node.uuid, error)
        return
    logger.info("Tenant user %s finished on node %s", args.action, node.uuid)


if __name__ == "__main__":
    main()
