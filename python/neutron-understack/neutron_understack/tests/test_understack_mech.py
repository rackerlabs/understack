import importlib
import logging
import pathlib
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from neutron_lib import constants as p_const
from neutron_lib.api.definitions import portbindings
from neutron_lib.plugins.ml2 import api

from neutron_understack import trunk
from neutron_understack import understack_mech

MECH_UTILS = "neutron_understack.understack_mech.utils"


def _port_update_context(original, current):
    return SimpleNamespace(
        original=original,
        current=current,
        plugin_context="plugin-context",
    )


class TestUpdatePortPreCommit:
    def test_validates_when_port_becomes_router_interface(
        self, mocker, understack_driver
    ):
        original = {
            "id": "port-a",
            "network_id": "network-a",
            "device_owner": "",
            "device_id": "",
            "fixed_ips": [{"subnet_id": "subnet-a"}],
        }
        current = {
            **original,
            "device_owner": p_const.DEVICE_OWNER_ROUTER_INTF,
            "device_id": "router-a",
        }
        validate = mocker.patch(
            "neutron_understack.understack_mech.svi_router.validate_svi_router_port",
            return_value=True,
        )

        understack_driver.update_port_precommit(_port_update_context(original, current))

        validate.assert_called_once_with("plugin-context", current)

    def test_validates_when_router_interface_fixed_ips_change(
        self, mocker, understack_driver
    ):
        original = {
            "id": "port-a",
            "network_id": "network-a",
            "device_owner": p_const.DEVICE_OWNER_ROUTER_INTF,
            "device_id": "router-a",
            "fixed_ips": [{"subnet_id": "subnet-a"}],
        }
        current = {
            **original,
            "fixed_ips": [
                {"subnet_id": "subnet-a"},
                {"subnet_id": "subnet-b"},
            ],
        }
        validate = mocker.patch(
            "neutron_understack.understack_mech.svi_router.validate_svi_router_port",
            return_value=True,
        )

        understack_driver.update_port_precommit(_port_update_context(original, current))

        validate.assert_called_once_with("plugin-context", current)

    def test_validates_remaining_subnets_when_fixed_ip_removed(
        self, mocker, understack_driver
    ):
        original = {
            "id": "port-a",
            "network_id": "network-a",
            "device_owner": p_const.DEVICE_OWNER_ROUTER_INTF,
            "device_id": "router-a",
            "fixed_ips": [
                {"subnet_id": "subnet-a"},
                {"subnet_id": "subnet-b"},
            ],
        }
        current = {
            **original,
            "fixed_ips": [{"subnet_id": "subnet-a"}],
        }
        validate = mocker.patch(
            "neutron_understack.understack_mech.svi_router.validate_svi_router_port",
            return_value=True,
        )

        understack_driver.update_port_precommit(_port_update_context(original, current))

        validate.assert_called_once_with("plugin-context", current)

    def test_skips_router_interface_without_relevant_update(
        self, mocker, understack_driver
    ):
        original = {
            "id": "port-a",
            "network_id": "network-a",
            "device_owner": p_const.DEVICE_OWNER_ROUTER_INTF,
            "device_id": "router-a",
            "fixed_ips": [{"subnet_id": "subnet-a"}],
        }
        current = {**original, "name": "new-name"}
        validate = mocker.patch(
            "neutron_understack.understack_mech.svi_router.validate_svi_router_port"
        )

        understack_driver.update_port_precommit(_port_update_context(original, current))

        validate.assert_not_called()

    def test_skips_non_router_interface_update(self, mocker, understack_driver):
        original = {
            "id": "port-a",
            "network_id": "network-a",
            "device_owner": "",
            "device_id": "",
            "fixed_ips": [{"subnet_id": "subnet-a"}],
        }
        current = {**original, "fixed_ips": [{"subnet_id": "subnet-b"}]}
        validate = mocker.patch(
            "neutron_understack.understack_mech.svi_router.validate_svi_router_port"
        )

        understack_driver.update_port_precommit(_port_update_context(original, current))

        validate.assert_not_called()


