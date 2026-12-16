"""Periodics run in the OVN maintenance worker.

Neutron and Ironic share no transaction, so an adopt can outlive a failed
router-row insert and a release can fail after the row is gone. Either way a
node is left stamped with a router that does not exist. No synchronous callback
closes that window, so this periodic sweeps it up.

Reconciles Ironic nodes; Palo Alto wiring is only checked, never repaired.
"""

# Recheck MAINTENANCE_NB_IDL_LOCK_NAME on every Neutron upgrade because it is an
# internal Neutron API.
from futurist import periodics
from neutron.common.ovn import constants as ovn_const
from neutron.objects import router as l3_obj
from neutron_lib import context as n_context
from oslo_config import cfg
from oslo_log import log as logging

from neutron_understack import config
from neutron_understack.ironic import IronicClient
from neutron_understack.ironic import is_ha_primary
from neutron_understack.l3_router.palo_alto_wiring import MIRROR_PORT_NAME_PREFIX
from neutron_understack.l3_router.palo_alto_wiring import PaloAltoWiring
from neutron_understack.l3_router.palo_alto_wiring import PaloAltoWiringAmbiguous
from neutron_understack.l3_router.palo_alto_wiring import WiringDrift

LOG = logging.getLogger(__name__)

_DRIFT_WARNINGS = {
    "unwired": (
        "Palo Alto router %(router_id)s%(unit)s: router port %(port_id)s is "
        "missing from its trunk; retry the removal or re-add the interface"
    ),
    "stale": (
        "Palo Alto router %(router_id)s%(unit)s: trunk carries port %(port_id)s, "
        "not a router port; remove that subport by hand"
    ),
    "stale_mirror": (
        "Palo Alto router %(router_id)s, secondary unit: trunk carries mirror port "
        "%(port_id)s, which mirrors no port of this router; remove that subport, "
        "then delete the mirror port"
    ),
    "mismatch": (
        "Palo Alto router %(router_id)s: Neutron port %(port_id)s is linked to it "
        "but its device_id differs; check the port by hand"
    ),
    "no_mirror": (
        "Palo Alto router %(router_id)s, secondary unit: mirror port "
        f"{MIRROR_PORT_NAME_PREFIX}-%(router_id)s-%(port_id)s is missing; "
        "remove and re-add router port %(port_id)s"
    ),
}

# Two sightings one interval apart must outlast a router create: between
# stamping the primary and inserting the router row, an HA create waits on
# Ironic up to three times (primary adopt, secondary manage, secondary adopt).
RECONCILE_SPACING = 1200


