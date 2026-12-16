"""Unit tests for the netdev-router reconciler periodic.

Registration tests use Neutron's maintenance discovery. Reconciliation tests
inject the client and lock state to isolate the scan logic.
"""

import typing
from types import SimpleNamespace

import pytest
from keystoneauth1.exceptions import NoMatchingPlugin
from neutron.plugins.ml2.drivers.ovn.mech_driver.ovsdb import maintenance
from openstack.baremetal.v1.node import Node
from oslo_config import cfg
from oslo_config import fixture as config_fixture

from neutron_understack import config as understack_config
from neutron_understack import ironic
from neutron_understack.l3_router.palo_alto_wiring import DriftProblem
from neutron_understack.l3_router.palo_alto_wiring import PaloAltoWiringAmbiguous
from neutron_understack.l3_router.palo_alto_wiring import WiringDrift
from neutron_understack.maintenance import _DRIFT_WARNINGS
from neutron_understack.maintenance import RECONCILE_SPACING
from neutron_understack.maintenance import NetdevRouterMaintenancePeriodics


@pytest.fixture
def reconcile_conf():
    conf = config_fixture.Config(cfg.CONF)
    conf.setUp()
    understack_config.register_netdev_reconcile_opts(cfg.CONF)
    yield conf
    conf.cleanUp()


@pytest.fixture
def uninitialized_periodics(mocker, reconcile_conf):
    idl = SimpleNamespace(has_lock=True, set_lock=mocker.Mock())
    ovn_client = SimpleNamespace(_nb_idl=SimpleNamespace(idl=idl))
    return NetdevRouterMaintenancePeriodics(plugin=None, ovn_client=ovn_client)


class TestClientInitialization:
    @pytest.mark.parametrize("enabled", [True, False])
    def test_registration_does_not_initialize_ironic(
        self, mocker, reconcile_conf, uninitialized_periodics, enabled
    ):
        reconcile_conf.config(group="netdev_router_reconcile", enabled=enabled)
        constructor = mocker.patch(
            "neutron_understack.maintenance.IronicClient",
            side_effect=NoMatchingPlugin("invalid-auth-plugin"),
        )
        worker = maintenance.MaintenanceThread()

        worker.add_periodics(uninitialized_periodics)

        constructor.assert_not_called()
        assert [callback for callback, _, _ in worker._callables] == [
            uninitialized_periodics.reconcile_netdev_routers,
        ]
        if not enabled:
            uninitialized_periodics.reconcile_netdev_routers()
            constructor.assert_not_called()

    def test_initialization_failure_is_retried_on_next_pass(
        self, mocker, reconcile_conf, uninitialized_periodics
    ):
        reconcile_conf.config(group="netdev_router_reconcile", enabled=True)
        client = mocker.Mock()
        client.panos_reconcile_nodes.return_value = []
        constructor = mocker.patch(
            "neutron_understack.maintenance.IronicClient",
            side_effect=[NoMatchingPlugin("invalid-auth-plugin"), client],
        )
        mocker.patch("neutron_understack.maintenance.n_context.get_admin_context")
        obj = uninitialized_periodics
        obj._orphans_seen = {("n1", "r1")}

        obj.reconcile_netdev_routers()

        assert obj._orphans_seen == set()
        client.panos_reconcile_nodes.assert_not_called()

        obj.reconcile_netdev_routers()
        obj.reconcile_netdev_routers()

        assert constructor.call_count == 2
        assert client.panos_reconcile_nodes.call_count == 2
        client.release_orphan_node.assert_not_called()


def _node(mocker, node_id, router_id, extra=None):
    return Node(id=node_id, instance_id=router_id, extra={} if extra is None else extra)


def _periodics(mocker, nodes=(), live_router_ids=()):
    """Build a reconciler with Ironic and the Neutron router table mocked."""
    obj = NetdevRouterMaintenancePeriodics.__new__(NetdevRouterMaintenancePeriodics)
    obj._orphans_seen = set()
    obj._drift_seen = set()
    obj._check_failing = set()
    obj._wiring = mocker.Mock()
    obj._wiring.wiring_drift.return_value = []
    obj._idl = mocker.Mock(has_lock=True)
    obj._ironic_ref = mocker.Mock()
    obj._ironic_ref.panos_reconcile_nodes.return_value = list(nodes)
    obj._ironic_ref.release_orphan_node.return_value = True

    mocker.patch("neutron_understack.maintenance.n_context.get_admin_context")
    live = set(live_router_ids)
    mocker.patch(
        "neutron_understack.maintenance.l3_obj.Router.objects_exist",
        side_effect=lambda context, id: id in live,
    )
    return obj