class TestUpdatePortPostCommit:
    """Only the unbind transition does work here.

    Reconciling the switch belongs to the undersync driver now; the only thing
    this hook still owns is releasing the tenant network's segment.
    """

    def test_does_nothing_for_a_port_that_is_still_bound(
        self, mocker, understack_driver, port_context
    ):
        cleanup = mocker.patch.object(understack_driver, "_tenant_network_port_cleanup")

        understack_driver.update_port_postcommit(port_context)

        cleanup.assert_not_called()

    def test_cleans_up_when_the_port_is_unbound(
        self, mocker, understack_driver, port_context
    ):
        port_context._binding.vif_type = portbindings.VIF_TYPE_UNBOUND
        cleanup = mocker.patch.object(understack_driver, "_tenant_network_port_cleanup")

        understack_driver.update_port_postcommit(port_context)

        cleanup.assert_called_once_with(port_context)

    def test_skips_non_baremetal_port(self, mocker, understack_driver, port_context):
        port_context._binding.vif_type = portbindings.VIF_TYPE_UNBOUND
        port_context.current[portbindings.VNIC_TYPE] = portbindings.VNIC_NORMAL
        cleanup = mocker.patch.object(understack_driver, "_tenant_network_port_cleanup")

        understack_driver.update_port_postcommit(port_context)

        cleanup.assert_not_called()


class TestDeletePortPostCommit:
    def test_skips_non_baremetal_port(self, mocker, understack_driver, port_context):
        port_context.current[portbindings.VNIC_TYPE] = portbindings.VNIC_NORMAL
        find_segment = mocker.patch(f"{MECH_UTILS}.network_segment_by_physnet")

        understack_driver.delete_port_postcommit(port_context)

        find_segment.assert_not_called()

    def test_releases_unused_dynamic_segment_on_tenant_network(
        self, mocker, understack_driver, port_context
    ):
        """Deleting a still-bound tenant port must release its dynamic segment.

        This is the only way it gets released: unlike an explicit unbind
        (update_port_postcommit -> _tenant_network_port_cleanup), a direct
        delete never goes through that transition. The switch reconcile is the
        undersync driver's job, tested there.
        """
        segment = mocker.Mock(id="segment-a", is_dynamic=True)
        find_segment = mocker.patch(
            f"{MECH_UTILS}.network_segment_by_physnet", return_value=segment
        )
        mocker.patch(f"{MECH_UTILS}.ports_bound_to_segment", return_value=[])
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")

        understack_driver.delete_port_postcommit(port_context)

        find_segment.assert_called_once_with(
            port_context.current["network_id"], "physnet"
        )
        release.assert_called_once_with("segment-a")

    def test_keeps_segment_still_bound_to_other_ports(
        self, mocker, understack_driver, port_context
    ):
        segment = mocker.Mock(id="segment-a")
        mocker.patch(f"{MECH_UTILS}.network_segment_by_physnet", return_value=segment)
        mocker.patch(
            f"{MECH_UTILS}.ports_bound_to_segment", return_value=["other-port"]
        )
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")

        understack_driver.delete_port_postcommit(port_context)

        release.assert_not_called()

    def test_keeps_non_dynamic_segment(self, mocker, understack_driver, port_context):
        segment = mocker.Mock(id="segment-a", is_dynamic=False)
        mocker.patch(f"{MECH_UTILS}.network_segment_by_physnet", return_value=segment)
        mocker.patch(f"{MECH_UTILS}.ports_bound_to_segment", return_value=[])
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")

        understack_driver.delete_port_postcommit(port_context)

        release.assert_not_called()

    def test_skips_release_when_no_segment_found(
        self, mocker, understack_driver, port_context
    ):
        mocker.patch(f"{MECH_UTILS}.network_segment_by_physnet", return_value=None)
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")

        understack_driver.delete_port_postcommit(port_context)

        release.assert_not_called()

    def test_releases_unused_segment_on_provisioning_network(
        self, mocker, understack_driver, port_context
    ):
        """The provisioning network is not special: an unused segment is freed.

        Its dynamic segment is reference counted like any other, so the last
        provisioning port to go away returns the VLAN to the pool.
        """
        segment = mocker.Mock(id="segment-a", is_dynamic=True)
        mocker.patch(f"{MECH_UTILS}.network_segment_by_physnet", return_value=segment)
        mocker.patch(f"{MECH_UTILS}.ports_bound_to_segment", return_value=[])
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")

        understack_driver.delete_port_postcommit(port_context)

        release.assert_called_once_with("segment-a")


