from ironic.common import exception
from ironic.common import utils
from ironic.drivers.modules.inspector.hooks import base
from oslo_log import log as logging

LOG = logging.getLogger(__name__)


class InspectHookNodeName(base.InspectionHook):
    """Name a node after the hostname the device reports about itself.

    For the cisco_nxos driver the node is renamed to the inventory's
    ``chassis.hostname`` (``show version`` host_name, e.g. ``f20-2-1.iad3``).
    The lldp-switch-name hook relies on this: it names the switch a server
    is connected to after the switch's node.

    Nodes of other drivers are left alone, since a server's name follows
    its manufacturer and serial number instead (see node-name-check).

    A missing or invalid hostname, or one another node already has, is
    logged and the node keeps its name; inspection does not fail.
    """

    drivers = frozenset({"cisco_nxos"})

    def __call__(self, task, inventory, plugin_data):
        node = task.node
        if node.driver not in self.drivers:
            return

        hostname = (inventory.get("chassis") or {}).get("hostname")
        if not hostname:
            LOG.warning("[node:%s] No hostname in the inventory", node.uuid)
            return
        if not utils.is_valid_logical_name(hostname):
            LOG.warning(
                "[node:%s] Hostname %s is not a valid node name", node.uuid, hostname
            )
            return
        if node.name == hostname:
            return

        old_name = node.name
        LOG.info("[node:%s] Renaming from %s to %s", node.uuid, old_name, hostname)
        node.name = hostname
        try:
            node.save()
        except exception.DuplicateName:
            LOG.error(
                "[node:%s] Cannot rename to %s: another node has that name",
                node.uuid,
                hostname,
            )
            node.name = old_name