def _reconcile(obj):
    obj._reconcile_once(obj._ironic_ref.panos_reconcile_nodes())


def _check_wiring(obj):
    obj._check_wiring_once(obj._ironic_ref.panos_reconcile_nodes())


def _released_router_ids(obj):
    return [call.args[1] for call in obj._ironic_ref.release_orphan_node.call_args_list]


class TestOrphanConfirmation:
    def test_first_sighting_only_defers(self, mocker, reconcile_conf):
        # Adoption stamps instance_uuid before the router row exists, so a
        # router being created right now looks exactly like an orphan. One
        # sighting must never be enough to release.
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])

        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == {("n1", "r1")}

    def test_sightings_outlast_the_slowest_router_create(self):
        # See RECONCILE_SPACING: an HA create waits on Ironic up to three times.
        assert 3 * ironic._PROVISION_TIMEOUT < RECONCILE_SPACING

    def test_second_sighting_releases(self, mocker, reconcile_conf):
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])

        _reconcile(obj)
        _reconcile(obj)

        assert _released_router_ids(obj) == ["r1"]

    def test_live_router_node_is_never_touched(self, mocker, reconcile_conf):
        obj = _periodics(
            mocker, nodes=[_node(mocker, "n1", "r1")], live_router_ids=["r1"]
        )

        _reconcile(obj)
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == set()

    def test_router_appearing_between_passes_disarms_the_node(
        self, mocker, reconcile_conf
    ):
        # The in-flight create completes between passes: the sighting from the
        # first pass must not survive to authorize a release.
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])
        _reconcile(obj)

        mocker.patch(
            "neutron_understack.maintenance.l3_obj.Router.objects_exist",
            return_value=True,
        )
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == set()

    def test_readopted_node_must_be_reconfirmed(self, mocker, reconcile_conf):
        # n1 looked orphaned holding r1; by the next pass it has been freed and
        # re-adopted by r2, whose router row is still being inserted. Keying the
        # sighting on the node alone would release r2's in-flight adoption.
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])
        _reconcile(obj)

        obj._ironic_ref.panos_reconcile_nodes.return_value = [_node(mocker, "n1", "r2")]
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == {("n1", "r2")}

    def test_node_without_a_stamp_is_ignored(self, mocker, reconcile_conf):
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", None)])

        _reconcile(obj)
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == set()

    def test_marker_only_node_is_reconciled(self, mocker, reconcile_conf):
        obj = _periodics(
            mocker,
            nodes=[
                _node(
                    mocker,
                    "n1",
                    None,
                    extra={"understack_router_release": "r1"},
                )
            ],
        )

        _reconcile(obj)
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_called_once_with("n1", "r1")

    def test_conflicting_marker_is_ignored(self, mocker, reconcile_conf):
        obj = _periodics(
            mocker,
            nodes=[
                _node(
                    mocker,
                    "n1",
                    "r2",
                    extra={"understack_router_release": "r1"},
                )
            ],
        )

        _reconcile(obj)
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == set()

    def test_only_the_orphans_are_released(self, mocker, reconcile_conf):
        obj = _periodics(
            mocker,
            nodes=[
                _node(mocker, "n1", "live"),
                _node(mocker, "n2", "gone"),
                _node(mocker, "n3", "also-gone"),
            ],
            live_router_ids=["live"],
        )

        _reconcile(obj)
        _reconcile(obj)

        assert sorted(_released_router_ids(obj)) == ["also-gone", "gone"]

    def test_a_node_in_maintenance_is_never_released(self, mocker, reconcile_conf):
        # Listed for the wiring check, so the reconciler must skip it itself.
        node = Node(id="n1", instance_id="r-gone", extra={}, is_maintenance=True)
        obj = _periodics(mocker, nodes=[node])

        _reconcile(obj)
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()


