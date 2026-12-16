import importlib.metadata
import logging
from dataclasses import dataclass

from openstack import connection
from openstack import exceptions as sdk_exc
from openstack.baremetal.baremetal_service import BaremetalService
from openstack.baremetal.v1.node import Node as BaremetalNode
from openstack.baremetal.v1.port import Port as BaremetalPort
from oslo_config import cfg

from neutron_understack import config

LOG = logging.getLogger(__name__)

# Ironic provision-state targets (verbs) used by the netdev router flavor
# lifecycle. available -> (manage) -> manageable -> (adopt) -> active on adopt;
# and active -> (deleted/undeploy) -> available (triggering cleaning) on
# release. Failed adoption/cleaning is recovered to manageable and parked.
_PROVISION_MANAGE = "manage"
_PROVISION_ADOPT = "adopt"
_PROVISION_UNDEPLOY = "deleted"

_STATE_ACTIVE = "active"
_STATE_ADOPT_FAILED = "adopt failed"
_STATE_CLEAN_FAILED = "clean failed"
_STATE_MANAGEABLE = "manageable"
_STATE_AVAILABLE = "available"

# Seconds to wait for each provision-state transition to settle. netdev nodes
# have noop deploy/clean interfaces so these transitions are effectively
# instantaneous, but we still bound the wait so an API worker cannot hang
# forever on an unresponsive Ironic.
_PROVISION_TIMEOUT = 300
_RECONCILE_PROVISION_TIMEOUT = 60
_PANOS_DRIVER = "panos"
_ROUTER_RELEASE_MARKER = "understack_router_release"  # release is in progress
# enroll-fw sets it on the secondary of an HA pair (understack_workflows
# firewall.py); change both together.
_HA_SECONDARY_TRAIT = "CUSTOM_SECONDARY"
_HA_PRIMARY_TRAIT = "CUSTOM_PRIMARY"
# PAN-OS inspection sets it once both units confirm the HA pair.
_HA_OPERATIONAL = "ha_operational"
# The router ID on an HA secondary: instance_uuid is unique, so the primary has it.
_ROUTER_LABEL = "understack_router_id"
# Adoption sets it in instance_info.traits when a port has a role.
ROLE_ATTACH_TRAIT = "CUSTOM_NETDEV_ROLE_ATTACH"
_TENANT_VIF_KEY = "tenant_vif_port_id"
# Port categories that give a NIC a router role.
_ROLE_CATEGORIES = frozenset({"outside", "inside"})


def uses_port_roles(node) -> bool:
    """Return True if Ironic will attach this node's VIFs by port role.

    Reads instance_info, not node traits: Ironic applies a TBN trait only once
    it is in instance_info.traits, which adoption sets.
    """
    instance_info = getattr(node, "instance_info", None)
    if not isinstance(instance_info, dict):
        return False
    traits = instance_info.get("traits")
    return isinstance(traits, list) and ROLE_ATTACH_TRAIT in traits


def is_ha_primary(node) -> bool:
    """Return True if the node is the primary unit of an HA pair."""
    traits = getattr(node, "traits", None)
    return isinstance(traits, list) and _HA_PRIMARY_TRAIT in traits


def _extra(node: BaremetalNode) -> dict:
    """Return the node's extra, or {} if it is unset or not a dict."""
    return node.extra if isinstance(node.extra, dict) else {}


def _set_extra_op(node: BaremetalNode, key: str, value) -> dict:
    """Return a JSON patch op that sets one extra key, even with no extra yet."""
    if isinstance(node.extra, dict):
        return {"op": "add", "path": f"/extra/{key}", "value": value}
    return {"op": "add", "path": "/extra", "value": {key: value}}


class NodeNoLongerAvailable(Exception):
    """The selected node, or its HA pair, changed before it could be claimed."""


@dataclass(frozen=True)
class NodeReleaseResult:
    """Outcome of looking up and releasing a router's Ironic node."""

    node: BaremetalNode | None
    released: bool


