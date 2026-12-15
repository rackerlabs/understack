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

CONFIGURE_RUNBOOK = "bmc-configure-tenant-user"
REMOVE_RUNBOOK = "bmc-remove-tenant-users"


def _lessee_project(node) -> UUID | None:
    """Return the node's lessee as a project UUID, or None.

    Ironic lessee is free-form, so a value that is not a UUID is ignored.
    """
    if not node.lessee:
        return None
    try:
        return UUID(node.lessee)
    except ValueError:
        logger.debug("Node %s lessee %r is not a project UUID", node.id, node.lessee)
        return None


def _runbook_installed(conn: Connection, runbook: str) -> bool:
    try:
        conn.baremetal.get_runbook(runbook)
    except NotFoundException:
        return False
    return True


def _save(action: str, nodes: list[str]) -> None:
    save_output("bmc_tenant_user_action", action)
    save_output("bmc_tenant_user_nodes", json.dumps(nodes))


def reconcile_project(conn: Connection, project_id: str) -> int:
    """Reconcile BMC tenant users on a project's active nodes.

    A tagged project gets its account configured on each node; an untagged
    project has tenant accounts removed. The event does not say what changed,
    so every update reapplies the current state.
    """
    project_uuid = UUID(project_id)
    wanted = is_project_bmc_tenant_user_enabled(conn, project_uuid.hex)
    action = "configure" if wanted else "remove"
    runbook = CONFIGURE_RUNBOOK if wanted else REMOVE_RUNBOOK
    if not _runbook_installed(conn, runbook):
        logger.info(
            "Skipping project %s: runbook %s is not installed", project_uuid, runbook
        )
        _save(action, [])
        return 0
    # The SDK cannot filter by lessee, so filter the active nodes here.
    nodes = [
        node.id
        for node in conn.baremetal.nodes(details=True, provision_state="active")  # pyright: ignore
        if _lessee_project(node) == project_uuid
    ]
    logger.info(
        "Project %s BMC tenant user: %s on %d active node(s)",
        project_uuid.hex,
        action,
        len(nodes),
    )
    _save(action, nodes)
    return 0


def reconcile_node(conn: Connection, node_id: str) -> int:
    """Configure the BMC tenant user on a node if its project is tagged.

    Only configures: automated cleaning removes tenant accounts when a node
    leaves a project.
    """
    node = conn.baremetal.get_node(node_id)  # pyright: ignore
    project_uuid = _lessee_project(node)
    nodes = []
    if project_uuid is None:
        logger.info("Skipping node %s: no project lessee", node.id)
    elif not is_project_bmc_tenant_user_enabled(conn, project_uuid.hex):
        logger.info("Skipping node %s: project %s is not tagged", node.id, project_uuid)
    elif not _runbook_installed(conn, CONFIGURE_RUNBOOK):
        logger.info(
            "Skipping node %s: runbook %s is not installed", node.id, CONFIGURE_RUNBOOK
        )
    else:
        logger.info("Node %s BMC tenant user: configure", node.id)
        nodes = [node.id]
    _save("configure", nodes)
    return 0