class TestReleaseFailureHandling:
    def test_router_reappearing_before_release_disarms_candidate(
        self, mocker, reconcile_conf
    ):
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])
        exists = mocker.patch(
            "neutron_understack.maintenance.l3_obj.Router.objects_exist"
        )
        exists.side_effect = [False, False, True]

        _reconcile(obj)
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == set()

    def test_one_failing_node_does_not_stop_the_sweep(self, mocker, reconcile_conf):
        obj = _periodics(
            mocker,
            nodes=[_node(mocker, "n1", "r1"), _node(mocker, "n2", "r2")],
        )
        obj._ironic_ref.release_orphan_node.side_effect = [
            RuntimeError("ironic down"),
            True,
        ]

        _reconcile(obj)
        _reconcile(obj)

        assert _released_router_ids(obj) == ["r1", "r2"]

    def test_failed_release_stays_a_candidate(self, mocker, reconcile_conf):
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])
        obj._ironic_ref.release_orphan_node.side_effect = RuntimeError("boom")

        _reconcile(obj)
        _reconcile(obj)

        # Still orphaned and still armed, so the next pass retries.
        assert obj._orphans_seen == {("n1", "r1")}

    def test_incomplete_release_stays_a_candidate(self, mocker, reconcile_conf):
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])
        obj._ironic_ref.release_orphan_node.return_value = False
        obj._ironic_ref.release_orphan_node.side_effect = None

        _reconcile(obj)
        _reconcile(obj)

        assert _released_router_ids(obj) == ["r1"]
        assert obj._orphans_seen == {("n1", "r1")}
        _reconcile(obj)
        assert _released_router_ids(obj) == ["r1", "r1"]


class TestConfigGates:
    def test_dry_run_reports_without_releasing(self, mocker, reconcile_conf):
        reconcile_conf.config(group="netdev_router_reconcile", dry_run=True)
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])

        _reconcile(obj)
        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == {("n1", "r1")}

    @pytest.mark.parametrize("skip", ["disabled", "no_lock"])
    def test_a_skipped_pass_reads_nothing_and_forgets(
        self, mocker, reconcile_conf, skip
    ):
        # Otherwise the next sighting would count as the second in a row.
        reconcile_conf.config(
            group="netdev_router_reconcile", enabled=skip != "disabled"
        )
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])
        obj._idl.has_lock = skip != "no_lock"
        obj._orphans_seen = {("n1", "r1")}
        obj._drift_seen = {_DRIFT}

        obj.reconcile_netdev_routers()

        obj._ironic_ref.panos_reconcile_nodes.assert_not_called()
        assert obj._orphans_seen == obj._drift_seen == set()

    def test_a_failed_pass_never_escapes_the_periodic(self, mocker, reconcile_conf):
        # A failed scan is logged and retried on the next scheduled pass.
        reconcile_conf.config(group="netdev_router_reconcile", enabled=True)
        obj = _periodics(mocker, nodes=[])
        obj._orphans_seen = {("n1", "r1")}
        obj._ironic_ref.panos_reconcile_nodes.side_effect = RuntimeError("ironic down")

        obj.reconcile_netdev_routers()

        assert obj._orphans_seen == set()

    def test_one_listing_serves_both_checks(self, mocker, reconcile_conf):
        reconcile_conf.config(group="netdev_router_reconcile", enabled=True)
        obj = _periodics(
            mocker, nodes=[_node(mocker, "n1", "r1")], live_router_ids=["r1"]
        )

        obj.reconcile_netdev_routers()

        obj._ironic_ref.panos_reconcile_nodes.assert_called_once_with()
        obj._wiring.wiring_drift.assert_called_once_with("r1", False)

    def test_a_failed_release_still_checks_wiring(self, mocker, reconcile_conf):
        # Otherwise a release that always fails would hide all drift.
        obj = _periodics(
            mocker, nodes=[_node(mocker, "n1", "r1")], live_router_ids=["r1"]
        )
        mocker.patch.object(obj, "_reconcile_once", side_effect=RuntimeError("db"))

        obj.reconcile_netdev_routers()

        obj._wiring.wiring_drift.assert_called_once_with("r1", False)

    def test_losing_the_lock_mid_pass_skips_the_wiring_check(
        self, mocker, reconcile_conf
    ):
        # Another server holds it now; both would log the same drift.
        obj = _periodics(
            mocker, nodes=[_node(mocker, "n1", "r1")], live_router_ids=["r1"]
        )
        obj._drift_seen = {_DRIFT}

        def lose_lock(nodes):
            obj._idl.has_lock = False

        mocker.patch.object(obj, "_reconcile_once", side_effect=lose_lock)

        obj.reconcile_netdev_routers()

        obj._wiring.wiring_drift.assert_not_called()
        assert obj._drift_seen == set()

    def test_lost_lock_before_release_clears_confirmation(self, mocker, reconcile_conf):
        obj = _periodics(mocker, nodes=[_node(mocker, "n1", "r1")])
        _reconcile(obj)
        obj._idl.has_lock = False

        _reconcile(obj)

        obj._ironic_ref.release_orphan_node.assert_not_called()
        assert obj._orphans_seen == set()


_DRIFT = WiringDrift("r1", "intf-1", "unwired")