class TestBindPort:
    def test_does_not_bind_vlan_only_segments(
        self,
        mocker,
        port_context,
        understack_driver,
        vlan_network_segment,
    ):
        """At level 1 understack receives only the VLAN segment and should do nothing.

        undersync is responsible for that binding.
        """
        port_context._prepare_to_bind([vlan_network_segment])
        mocker.patch.object(port_context, "continue_binding")

        understack_driver.bind_port(port_context)

        port_context.continue_binding.assert_not_called()

    def test_uses_existing_vlan_segment(
        self,
        mocker,
        port_context,
        understack_driver,
        vlan_network_segment,
    ):
        """When a VLAN segment already exists for the physnet, reuse it.

        It should not allocate a new dynamic segment.
        """
        mocker.patch.object(port_context, "allocate_dynamic_segment")
        mocker.patch.object(port_context, "continue_binding")
        mocker.patch(
            "neutron_understack.understack_mech.utils.vlan_segment_for_physnet",
            return_value=vlan_network_segment,
        )
        port_context._prepare_to_bind(port_context.network.network_segments)

        understack_driver.bind_port(port_context)

        port_context.allocate_dynamic_segment.assert_not_called()
        vxlan_segment = next(
            s
            for s in port_context.network.network_segments
            if s[api.NETWORK_TYPE] == "vxlan"
        )
        port_context.continue_binding.assert_called_once_with(
            segment_id=vxlan_segment[api.ID],
            next_segments_to_bind=[vlan_network_segment],
        )

    def test_with_no_trunk(
        self,
        mocker,
        port_context,
        understack_driver,
        understack_trunk_driver,
        vlan_network_segment,
    ):
        mocker.patch.object(
            port_context, "allocate_dynamic_segment", return_value=vlan_network_segment
        )
        mocker.patch.object(port_context, "continue_binding")
        port_context._prepare_to_bind(port_context.network.network_segments)

        understack_driver.bind_port(port_context)
        understack_driver.trunk_driver = understack_trunk_driver

        port_context.allocate_dynamic_segment.assert_called_once()
        vxlan_segment = next(
            s
            for s in port_context.network.network_segments
            if s[api.NETWORK_TYPE] == "vxlan"
        )
        port_context.continue_binding.assert_called_once_with(
            segment_id=vxlan_segment[api.ID],
            next_segments_to_bind=[vlan_network_segment],
        )

    def test_releases_allocated_segment_when_trunk_check_fails(
        self,
        mocker,
        port_context,
        understack_driver,
        understack_trunk_driver,
        vlan_network_segment,
    ):
        """A native VLAN that collides with a subport must not leak its segment."""
        port_context.current["trunk_details"] = {"trunk_id": "trunk-a"}
        mocker.patch.object(
            port_context, "allocate_dynamic_segment", return_value=vlan_network_segment
        )
        mocker.patch(f"{MECH_UTILS}.ports_bound_to_segment", return_value=[])
        understack_driver.trunk_driver = understack_trunk_driver
        mocker.patch.object(
            understack_driver.trunk_driver,
            "configure_trunk",
            side_effect=trunk.SubportSegmentationIDError(
                seg_id=vlan_network_segment[api.SEGMENTATION_ID],
                subport_id="subport-a",
                physical_network=vlan_network_segment[api.PHYSICAL_NETWORK],
            ),
        )
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")
        port_context._prepare_to_bind(port_context.network.network_segments)

        with pytest.raises(trunk.SubportSegmentationIDError):
            understack_driver._bind_port_segment(
                port_context,
                next(
                    s
                    for s in port_context.network.network_segments
                    if s[api.NETWORK_TYPE] == "vxlan"
                ),
            )

        release.assert_called_once_with(vlan_network_segment[api.ID])

    def _fail_trunk_bind(self, mocker, port_context, driver, trunk_driver, segment):
        port_context.current["trunk_details"] = {"trunk_id": "trunk-a"}
        mocker.patch.object(
            port_context, "allocate_dynamic_segment", return_value=segment
        )
        mocker.patch(f"{MECH_UTILS}.ports_bound_to_segment", return_value=[])
        driver.trunk_driver = trunk_driver
        mocker.patch.object(
            trunk_driver,
            "configure_trunk",
            side_effect=trunk.SubportSegmentationIDError(
                seg_id=segment[api.SEGMENTATION_ID],
                subport_id="subport-a",
                trunk_id="trunk-a",
                physical_network=segment[api.PHYSICAL_NETWORK],
            ),
        )
        port_context._prepare_to_bind(port_context.network.network_segments)
        vxlan = next(
            s
            for s in port_context.network.network_segments
            if s[api.NETWORK_TYPE] == "vxlan"
        )
        with pytest.raises(trunk.SubportSegmentationIDError):
            driver._bind_port_segment(port_context, vxlan)

    def test_cleans_subports_when_trunk_configuration_fails(
        self,
        mocker,
        port_context,
        understack_driver,
        understack_trunk_driver,
        vlan_network_segment,
    ):
        clean_trunk = mocker.patch.object(understack_trunk_driver, "clean_trunk")
        mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")

        self._fail_trunk_bind(
            mocker,
            port_context,
            understack_driver,
            understack_trunk_driver,
            vlan_network_segment,
        )

        clean_trunk.assert_called_once_with({"trunk_id": "trunk-a"}, port_context.host)

    def test_original_error_survives_failing_subport_cleanup(
        self,
        mocker,
        port_context,
        understack_driver,
        understack_trunk_driver,
        vlan_network_segment,
    ):
        """A cleanup failure must not replace the error that failed the bind."""
        mocker.patch.object(
            understack_trunk_driver,
            "clean_trunk",
            side_effect=RuntimeError("db went away"),
        )
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")

        self._fail_trunk_bind(
            mocker,
            port_context,
            understack_driver,
            understack_trunk_driver,
            vlan_network_segment,
        )

        release.assert_called_once_with(vlan_network_segment[api.ID])

    def test_original_error_survives_failing_native_release(
        self,
        mocker,
        port_context,
        understack_driver,
        understack_trunk_driver,
        vlan_network_segment,
    ):
        mocker.patch.object(understack_trunk_driver, "clean_trunk")
        mocker.patch(
            f"{MECH_UTILS}.release_dynamic_segment",
            side_effect=RuntimeError("db went away"),
        )

        self._fail_trunk_bind(
            mocker,
            port_context,
            understack_driver,
            understack_trunk_driver,
            vlan_network_segment,
        )

    def test_keeps_allocated_segment_when_other_ports_are_bound(
        self,
        mocker,
        port_context,
        understack_driver,
        understack_trunk_driver,
        vlan_network_segment,
    ):
        """allocate_dynamic_segment can return a segment another port is using."""
        port_context.current["trunk_details"] = {"trunk_id": "trunk-a"}
        mocker.patch.object(
            port_context, "allocate_dynamic_segment", return_value=vlan_network_segment
        )
        mocker.patch(
            f"{MECH_UTILS}.ports_bound_to_segment", return_value=["other-port"]
        )
        understack_driver.trunk_driver = understack_trunk_driver
        mocker.patch.object(
            understack_driver.trunk_driver,
            "configure_trunk",
            side_effect=trunk.SubportSegmentationIDError(
                seg_id=vlan_network_segment[api.SEGMENTATION_ID],
                subport_id="subport-a",
                physical_network=vlan_network_segment[api.PHYSICAL_NETWORK],
            ),
        )
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")
        port_context._prepare_to_bind(port_context.network.network_segments)

        with pytest.raises(trunk.SubportSegmentationIDError):
            understack_driver._bind_port_segment(
                port_context,
                next(
                    s
                    for s in port_context.network.network_segments
                    if s[api.NETWORK_TYPE] == "vxlan"
                ),
            )

        release.assert_not_called()

    def test_keeps_reused_segment_when_trunk_check_fails(
        self,
        mocker,
        port_context,
        understack_driver,
        understack_trunk_driver,
        vlan_network_segment,
    ):
        """A segment that already existed is not ours to release."""
        port_context.current["trunk_details"] = {"trunk_id": "trunk-a"}
        mocker.patch(
            f"{MECH_UTILS}.vlan_segment_for_physnet",
            return_value=vlan_network_segment,
        )
        understack_driver.trunk_driver = understack_trunk_driver
        mocker.patch.object(
            understack_driver.trunk_driver,
            "configure_trunk",
            side_effect=trunk.SubportSegmentationIDError(
                seg_id=vlan_network_segment[api.SEGMENTATION_ID],
                subport_id="subport-a",
                physical_network=vlan_network_segment[api.PHYSICAL_NETWORK],
            ),
        )
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")
        port_context._prepare_to_bind(port_context.network.network_segments)

        with pytest.raises(trunk.SubportSegmentationIDError):
            understack_driver._bind_port_segment(
                port_context,
                next(
                    s
                    for s in port_context.network.network_segments
                    if s[api.NETWORK_TYPE] == "vxlan"
                ),
            )

        release.assert_not_called()

    def test_refuses_unsupported_vnic_type(
        self, mocker, port_context, understack_driver
    ):
        port_context.current[portbindings.VNIC_TYPE] = portbindings.VNIC_DIRECT
        mocker.patch.object(port_context, "continue_binding")
        port_context._prepare_to_bind(port_context.network.network_segments)

        understack_driver.bind_port(port_context)

        port_context.continue_binding.assert_not_called()

    @pytest.mark.parametrize(
        "binding_profile", [{"physical_network": None}], indirect=True
    )
    def test_does_not_bind_when_physical_network_missing(
        self, mocker, caplog, port_context, understack_driver
    ):
        """physical_network is required: there is no fallback lookup any more.

        Without it we cannot tell which VLAN group to allocate a segment in, so
        binding is refused and the reason is logged rather than failing silently.
        """
        mocker.patch.object(port_context, "continue_binding")
        port_context._prepare_to_bind(port_context.network.network_segments)
        caplog.set_level(logging.ERROR, logger=understack_mech.LOG.name)

        understack_driver.bind_port(port_context)

        port_context.continue_binding.assert_not_called()
        assert "physical_network is required" in caplog.text
        assert port_context.current["id"] in caplog.text

    @pytest.mark.parametrize("port_dict", [{"trunk": True}], indirect=True)
    def test_with_trunk_details(
        self, mocker, understack_driver, port_context, understack_trunk_driver
    ):
        mocker.patch(
            "neutron_understack.utils.fetch_subport_network_id", return_value="112233"
        )
        mocker.patch.object(port_context, "continue_binding")
        port_context._prepare_to_bind(port_context.network.network_segments)

        understack_driver.trunk_driver = understack_trunk_driver
        configure_trunk = mocker.patch.object(
            understack_driver.trunk_driver, "configure_trunk"
        )
        understack_driver.bind_port(port_context)
        configure_trunk.assert_called_once_with(
            trunk_details=port_context.current["trunk_details"],
            port_id=port_context.current["id"],
            physical_network="physnet",
            native_vlan_id=666,
        )
        port_context.continue_binding.assert_called_once()

    @pytest.mark.parametrize("port_dict", [{"trunk": True}], indirect=True)
    def test_rejects_new_native_vlan_used_by_existing_subport_before_binding(
        self, mocker, understack_driver, port_context, understack_trunk_driver
    ):
        port_context.current["trunk_details"]["sub_ports"][0]["segmentation_id"] = 666
        mocker.patch.object(port_context, "continue_binding")
        port_context._prepare_to_bind(port_context.network.network_segments)
        mocker.patch(
            "neutron_understack.utils.fetch_network_node_trunk_id",
            return_value="network-node-trunk",
        )
        mocker.patch(f"{MECH_UTILS}.ports_bound_to_segment", return_value=[])
        release = mocker.patch(f"{MECH_UTILS}.release_dynamic_segment")
        understack_driver.trunk_driver = understack_trunk_driver

        with pytest.raises(trunk.SubportSegmentationIDError, match="used as both"):
            understack_driver.bind_port(port_context)

        port_context.continue_binding.assert_not_called()
        release.assert_called_once()


