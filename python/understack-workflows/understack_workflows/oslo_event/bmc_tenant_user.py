import json
import logging
from uuid import UUID

from openstack.connection import Connection
from openstack.exceptions import NotFoundException

from understack_workflows.helpers import save_output
from understack_workflows.oslo_event.keystone_project import (
    is_project_bmc_tenant_user_enabled,
)

logger = logging.getLogger(__name__)


def _is_project(node, project_uuid: UUID) -> bool:
    """Return True if the node's lessee is the project.

    Ironic lessee is free-form, so a value that is not a UUID never matches.
    """
    if not node.lessee:
        return False
    try:
        return UUID(node.lessee) == project_uuid
    except ValueError:
        logger.debug("Node %s lessee %r is not a project UUID", node.id, node.lessee)
        return False


def reconcile_project(conn: Connection, project_id: str) -> int:
    """Reconcile BMC tenant users on a project's active nodes.

    A tagged project gets its account configured on each node; an untagged
    project has tenant accounts removed. The event does not say what changed,
    so every update reapplies the current state.
    """
    project_uuid = UUID(project_id)
    wanted = is_project_bmc_tenant_user_enabled(conn, project_uuid.hex)
    action = "configure" if wanted else "remove"
    runbook = "bmc-configure-tenant-user" if wanted else "bmc-remove-tenant-users"
    try:
        conn.baremetal.get_runbook(runbook)
    except NotFoundException:
        logger.info(
            "Skipping project %s: runbook %s is not installed", project_uuid, runbook
        )
        save_output("bmc_tenant_user_action", action)
        save_output("bmc_tenant_user_nodes", "[]")
        return 0
    # The SDK cannot filter by lessee, so filter the active nodes here.
    nodes = [
        node.id
        for node in conn.baremetal.nodes(details=True, provision_state="active")  # pyright: ignore
        if _is_project(node, project_uuid)
    ]
    logger.info(
        "Project %s BMC tenant user: %s on %d active node(s)",
        project_uuid.hex,
        action,
        len(nodes),
    )
    save_output("bmc_tenant_user_action", action)
    save_output("bmc_tenant_user_nodes", json.dumps(nodes))
    return 0
