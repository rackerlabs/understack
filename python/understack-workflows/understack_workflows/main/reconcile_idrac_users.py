import argparse

from understack_workflows.helpers import setup_logger
from understack_workflows.openstack.client import get_openstack_client
from understack_workflows.oslo_event.bmc_tenant_user import reconcile_project


def main() -> int:
    """Reconcile a project's iDRAC tenant users independently of storage events."""
    setup_logger()
    parser = argparse.ArgumentParser(description="Reconcile project iDRAC tenant users")
    parser.add_argument("--project", required=True, help="Keystone project UUID")
    args = parser.parse_args()
    return reconcile_project(get_openstack_client(), args.project)


if __name__ == "__main__":
    raise SystemExit(main())