class NetdevRouterMaintenancePeriodics:
    """Reconcile netdev-router Ironic state from the OVN maintenance worker.

    Release orphaned Palo Alto nodes to available, or park failed nodes in
    manageable for operator recovery.
    """

    def __init__(self, plugin, ovn_client):
        self._plugin = plugin
        config.register_netdev_reconcile_opts(cfg.CONF)
        # (node_id, router_id) pairs seen orphaned last pass. See
        # _reconcile_once for why both halves of the key matter.
        self._orphans_seen: set[tuple[str, str]] = set()
        self._drift_seen: set[WiringDrift] = set()
        # Routers whose check failed last pass: their traceback is already logged.
        self._check_failing: set[str] = set()
        self._wiring = PaloAltoWiring(self._ironic)
        # Take the maintenance lock so exactly one neutron-server runs these
        # periodics.
        self._idl = ovn_client._nb_idl.idl
        self._idl.set_lock(ovn_const.MAINTENANCE_NB_IDL_LOCK_NAME)

    @property
    def has_lock(self):
        return self._idl.has_lock

    def _ironic(self) -> IronicClient:
        """Build the client during a pass and reuse it.

        Use a method: Neutron evaluates properties during job registration,
        outside the pass's error handler.
        """
        try:
            return self._ironic_ref
        except AttributeError:
            self._ironic_ref = IronicClient()
            return self._ironic_ref

    # Not has_lock_periodic: a pass skipped without the lock must also forget
    # its sightings, or the next one would count as the second in a row.
    @periodics.periodic(spacing=RECONCILE_SPACING, run_immediately=False)
    def reconcile_netdev_routers(self):
        conf = cfg.CONF.netdev_router_reconcile
        if not (self.has_lock and conf.enabled):
            self._orphans_seen.clear()
            self._drift_seen.clear()
            return
        try:
            # One listing serves both the release and the wiring check.
            nodes = self._ironic().panos_reconcile_nodes()
        except Exception:
            self._orphans_seen.clear()
            self._drift_seen.clear()
            LOG.exception("netdev-router reconcile pass failed")
            return
        try:
            self._reconcile_once(nodes)
        except Exception:
            # A failed scan cannot confirm consecutive orphan observations.
            self._orphans_seen.clear()
            LOG.exception("netdev-router reconcile pass failed")
        # The lock can move during the release; then another server checks.
        if not (self.has_lock and conf.wiring_check):
            self._drift_seen.clear()
            return
        try:
            self._check_wiring_once(nodes)
        except Exception:
            self._drift_seen.clear()
            LOG.exception("Palo Alto wiring check failed")

    def _reconcile_once(self, nodes):
        """Release netdev nodes bound to routers that no longer exist.

        Adoption stamps the node before the router row is inserted, so a
        router being created right now is indistinguishable from an orphan.
        Two consecutive sightings put a full interval between the two, with no
        dependence on Ironic and neutron-server agreeing on the clock.

        Keyed on (node, router): a node re-adopted by a different router must
        not inherit the old sighting.
        """
        dry_run = cfg.CONF.netdev_router_reconcile.dry_run
        context = n_context.get_admin_context()

        orphans_now = set()
        secondaries = set()
        for node in nodes:
            if node.is_maintenance:
                continue
            router_id = IronicClient.router_id_for_release(node)
            if not router_id:
                # A pending release marker survives Ironic clearing instance_uuid.
                # Unmarked nodes and conflicting ownership are not ours to release.
                continue
            if l3_obj.Router.objects_exist(context, id=router_id):
                continue
            orphans_now.add((node.id, router_id))
            if IronicClient.holds_router_label(node):
                secondaries.add(node.id)

        confirmed = orphans_now & self._orphans_seen
        # Only carry forward what is still orphaned, so a node that got a live
        # router back does not stay armed for release.
        self._orphans_seen = orphans_now

        if not orphans_now:
            LOG.debug("netdev-router reconcile: no orphaned nodes")
            return

        LOG.info(
            "netdev-router reconcile: %d orphaned node(s), %d confirmed by a "
            "previous pass%s",
            len(orphans_now),
            len(confirmed),
            " (dry run)" if dry_run else "",
        )

        for node_id, router_id in sorted(orphans_now - confirmed):
            LOG.info(
                "Node %s is stamped with router %s which does not exist; "
                "deferring release until the next pass confirms it",
                node_id,
                router_id,
            )

        # HA secondaries first: the primary's instance_uuid is the pair's lock.
        for node_id, router_id in sorted(
            confirmed, key=lambda orphan: (orphan[0] not in secondaries, orphan)
        ):
            if not self.has_lock:
                self._orphans_seen.clear()
                return
            if dry_run:
                LOG.info(
                    "netdev-router reconcile (dry run): would release node %s "
                    "for nonexistent router %s",
                    node_id,
                    router_id,
                )
                continue
            self._release_orphan(node_id, router_id)

    def _check_wiring_once(self, nodes):
        """Warn on drift seen twice in a row; once may be a request in progress."""
        context = n_context.get_admin_context()
        drift_now, kept, failing = set(), set(), set()
        for router_id, ha in self._claimed_routers(nodes).items():
            if not l3_obj.Router.objects_exist(context, id=router_id):
                continue  # orphan: the reconciler's job
            try:
                drift_now.update(self._wiring.wiring_drift(router_id, ha))
                continue
            except Exception as exc:
                # Ambiguity is expected, and a repeat failure's traceback is
                # already logged: one line each.
                if isinstance(exc, PaloAltoWiringAmbiguous) or (
                    router_id in self._check_failing
                ):
                    LOG.warning(
                        "Could not check Palo Alto router %s wiring: %s", router_id, exc
                    )
                else:
                    LOG.exception(
                        "Could not check Palo Alto router %s wiring", router_id
                    )
            failing.add(router_id)
            # Keep its last sightings, so a check that fails every other pass
            # can still warn.
            kept |= {d for d in self._drift_seen if d.router_id == router_id}
        self._check_failing = failing
        for drift in sorted(drift_now & self._drift_seen):
            LOG.warning(
                _DRIFT_WARNINGS[drift.problem],
                {
                    "router_id": drift.router_id,
                    "port_id": drift.port_id,
                    "unit": f", {drift.member} unit" if drift.member else "",
                },
            )
        self._drift_seen = drift_now | kept

    def _claimed_routers(self, nodes) -> dict[str, bool]:
        """Map each claimed router to whether it is an HA pair."""
        routers: dict[str, bool] = {}
        for node in nodes:
            router_id = IronicClient.router_id_for_release(node)
            if not router_id:
                LOG.warning(
                    "Palo Alto node %s has conflicting router ownership; the "
                    "wiring check skips it",
                    node.id,
                )
                continue
            ha = IronicClient.holds_router_label(node) or is_ha_primary(node)
            routers[router_id] = routers.get(router_id, False) or ha
        return routers

    def _release_orphan(self, node_id: str, router_id: str) -> None:
        """Return one orphaned node to the available pool.

        Recheck desired state after the scan: earlier nodes may have taken time
        to release. Ironic then rereads this exact node and verifies ownership
        and maintenance status before acting. Its durable release marker keeps
        partial cleanup discoverable across passes and worker restarts.
        """
        try:
            if l3_obj.Router.objects_exist(n_context.get_admin_context(), id=router_id):
                self._orphans_seen.discard((node_id, router_id))
                return
            LOG.info(
                "Releasing orphaned netdev node %s for nonexistent router %s",
                node_id,
                router_id,
            )
            complete = self._ironic().release_orphan_node(node_id, router_id)
        except Exception:
            LOG.exception(
                "Failed to release orphaned netdev node %s (router %s); will "
                "retry on the next pass",
                node_id,
                router_id,
            )
            return
        if complete:
            self._orphans_seen.discard((node_id, router_id))