class TestWiringCheck:
    def test_every_drift_problem_has_a_warning(self):
        # A missing or broken message would silently fail every pass.
        assert set(_DRIFT_WARNINGS) == set(typing.get_args(DriftProblem))
        for message in _DRIFT_WARNINGS.values():
            assert "p1" in message % {"router_id": "r1", "port_id": "p1", "unit": ""}

    def test_drift_is_warned_only_on_the_second_pass(self, mocker, reconcile_conf):
        # One sighting can be an attach or removal still in progress.
        obj = _periodics(
            mocker, nodes=[_node(mocker, "n1", "r1")], live_router_ids=["r1"]
        )
        obj._wiring.wiring_drift.return_value = [_DRIFT]
        log = mocker.patch("neutron_understack.maintenance.LOG")

        _check_wiring(obj)
        log.warning.assert_not_called()

        _check_wiring(obj)
        log.warning.assert_called_once()
        message, args = log.warning.call_args.args
        # A standalone router has no units to name.
        assert (message % args).startswith(
            "Palo Alto router r1: router port intf-1 is missing"
        )

    def test_both_units_of_a_live_routers_pair_are_checked(
        self, mocker, reconcile_conf
    ):
        primary = _node(mocker, "n1", "r1")
        secondary = _node(mocker, "n2", None, extra={"understack_router_id": "r1"})
        orphan = _node(mocker, "n3", "gone")
        obj = _periodics(
            mocker, nodes=[primary, secondary, orphan], live_router_ids=["r1"]
        )

        _check_wiring(obj)

        obj._wiring.wiring_drift.assert_called_once_with("r1", True)

    def test_a_primary_without_its_secondary_is_still_checked_as_ha(
        self, mocker, reconcile_conf
    ):
        # The secondary is not listed (maintenance or lost label).
        primary = Node(id="n1", instance_id="r1", extra={}, traits=["CUSTOM_PRIMARY"])
        obj = _periodics(mocker, nodes=[primary], live_router_ids=["r1"])

        _check_wiring(obj)

        obj._wiring.wiring_drift.assert_called_once_with("r1", True)

    def test_a_failed_check_keeps_the_routers_last_sightings(
        self, mocker, reconcile_conf
    ):
        # A check that fails every other pass must still be able to warn.
        obj = _periodics(
            mocker, nodes=[_node(mocker, "n1", "r1")], live_router_ids=["r1"]
        )
        obj._drift_seen = {_DRIFT}
        obj._wiring.wiring_drift.side_effect = PaloAltoWiringAmbiguous(
            count=2, kind="trunk", name="t", ids="t1, t2"
        )
        log = mocker.patch("neutron_understack.maintenance.LOG")

        _check_wiring(obj)

        assert obj._drift_seen == {_DRIFT}
        log.exception.assert_not_called()  # an expected state, not a crash
        log.warning.assert_called_once()

    def test_a_router_that_keeps_failing_logs_one_traceback(
        self, mocker, reconcile_conf
    ):
        obj = _periodics(
            mocker, nodes=[_node(mocker, "n1", "r1")], live_router_ids=["r1"]
        )
        obj._wiring.wiring_drift.side_effect = RuntimeError("db down")
        log = mocker.patch("neutron_understack.maintenance.LOG")

        _check_wiring(obj)
        _check_wiring(obj)

        log.exception.assert_called_once()
        log.warning.assert_called_once()  # one line on the repeat

    def test_turned_off_checks_no_wiring(self, mocker, reconcile_conf):
        reconcile_conf.config(group="netdev_router_reconcile", wiring_check=False)
        obj = _periodics(
            mocker, nodes=[_node(mocker, "n1", "r1")], live_router_ids=["r1"]
        )
        obj._drift_seen = {_DRIFT}

        obj.reconcile_netdev_routers()

        obj._wiring.wiring_drift.assert_not_called()
        assert obj._drift_seen == set()


class TestHaPairRelease:
    def test_an_orphaned_secondary_is_released_before_its_primary(
        self, mocker, reconcile_conf
    ):
        # The primary's instance_uuid is the pair's lock, so it goes last. The
        # IDs sort the other way round, so the order is not an accident.
        primary = _node(mocker, "a-primary", "r1")
        secondary = _node(
            mocker, "z-secondary", None, extra={"understack_router_id": "r1"}
        )
        obj = _periodics(mocker, nodes=[primary, secondary])

        _reconcile(obj)
        _reconcile(obj)

        released = [
            call.args[0] for call in obj._ironic_ref.release_orphan_node.call_args_list
        ]
        assert released == ["z-secondary", "a-primary"]