class IronicClient:
    def __init__(self):
        config.register_ironic_opts(cfg.CONF)
        self.irclient = self._get_ironic_client()

    def _get_ironic_client(self) -> BaremetalService:
        session = config.get_session(config._OPT_GRP_IRONIC)

        version = importlib.metadata.version("neutron_understack")

        return connection.Connection(
            session=session,
            oslo_conf=cfg.CONF,
            connect_retries=cfg.CONF.http_retries,
            app_name="neutron_understack",
            app_version=version,
        ).baremetal

    def baremetal_node_name(self, node_uuid: str) -> str | None:
        try:
            node = self.irclient.get_node(node_uuid)
            return node.name if node else None
        except Exception:
            return None

    def baremetal_node_uuid(self, node_name: str) -> str | None:
        try:
            node = self.irclient.get_node(node_name)
            return node.id if node else None
        except Exception:
            return None

    def available_node_for_resource_class(
        self, resource_class: str
    ) -> BaremetalNode | None:
        """Return the first available Ironic node with the given resource class.

        Select the first matching Palo Alto node, excluding maintenance, HA
        secondaries, instance associations, pending releases and HA primaries
        without a claimable secondary. No ranking is applied.
        """
        for node in self.irclient.nodes(
            driver=_PANOS_DRIVER,
            resource_class=resource_class,
            provision_state="available",
            is_maintenance=False,
            details=True,
        ):
            # Already claimed, or reserved by a release still cleaning up.
            if self._is_claimed(node):
                continue
            # A secondary is only ever claimed with its primary.
            if _HA_SECONDARY_TRAIT in (node.traits or []):
                continue
            secondary, problems = self._ha_secondary(node)
            if problems:
                LOG.warning(
                    "Skipping Palo Alto node %s (name=%s, secondary=%s): HA pair "
                    "can't be claimed: %s",
                    node.id,
                    node.name,
                    secondary.id if secondary else None,
                    "; ".join(problems),
                )
                continue
            LOG.info(
                "Selected available Palo Alto node %s (name=%s) for resource_class=%s",
                node.id,
                node.name,
                resource_class,
            )
            return node
        LOG.info(
            "No available Palo Alto node found for resource_class=%s",
            resource_class,
        )
        return None

    @staticmethod
    def _is_claimed(node: BaremetalNode) -> bool:
        """Return True if a router holds the node, or a release is pending."""
        extra = _extra(node)
        return bool(
            node.instance_id
            or _ROUTER_RELEASE_MARKER in extra
            or _ROUTER_LABEL in extra
        )

    def _ha_secondary(
        self, node: BaremetalNode
    ) -> tuple[BaremetalNode | None, list[str]]:
        """Return a candidate's HA secondary, and why the pair can't be claimed.

        A node with no HA role and no child is a standalone firewall.
        """
        # parent_node alone: with include_children, Ironic ignores the filter.
        children = list(self.irclient.nodes(parent_node=node.id, details=True))
        is_primary = _HA_PRIMARY_TRAIT in (node.traits or [])
        if not children and not is_primary:
            return None, []
        if len(children) != 1:
            return None, [f"{len(children)} secondaries, expected one"]
        secondary = children[0]
        checks = [
            (not is_primary, f"no {_HA_PRIMARY_TRAIT} trait"),
            (
                _HA_SECONDARY_TRAIT not in (secondary.traits or []),
                f"secondary has no {_HA_SECONDARY_TRAIT} trait",
            ),
            (
                secondary.provision_state != _STATE_AVAILABLE,
                f"secondary is {secondary.provision_state}",
            ),
            (secondary.is_maintenance, "secondary is in maintenance"),
            (
                secondary.resource_class != node.resource_class,
                f"secondary is resource class {secondary.resource_class}",
            ),
            (self._is_claimed(secondary), "secondary is already claimed"),
            (
                any(
                    _extra(unit).get(_HA_OPERATIONAL) is not True
                    for unit in (node, secondary)
                ),
                f"HA not confirmed on both units ({_HA_OPERATIONAL})",
            ),
        ]
        return secondary, [reason for failed, reason in checks if failed]

    def secondaries_for_router(self, router_id: str) -> list[BaremetalNode]:
        """Return the nodes labelled as the router's HA secondary."""
        return [
            node
            for node in self.irclient.nodes(
                driver=_PANOS_DRIVER, include_children=True, details=True
            )
            if _extra(node).get(_ROUTER_LABEL) == router_id
        ]

    def node_by_instance_uuid(self, instance_uuid: str) -> BaremetalNode | None:
        """Return the node currently adopted for the given instance UUID."""
        try:
            return next(self.irclient.nodes(instance_id=instance_uuid, details=True))
        except StopIteration:
            return None

    def panos_reconcile_nodes(self) -> list[BaremetalNode]:
        """Find bound nodes, and releases whose association was cleared.

        Scoped by driver, so another ``netdev`` consumer's node is never a
        candidate. Maintenance included: the wiring check still needs those
        routers, so the reconciler skips them itself. A node whose stamp never
        landed is not discoverable here.
        """
        return [
            node
            for node in self.irclient.nodes(
                driver=_PANOS_DRIVER,
                include_children=True,
                details=True,
            )
            if self._is_router_reconcile_candidate(node)
        ]

    @staticmethod
    def _is_router_reconcile_candidate(node: BaremetalNode) -> bool:
        extra = node.extra or {}
        if not isinstance(extra, dict):
            return False
        return IronicClient._is_claimed(node)

    @staticmethod
    def holds_router_label(node: BaremetalNode) -> bool:
        """Return True for an HA secondary claimed by a router."""
        return _ROUTER_LABEL in _extra(node)

    @staticmethod
    def router_id_for_release(node: BaremetalNode) -> str | None:
        """Resolve ownership without authorizing a conflicting release marker."""
        extra = node.extra or {}
        if not isinstance(extra, dict):
            return None
        identities = []
        for key in (_ROUTER_RELEASE_MARKER, _ROUTER_LABEL):
            if key in extra:
                value = extra[key]
                if not isinstance(value, str) or not value:
                    return None
                identities.append(value)
        instance_id = node.instance_id
        if instance_id:
            if not isinstance(instance_id, str):
                return None
            identities.append(instance_id)
        if not identities or len(set(identities)) != 1:
            return None
        return identities[0]

    def attach_vif_to_node(self, node: str | BaremetalNode, vif_id: str) -> None:
        """Attach a VIF, forwarding optional role tags to Ironic's TBN rules."""
        node_id = node.id if isinstance(node, BaremetalNode) else node
        LOG.info("Attaching VIF %s to Ironic node %s", vif_id, node_id)
        self.irclient.attach_vif_to_node(node, vif_id)

    def detach_vif_from_node(self, node: str | BaremetalNode, vif_id: str) -> bool:
        """Detach a VIF from the node.

        Returns whatever the SDK reports (False when the VIF was not attached);
        ``ignore_missing=True`` so tearing down an already-detached VIF is a no-op.
        A node deleted from Ironic is a no-op too: nothing is left to detach.
        """
        node_id = node.id if isinstance(node, BaremetalNode) else node
        LOG.info("Detaching VIF %s from Ironic node %s", vif_id, node_id)
        try:
            return self.irclient.detach_vif_from_node(node, vif_id, ignore_missing=True)
        except sdk_exc.NotFoundException:
            # ignore_missing covers a missing VIF (400), not a missing node (404).
            LOG.warning(
                "Ironic node %s is gone; skipping detach of VIF %s", node_id, vif_id
            )
            return False

    def node_vif_ids(self, node: str | BaremetalNode) -> list[str]:
        """Return the Neutron port (VIF) ids currently attached to the node."""
        return self.irclient.list_node_vifs(node)

    def node_ports(self, node: str | BaremetalNode) -> list[BaremetalPort]:
        """Return the node's baremetal ports, including their network fields."""
        node_id = node.id if isinstance(node, BaremetalNode) else node
        return list(self.irclient.ports(details=True, node_id=node_id))

    def port_for_vif(
        self, node: str | BaremetalNode, vif_id: str
    ) -> BaremetalPort | None:
        """Return the node's baremetal port that the VIF is attached to, or None."""
        for port in self.node_ports(node):
            if (port.internal_info or {}).get(_TENANT_VIF_KEY) == vif_id:
                return port
        return None

    def adopt_node_for_router(
        self,
        node: str | BaremetalNode,
        *,
        project_id: str,
        router_id: str,
        router_name: str,
    ) -> None:
        """Adopt a node for the router, and its HA secondary if it has one.

        The primary goes first: its ``instance_uuid`` locks the pair. If the
        secondary can't be claimed, the primary is returned to the pool too.
        """
        primary = (
            node if isinstance(node, BaremetalNode) else self.irclient.get_node(node)
        )
        secondary, problems = self._ha_secondary(primary)
        if problems:
            # Selection ran the same checks moments ago, so the pair changed.
            raise NodeNoLongerAvailable(
                f"HA pair of node {primary.id} can't be claimed: " + "; ".join(problems)
            )
        claim = {
            "project_id": project_id,
            "router_id": router_id,
            "router_name": router_name,
        }
        self._adopt_one(node, **claim)
        if secondary is None:
            return
        try:
            self._adopt_one(secondary, **claim, as_secondary=True)
        except Exception:
            LOG.warning(
                "Claiming secondary %s for router %s failed; returning its "
                "primary %s to the pool",
                secondary.id,
                router_id,
                primary.id,
            )
            self._return_node_to_available(primary.id, router_id)
            raise

    def _adopt_one(
        self,
        node: str | BaremetalNode,
        *,
        project_id: str,
        router_id: str,
        router_name: str,
        as_secondary: bool = False,
    ) -> None:
        """Adopt one node and bind it to the owning project and router.

        Drives available -> manageable -> active via the Ironic ``adopt`` verb,
        stamping ``lessee`` (owning project), ``instance_uuid`` (router UUID) and
        ``instance_name`` (router name). ``instance_name`` is a distinct field
        from the node's own ``name``, so the node's enrollment name is preserved.
        An HA secondary gets the router UUID in ``extra`` instead.

        Identity is stamped after manage; earlier failures need manual recovery.
        A node another create claimed first raises NodeNoLongerAvailable.
        """
        node_id = node.id if isinstance(node, BaremetalNode) else node
        LOG.info(
            "Adopting node %s for router %s (name=%s project=%s): manage "
            "(available -> manageable)",
            node_id,
            router_id,
            router_name,
            project_id,
        )
        # Read before manage, so a failed lookup leaves the node untouched.
        role_instance_info = self._role_attach_instance_info(node)
        try:
            # available -> manageable, required before the adopt verb is valid.
            # Attempt identity-checked rollback if manage or a later step fails.
            managed = self._manage(node)
            LOG.debug(
                "Node %s provision_state=%s after manage",
                node_id,
                getattr(managed, "provision_state", "?"),
            )
            # Stamp ownership while manageable. A CONFLICT on instance_uuid means
            # the node was claimed by another router concurrently; it is terminal,
            # not a transient lock, so do not retry it.
            LOG.info(
                "Stamping node %s: lessee=%s %s=%s instance_name=%s",
                node_id,
                project_id,
                f"extra.{_ROUTER_LABEL}" if as_secondary else "instance_uuid",
                router_id,
                router_name,
            )
            stamp = {
                "lessee": project_id,
                "instance_id": router_id,
                "instance_name": router_name,
            }
            if role_instance_info is not None:
                LOG.info(
                    "Setting node %s instance_info.traits to %s",
                    node_id,
                    role_instance_info["traits"],
                )
                stamp["instance_info"] = role_instance_info
            if as_secondary:
                # instance_uuid is unique in Ironic: the router ID goes in extra.
                del stamp["instance_id"]
                self._stamp_secondary(node, router_id, stamp)
            else:
                self.irclient.update_node(node, retry_on_conflict=False, **stamp)
            LOG.info("Node %s: adopt (manageable -> active)", node_id)
            # Use wait=False: the SDK waits for available after adopt, not active.
            # https://review.opendev.org/c/openstack/openstacksdk/+/999686
            self.irclient.set_node_provision_state(node, _PROVISION_ADOPT, wait=False)
            adopted = self.irclient.wait_for_nodes_provision_state(
                [node], _STATE_ACTIVE, timeout=_PROVISION_TIMEOUT
            )[0]
        except NodeNoLongerAvailable:
            # Ironic refused our manage, so nothing here is ours to roll back.
            raise
        except Exception:
            LOG.warning(
                "Adoption of node %s for router %s failed; rolling back to available",
                node_id,
                router_id,
            )
            self._return_node_to_available(node_id, router_id)
            raise
        LOG.info(
            "Node %s adopted for router %s: provision_state=%s lessee=%s "
            "instance_uuid=%s instance_name=%s",
            node_id,
            router_id,
            adopted.provision_state,
            adopted.lessee,
            adopted.instance_id,
            adopted.instance_name,
        )

    def _manage(self, node: str | BaremetalNode) -> BaremetalNode:
        """Move the node from available to manageable.

        Ironic refuses manage once the node has left available, so when two
        creates select the same node, only the first gets past here.
        """
        try:
            return self.irclient.set_node_provision_state(
                node, _PROVISION_MANAGE, wait=True, timeout=_PROVISION_TIMEOUT
            )
        except (sdk_exc.BadRequestException, sdk_exc.ConflictException) as exc:
            current = self.irclient.get_node(node)
            if current is not None and current.provision_state == _STATE_AVAILABLE:
                raise
            raise NodeNoLongerAvailable(str(exc)) from exc

    def _stamp_secondary(
        self, node: str | BaremetalNode, router_id: str, fields: dict
    ) -> None:
        """Write a secondary's claim, label included, in one patch."""
        current = self.irclient.get_node(node)
        patch = [
            {"op": "add", "path": f"/{field}", "value": value}
            for field, value in fields.items()
        ]
        patch.append(_set_extra_op(current, _ROUTER_LABEL, router_id))
        self.irclient.patch_node(current, patch, retry_on_conflict=False)

    def _role_attach_instance_info(self, node: str | BaremetalNode) -> dict | None:
        """Return instance_info whose traits match the node's port roles, or None.

        A node with an outside or inside port gets exactly the role trait, so
        no other attach rule can run first; a node without loses a stale one.
        None means no change.
        Undeploy clears instance_info, so release needs no matching step.
        """
        current = (
            node if isinstance(node, BaremetalNode) else self.irclient.get_node(node)
        )
        if current is None:
            return None
        instance_info = dict(current.instance_info or {})
        traits = list(instance_info.get("traits") or [])
        ports = self.node_ports(current)
        if any(port.category in _ROLE_CATEGORIES for port in ports):
            wanted = [ROLE_ATTACH_TRAIT]
        else:
            wanted = [trait for trait in traits if trait != ROLE_ATTACH_TRAIT]
        if wanted == traits:
            return None
        instance_info["traits"] = wanted
        return instance_info

    def _return_node_to_available(
        self,
        node: str | BaremetalNode,
        router_id: str,
        *,
        timeout: int = _PROVISION_TIMEOUT,
    ) -> bool:
        """Best-effort release, keeping the node discoverable until it is clean.

        Marks before transitioning, since undeploy clears the instance fields
        even when it fails. Acts only on a node whose router identity still
        matches, so a failed create cannot undo another one's work. A healthy
        active release ends in ``available``; a failed transition parks in
        ``manageable``.
        """
        try:
            current = self.irclient.get_node(node)
            if current is None:
                return True
            if current.driver != _PANOS_DRIVER or current.is_maintenance:
                return False
            extra = current.extra or {}
            if self.router_id_for_release(current) != router_id:
                LOG.warning(
                    "Node %s no longer belongs to router %s", current.id, router_id
                )
                return False
            state = current.provision_state
            targets = {
                _STATE_ADOPT_FAILED: _PROVISION_MANAGE,
                _STATE_CLEAN_FAILED: _PROVISION_MANAGE,
                _STATE_ACTIVE: _PROVISION_UNDEPLOY,
                # Ironic's failed undeploy enters error; deleted retries it.
                "error": _PROVISION_UNDEPLOY,
            }
            # Parked in manageable: identity cleared, but kept out of the
            # pool so a node that just failed a transition is not reused.
            park_manageable = state in {
                _STATE_MANAGEABLE,
                _STATE_ADOPT_FAILED,
                _STATE_CLEAN_FAILED,
            }
            if (
                state != _STATE_AVAILABLE
                and state != _STATE_MANAGEABLE
                and state not in targets
            ):
                LOG.warning(
                    "Node %s is in state %s; deferring release for router %s",
                    current.id,
                    state,
                    router_id,
                )
                return False

            if _ROUTER_RELEASE_MARKER not in extra:
                marker_patch = _set_extra_op(current, _ROUTER_RELEASE_MARKER, router_id)
                self.irclient.patch_node(
                    current,
                    [marker_patch],
                    retry_on_conflict=False,
                )
            # Re-read: the marker patch and the provision transition lock
            # independently, and nothing binds the two atomically. (Ironic's
            # conductor does guard instance_uuid against overwrite, but that
            # protects a different field than this.)
            current = self.irclient.get_node(current.id)
            if not self._release_matches(current, router_id):
                return False
            if current.provision_state != state:
                return False

            # One transition for most states; ``adopt failed`` and
            # ``clean failed`` need manage first. Bounded so an unexpected
            # state cannot spin an API worker.
            for _step in range(2):
                state = current.provision_state
                if state == _STATE_AVAILABLE:
                    break
                if state in {_STATE_ADOPT_FAILED, _STATE_CLEAN_FAILED}:
                    park_manageable = True
                if state == _STATE_MANAGEABLE:
                    park_manageable = True
                    break
                target = targets.get(state)
                if target is None:
                    LOG.warning(
                        "Node %s moved to state %s while releasing router %s; "
                        "deferring",
                        current.id,
                        state,
                        router_id,
                    )
                    return False
                self.irclient.set_node_provision_state(
                    current, target, wait=True, timeout=timeout
                )
                current = self.irclient.get_node(current.id)
                if not self._release_matches(current, router_id):
                    return False
            final_state = _STATE_MANAGEABLE if park_manageable else _STATE_AVAILABLE
            if current.provision_state != final_state or not self._release_matches(
                current, router_id
            ):
                return False
            # One patch, touching only our own keys.
            cleanup_patch = [
                {"op": "add", "path": "/lessee", "value": None},
                {"op": "add", "path": "/instance_uuid", "value": None},
                {"op": "add", "path": "/instance_name", "value": None},
            ]
            cleanup_patch.append(
                {"op": "remove", "path": f"/extra/{_ROUTER_RELEASE_MARKER}"}
            )
            if _ROUTER_LABEL in _extra(current):
                cleanup_patch.append(
                    {"op": "remove", "path": f"/extra/{_ROUTER_LABEL}"}
                )
            self.irclient.patch_node(
                current,
                cleanup_patch,
                retry_on_conflict=False,
            )
            current = self.irclient.get_node(current.id)
            extra = _extra(current)
            return (
                current.provision_state == final_state
                and not current.instance_id
                and not current.instance_name
                and not current.lessee
                and _ROUTER_RELEASE_MARKER not in extra
                and _ROUTER_LABEL not in extra
            )
        except sdk_exc.NotFoundException:
            # A removed Ironic node has nothing left to release.
            return True
        except Exception:
            LOG.exception(
                "Failed to release node %s for router %s; will retry", node, router_id
            )
            return False

    def _release_matches(self, node: BaremetalNode | None, router_id: str) -> bool:
        if node is None:
            return False
        extra = node.extra or {}
        if not isinstance(extra, dict):
            return False
        return (
            node.driver == _PANOS_DRIVER
            and not node.is_maintenance
            and self.router_id_for_release(node) == router_id
            and extra.get(_ROUTER_RELEASE_MARKER) == router_id
        )

    def release_orphan_node(self, node_id: str, router_id: str) -> bool:
        """Release the exact confirmed orphan, returning cleanup completion."""
        return self._return_node_to_available(
            node_id, router_id, timeout=_RECONCILE_PROVISION_TIMEOUT
        )

    def release_node_for_router(self, router_id: str) -> NodeReleaseResult:
        """Release the router's node and clear its ownership, whatever its state.

        A fully adopted node is ``active`` and is undeployed (triggering
        cleaning); failed or already manageable nodes are parked in
        ``manageable`` after ownership cleanup. An HA secondary goes first: its
        primary's ``instance_uuid`` locks the pair.
        """
        primary = self.node_by_instance_uuid(router_id)
        nodes = self.secondaries_for_router(router_id)
        if primary is not None:
            nodes.append(primary)
        if not nodes:
            return NodeReleaseResult(node=None, released=False)
        results = []
        for node in nodes:
            LOG.info(
                "Releasing node %s bound to router %s (current provision_state=%s)",
                node.id,
                router_id,
                node.provision_state,
            )
            results.append(self._return_node_to_available(node, router_id))
        return NodeReleaseResult(node=primary or nodes[0], released=all(results))
