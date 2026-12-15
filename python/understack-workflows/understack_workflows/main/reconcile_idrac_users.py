import argparse

from understack_workflows.helpers import setup_logger
from understack_workflows.openstack.client import get_openstack_client
from understack_workflows.oslo_event.bmc_tenant_user import reconcile_node
from understack_workflows.oslo_event.bmc_tenant_user import reconcile_project


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Plan iDRAC tenant user changes for a project or a node"
    )
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "--project", help="Keystone project UUID; reconcile its active nodes"
    )
    scope.add_argument(
        "--node", help="Ironic node UUID; configure it if its project is tagged"
    )
    return parser


def main() -> int:
    """Write the tenant user action and node list for the reconcile workflow.

    Runs without storage or Nautobot clients so those outages never block
    tenant access changes.
    """
    setup_logger()
    args = argument_parser().parse_args()
    conn = get_openstack_client()
    if args.node:
        return reconcile_node(conn, args.node)
    return reconcile_project(conn, args.project)


if __name__ == "__main__":
    raise SystemExit(main())