class TestCreateNetworkPostCommit:
    @pytest.mark.usefixtures("_ml2_understack_conf")
    def test_vxlan_network(
        self,
        mocker,
        understack_driver,
        network_context,
        network_id,
        ucvni_group_id,
        project_id,
    ):
        @dataclass
        class FakeContext:
            current = {
                "id": "3b5f0bb1-cd53-4c71-b129-1fe7550dfdf4",
                "name": "humpback",
                "tenant_id": "f9b40d4a39c4403ab5567da17e71906a",
                "admin_state_up": True,
                "mtu": 9000,
                "status": "ACTIVE",
                "subnets": [],
                "standard_attr_id": 3926,
                "shared": False,
                "project_id": "f9b40d4a39c4403ab5567da17e71906a",
                "router:external": False,
                "provider:network_type": "vxlan",
                "provider:physical_network": None,
                "provider:segmentation_id": 200025,
                "is_default": False,
                "availability_zone_hints": [],
                "availability_zones": [],
                "ipv4_address_scope": None,
                "ipv6_address_scope": None,
                "vlan_transparent": None,
                "description": "",
                "l2_adjacency": True,
                "tags": [],
                "created_at": "2025-03-14T07:06:52Z",
                "updated_at": "2025-03-14T07:06:52Z",
                "revision_number": 1,
            }
            network_segments = [
                {
                    "id": "9e56eb8d-f9ec-47d2-ac80-3fde76087c38",
                    "network_type": "vxlan",
                    "physical_network": None,
                    "segmentation_id": 200025,
                    "network_id": "3b5f0bb1-cd53-4c71-b129-1fe7550dfdf4",
                }
            ]

        understack_driver.create_network_postcommit(FakeContext())


class TestNoUndersyncCoupling:
    """The understack driver must not be able to reach Undersync at all."""

    def test_driver_has_no_undersync_attribute(self, understack_driver):
        assert not hasattr(understack_driver, "undersync")

    def test_trunk_driver_has_no_undersync_attribute(self, understack_trunk_driver):
        assert not hasattr(understack_trunk_driver, "undersync")

    @pytest.mark.parametrize(
        "module_name",
        ["neutron_understack.understack_mech", "neutron_understack.trunk"],
    )
    def test_module_does_not_import_the_undersync_client(self, module_name):
        """Fails the moment the import creeps back into either module."""
        module = importlib.import_module(module_name)

        assert not hasattr(module, "Undersync")

    def test_trunk_module_never_mentions_undersync(self):
        """It still reads physical_network, but only to allocate segments."""
        source = pathlib.Path(trunk.__file__).read_text().lower()

        assert "undersync" not in source
