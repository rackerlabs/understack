"""Tests for nautobot_device_sync module."""

import logging
import uuid
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import requests

from understack_workflows.oslo_event.nautobot_device_sync import EXIT_STATUS_FAILURE
from understack_workflows.oslo_event.nautobot_device_sync import EXIT_STATUS_SUCCESS
from understack_workflows.oslo_event.nautobot_device_sync import DeviceInfo
from understack_workflows.oslo_event.nautobot_device_sync import (
    InvalidRackPositionError,
)
from understack_workflows.oslo_event.nautobot_device_sync import _create_nautobot_device
from understack_workflows.oslo_event.nautobot_device_sync import (
    _extract_node_uuid_from_event,
)
from understack_workflows.oslo_event.nautobot_device_sync import _generate_device_name
from understack_workflows.oslo_event.nautobot_device_sync import _get_record_value
from understack_workflows.oslo_event.nautobot_device_sync import _is_retryable_error
from understack_workflows.oslo_event.nautobot_device_sync import _normalise_manufacturer
from understack_workflows.oslo_event.nautobot_device_sync import (
    _populate_from_inventory,
)
from understack_workflows.oslo_event.nautobot_device_sync import _populate_from_node
from understack_workflows.oslo_event.nautobot_device_sync import (
    _preserve_location_from_device,
)
from understack_workflows.oslo_event.nautobot_device_sync import (
    _set_location_from_extra,
)
from understack_workflows.oslo_event.nautobot_device_sync import (
    _set_location_from_switches,
)
from understack_workflows.oslo_event.nautobot_device_sync import _update_nautobot_device
from understack_workflows.oslo_event.nautobot_device_sync import (
    delete_device_from_nautobot,
)
from understack_workflows.oslo_event.nautobot_device_sync import fetch_node_details
from understack_workflows.oslo_event.nautobot_device_sync import (
    handle_node_delete_event,
)
from understack_workflows.oslo_event.nautobot_device_sync import handle_node_event
from understack_workflows.oslo_event.nautobot_device_sync import sync_device_to_nautobot


class TestNormaliseManufacturer:
    """Test cases for _normalise_manufacturer function."""

    def test_normalise_dell_uppercase(self):
        assert _normalise_manufacturer("DELL INC.") == "Dell"

    def test_normalise_dell_lowercase(self):
        assert _normalise_manufacturer("dell") == "Dell"

    def test_normalise_dell_mixed_case(self):
        assert _normalise_manufacturer("Dell Inc.") == "Dell"

    def test_normalise_hp(self):
        assert _normalise_manufacturer("HP") == "HPE"

    def test_unsupported_manufacturer_raises(self):
        with pytest.raises(ValueError, match="not supported"):
            _normalise_manufacturer("Lenovo")


class TestPopulateFromNode:
    """Test cases for _populate_from_node function."""

    @pytest.fixture
    def device_info(self):
        return DeviceInfo(uuid="test-uuid")

    @pytest.fixture
    def mock_node(self):
        node = MagicMock()
        node.properties = {
            "memory_mb": 65536,
            "cpus": 32,
            "cpu_arch": "x86_64",
            "local_gb": 500,
        }
        node.traits = ["CUSTOM_TRAIT1", "CUSTOM_TRAIT2"]
        node.provision_state = "active"
        node.lessee = "12345678-1234-5678-9abc-123456789abc"
        return node

    def test_populate_all_fields(self, device_info, mock_node):
        _populate_from_node(device_info, mock_node)

        assert device_info.memory_mb == 65536
        assert device_info.cpus == 32
        assert device_info.cpu_arch == "x86_64"
        assert device_info.local_gb == 500
        assert device_info.traits == ["CUSTOM_TRAIT1", "CUSTOM_TRAIT2"]
        assert device_info.status == "Active"
        assert device_info.tenant_id == "12345678-1234-5678-9abc-123456789abc"

    def test_populate_with_empty_properties(self, device_info):
        node = MagicMock()
        node.properties = {}
        node.traits = None
        node.provision_state = "enroll"
        node.lessee = None

        _populate_from_node(device_info, node)

        assert device_info.manufacturer is None
        assert device_info.memory_mb is None
        assert device_info.cpus is None
        assert device_info.traits == []
        assert device_info.tenant_id is None

    def test_populate_with_invalid_lessee(self, device_info):
        node = MagicMock()
        node.properties = {}
        node.traits = None
        node.provision_state = "active"
        node.lessee = "invalid-uuid"

        _populate_from_node(device_info, node)

        assert device_info.tenant_id is None


class TestPopulateFromInventory:
    """Test cases for _populate_from_inventory function."""

    @pytest.fixture
    def device_info(self):
        return DeviceInfo(uuid="test-uuid")

    def test_populate_from_inventory_full(self, device_info):
        inventory = {
            "inventory": {
                "system_vendor": {
                    "manufacturer": "Dell Inc.",
                    "product_name": "PowerEdge R7615 (SKU=0AF7)",
                    "sku": "ABC1234",
                    "serial_number": "SN123456",
                }
            }
        }

        _populate_from_inventory(device_info, inventory)

        assert device_info.manufacturer == "Dell"
        assert device_info.model == "PowerEdge R7615"
        assert device_info.serial_number == "SN123456"

    def test_populate_from_inventory_agent_format(self, device_info):
        """Test AGENT inspection format (no sku, serial_number as service tag)."""
        inventory = {
            "inventory": {
                "system_vendor": {
                    "manufacturer": "Dell Inc.",
                    "product_name": "PowerEdge R640",
                    "serial_number": "SERVICETAG123",
                }
            }
        }

        _populate_from_inventory(device_info, inventory)

        assert device_info.serial_number == "SERVICETAG123"

    def test_populate_from_inventory_empty(self, device_info):
        _populate_from_inventory(device_info, None)

        assert device_info.model is None

    def test_populate_from_inventory_system_product_name(self, device_info):
        """Test that 'System' product name is ignored."""
        inventory = {
            "inventory": {
                "system_vendor": {
                    "product_name": "System",
                }
            }
        }

        _populate_from_inventory(device_info, inventory)

        assert device_info.model is None

    def test_manufacturer_fallback(self, device_info):
        """Test manufacturer is set from inventory."""
        device_info.manufacturer = "Dell"  # Already set
        inventory = {
            "inventory": {
                "system_vendor": {
                    "manufacturer": "HP",  # Different - normalised to HPE
                }
            }
        }

        _populate_from_inventory(device_info, inventory)

        # Inventory always sets manufacturer (HP normalised to HPE)
        assert device_info.manufacturer == "HPE"


class TestGenerateDeviceName:
    """Test cases for _generate_device_name function."""

    def test_generate_name_with_both_fields(self):
        device_info = DeviceInfo(
            uuid="test-uuid",
            manufacturer="Dell",
            serial_number="ABC1234",
        )

        _generate_device_name(device_info)

        assert device_info.name == "Dell-ABC1234"

    def test_generate_name_missing_manufacturer(self):
        device_info = DeviceInfo(
            uuid="test-uuid",
            serial_number="ABC1234",
        )

        _generate_device_name(device_info)

        assert device_info.name is None

    def test_generate_name_missing_serial_number(self):
        device_info = DeviceInfo(
            uuid="test-uuid",
            manufacturer="Dell",
        )

        _generate_device_name(device_info)

        assert device_info.name is None


class TestSetLocationFromSwitches:
    """Test cases for _set_location_from_switches function."""

    @pytest.fixture
    def device_info(self):
        return DeviceInfo(uuid="test-uuid")

    @pytest.fixture
    def mock_nautobot(self):
        return MagicMock()

    def test_set_location_from_switch_info(self, device_info, mock_nautobot):
        ports = [
            MagicMock(
                local_link_connection={
                    "switch_info": "switch1.example.com",
                    "switch_id": "aa:bb:cc:dd:ee:ff",
                }
            )
        ]

        mock_device = MagicMock()
        mock_device.location.id = "location-uuid"
        mock_device.rack.id = "rack-uuid"
        mock_nautobot.dcim.devices.get.return_value = mock_device

        _set_location_from_switches(device_info, ports, mock_nautobot)

        assert device_info.location_id == "location-uuid"
        assert device_info.rack_id == "rack-uuid"

    def test_set_location_no_switch_info(self, device_info, mock_nautobot):
        ports = [MagicMock(local_link_connection={})]

        _set_location_from_switches(device_info, ports, mock_nautobot)

        assert device_info.location_id is None
        assert device_info.rack_id is None

    def test_set_location_switch_info_is_string_none(self, device_info, mock_nautobot):
        """Test that literal string 'None' in switch_info is skipped."""
        ports = [
            MagicMock(
                local_link_connection={
                    "switch_info": "None",
                    "switch_id": "00:00:00:00:00:00",
                    "port_id": "None",
                }
            )
        ]

        _set_location_from_switches(device_info, ports, mock_nautobot)

        # Should not make any API calls
        mock_nautobot.dcim.devices.get.assert_not_called()
        assert device_info.location_id is None
        assert device_info.rack_id is None

    def test_set_location_switch_not_found(self, device_info, mock_nautobot):
        ports = [
            MagicMock(
                local_link_connection={
                    "switch_info": "unknown-switch",
                }
            )
        ]
        mock_nautobot.dcim.devices.get.return_value = None
        mock_nautobot.dcim.interfaces.filter.return_value = []

        _set_location_from_switches(device_info, ports, mock_nautobot)

        assert device_info.location_id is None


class TestSetLocationFromExtra:
    """Test cases for _set_location_from_extra function."""

    @pytest.fixture
    def device_info(self):
        return DeviceInfo(uuid="test-uuid")

    @pytest.fixture
    def mock_nautobot(self):
        return MagicMock()

    @pytest.fixture
    def mock_rack(self):
        rack = MagicMock()
        rack.id = "rack-uuid"
        rack.location.id = "location-uuid"
        rack.u_height = 42
        return rack

    @pytest.fixture
    def location(self):
        loc = MagicMock()
        loc.id = "region-loc-uuid"
        loc.name = "iad3"
        return loc

    def test_sets_rack_location_and_position(
        self, device_info, mock_nautobot, mock_rack, location
    ):
        node = MagicMock()
        node.extra = {"rack": "R1", "position": 12}
        mock_nautobot.dcim.racks.get.return_value = mock_rack

        assert (
            _set_location_from_extra(device_info, node, mock_nautobot, location) is True
        )

        # Lookup is scoped to the region's location.
        mock_nautobot.dcim.racks.get.assert_called_once_with(
            name="R1", location="region-loc-uuid"
        )
        assert device_info.rack_id == "rack-uuid"
        assert device_info.location_id == "location-uuid"
        assert device_info.position == 12

    def test_position_string_is_coerced_to_int(
        self, device_info, mock_nautobot, mock_rack, location
    ):
        node = MagicMock()
        node.extra = {"rack": "R1", "position": "12"}
        mock_nautobot.dcim.racks.get.return_value = mock_rack

        assert (
            _set_location_from_extra(device_info, node, mock_nautobot, location) is True
        )
        assert device_info.position == 12

    def test_invalid_position_fails_before_lookup(
        self, device_info, mock_nautobot, location
    ):
        """A non-integer position fails without touching device_info."""
        node = MagicMock()
        node.extra = {"rack": "R1", "position": "not-a-number"}

        with pytest.raises(InvalidRackPositionError, match="must be an integer"):
            _set_location_from_extra(device_info, node, mock_nautobot, location)

        # Position is validated before the rack lookup, so no API call or
        # partial mutation happens.
        mock_nautobot.dcim.racks.get.assert_not_called()
        assert device_info.rack_id is None
        assert device_info.location_id is None
        assert device_info.position is None

    @pytest.mark.parametrize("position", [0, -1])
    def test_position_must_be_positive(
        self, device_info, mock_nautobot, mock_rack, location, position
    ):
        node = MagicMock()
        node.extra = {"rack": "R1", "position": position}
        mock_nautobot.dcim.racks.get.return_value = mock_rack

        with pytest.raises(InvalidRackPositionError, match=r"outside.*1\.\.42"):
            _set_location_from_extra(device_info, node, mock_nautobot, location)

        assert device_info.rack_id is None
        assert device_info.location_id is None
        assert device_info.position is None

    def test_position_must_not_exceed_rack_height(
        self, device_info, mock_nautobot, mock_rack, location
    ):
        node = MagicMock()
        node.extra = {"rack": "R1", "position": 43}
        mock_nautobot.dcim.racks.get.return_value = mock_rack

        with pytest.raises(InvalidRackPositionError, match=r"outside.*1\.\.42"):
            _set_location_from_extra(device_info, node, mock_nautobot, location)

        assert device_info.rack_id is None
        assert device_info.location_id is None
        assert device_info.position is None

    def test_missing_position_falls_back(self, device_info, mock_nautobot, location):
        node = MagicMock()
        node.extra = {"rack": "R1"}

        assert (
            _set_location_from_extra(device_info, node, mock_nautobot, location)
            is False
        )
        mock_nautobot.dcim.racks.get.assert_not_called()
        assert device_info.rack_id is None
        assert device_info.location_id is None
        assert device_info.position is None

    def test_missing_rack_falls_back(self, device_info, mock_nautobot, location):
        node = MagicMock()
        node.extra = {"position": 12}

        assert (
            _set_location_from_extra(device_info, node, mock_nautobot, location)
            is False
        )
        mock_nautobot.dcim.racks.get.assert_not_called()
        assert device_info.rack_id is None

    def test_empty_extra_falls_back(self, device_info, mock_nautobot, location):
        node = MagicMock()
        node.extra = None

        assert (
            _set_location_from_extra(device_info, node, mock_nautobot, location)
            is False
        )
        mock_nautobot.dcim.racks.get.assert_not_called()

    def test_rack_not_found_falls_back(self, device_info, mock_nautobot, location):
        node = MagicMock()
        node.extra = {"rack": "unknown", "position": 12}
        mock_nautobot.dcim.racks.get.return_value = None

        assert (
            _set_location_from_extra(device_info, node, mock_nautobot, location)
            is False
        )
        assert device_info.rack_id is None
        assert device_info.location_id is None
        assert device_info.position is None

    def test_ambiguous_rack_falls_back(self, device_info, mock_nautobot, location):
        """Pynautobot .get() raises ValueError when >1 rack matches."""
        node = MagicMock()
        node.extra = {"rack": "R1", "position": 12}
        mock_nautobot.dcim.racks.get.side_effect = ValueError(
            "get() returned more than one result"
        )

        assert (
            _set_location_from_extra(device_info, node, mock_nautobot, location)
            is False
        )
        assert device_info.rack_id is None
        assert device_info.location_id is None
        assert device_info.position is None

    def test_rack_list_result_falls_back(self, device_info, mock_nautobot, location):
        """Pynautobot's typing allows .get() to return a list; treat as ambiguous."""
        node = MagicMock()
        node.extra = {"rack": "R1", "position": 12}
        mock_nautobot.dcim.racks.get.return_value = [MagicMock(), MagicMock()]

        assert (
            _set_location_from_extra(device_info, node, mock_nautobot, location)
            is False
        )
        assert device_info.rack_id is None
        assert device_info.location_id is None
        assert device_info.position is None

    def test_extra_overrides_switch_lookup(self, mock_nautobot, mock_rack, location):
        """When extra provides rack+position, switches are not consulted."""
        node = MagicMock()
        node.properties = {}
        node.traits = None
        node.provision_state = "active"
        node.lessee = None
        node.extra = {"rack": "R1", "position": 12}
        mock_nautobot.dcim.racks.get.return_value = mock_rack

        ironic_client = MagicMock()
        ironic_client.get_node.return_value = node
        ironic_client.get_node_inventory.return_value = {}
        # A cabled port that would otherwise drive switch-based location.
        ironic_client.list_ports.return_value = [
            MagicMock(local_link_connection={"switch_info": "switch1.example.com"})
        ]

        device_info, _, _, _ = fetch_node_details(
            "test-uuid", ironic_client, mock_nautobot, location
        )

        assert device_info.rack_id == "rack-uuid"
        assert device_info.location_id == "location-uuid"
        assert device_info.position == 12
        mock_nautobot.dcim.racks.get.assert_called_once_with(
            name="R1", location="region-loc-uuid"
        )
        # Switch lookup (dcim.devices.get) must not be used.
        mock_nautobot.dcim.devices.get.assert_not_called()


class TestPreserveLocationFromDevice:
    """Test cases for _preserve_location_from_device function."""

    @pytest.fixture
    def old_device(self):
        """An old device (matched by name, different UUID) with a stale face."""
        old = MagicMock()
        old.location = None
        old.rack = None
        old.position = None
        old.face = MagicMock(value="rear")
        return old

    def test_preserves_face_when_unset(self, old_device):
        device_info = DeviceInfo(uuid="test-uuid")

        _preserve_location_from_device(device_info, old_device)

        assert device_info.face == "rear"

    def test_does_not_clobber_face_set_from_extra(self, old_device):
        """A face already set for the new node must not be clobbered.

        When a face is resolved for the new node (e.g. defaulted alongside an
        extra-derived rack/position), the old, unrelated device's stale face
        must not overwrite it.
        """
        device_info = DeviceInfo(uuid="test-uuid", position=12, face="front")

        _preserve_location_from_device(device_info, old_device)

        assert device_info.face == "front"
        assert device_info.position == 12


class TestGetRecordValue:
    """Test cases for _get_record_value function."""

    def test_get_value_from_record(self):
        record = MagicMock()
        record.value = "test-value"

        assert _get_record_value(record) == "test-value"

    def test_get_id_from_record(self):
        record = MagicMock()
        record.id = "test-id"

        assert _get_record_value(record, "id") == "test-id"

    def test_get_value_from_none(self):
        assert _get_record_value(None) is None

    def test_get_value_from_primitive(self):
        assert _get_record_value("simple-string") == "simple-string"


class TestCreateNautobotDevice:
    """Test cases for _create_nautobot_device function."""

    @pytest.fixture
    def mock_nautobot(self):
        return MagicMock()

    def test_create_device_success(self, mock_nautobot):
        device_info = DeviceInfo(
            uuid="test-uuid",
            name="Dell-ABC123",
            manufacturer="Dell",
            model="PowerEdge R640",
            location_id="location-uuid",
            role="server",
        )

        mock_nautobot.dcim.devices.create.return_value = MagicMock(id="test-uuid")

        _create_nautobot_device(device_info, mock_nautobot)

        mock_nautobot.dcim.devices.create.assert_called_once()
        call_kwargs = mock_nautobot.dcim.devices.create.call_args.kwargs
        assert call_kwargs["id"] == "test-uuid"
        assert call_kwargs["name"] == "Dell-ABC123"
        assert call_kwargs["location"] == "location-uuid"

    def test_create_device_without_location_raises(self, mock_nautobot):
        device_info = DeviceInfo(
            uuid="test-uuid",
            name="Dell-ABC123",
        )

        with pytest.raises(ValueError, match="without location"):
            _create_nautobot_device(device_info, mock_nautobot)

    def test_create_device_fallback_name_to_uuid(self, mock_nautobot):
        device_info = DeviceInfo(
            uuid="test-uuid",
            manufacturer="Dell",
            model="PowerEdge R640",
            location_id="location-uuid",
        )

        _create_nautobot_device(device_info, mock_nautobot)

        call_kwargs = mock_nautobot.dcim.devices.create.call_args.kwargs
        assert call_kwargs["name"] == "test-uuid"


class TestUpdateNautobotDevice:
    """Test cases for _update_nautobot_device function."""

    @pytest.fixture
    def mock_nautobot_device(self):
        device = MagicMock()
        device.status = MagicMock(name="Planned")
        device.name = "Old-Name"
        device.serial = None
        device.location = MagicMock(id="old-location")
        device.rack = MagicMock(id="old-rack")
        device.tenant = None
        device.custom_fields = {}
        return device

    def test_update_status(self, mock_nautobot_device):
        device_info = DeviceInfo(uuid="test-uuid", status="Active")

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is True
        mock_nautobot_device.save.assert_called_once()

    def test_update_name(self, mock_nautobot_device):
        device_info = DeviceInfo(uuid="test-uuid", name="New-Name")

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is True
        assert mock_nautobot_device.name == "New-Name"

    def test_update_tenant(self, mock_nautobot_device):
        device_info = DeviceInfo(
            uuid="test-uuid",
            tenant_id="12345678-1234-5678-9abc-123456789abc",
        )

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is True
        assert mock_nautobot_device.tenant == "12345678-1234-5678-9abc-123456789abc"

    def test_no_changes(self, mock_nautobot_device):
        device_info = DeviceInfo(uuid="test-uuid")

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is False
        mock_nautobot_device.save.assert_not_called()

    def test_update_position_and_face(self, mock_nautobot_device):
        """Test that position and face are updated when preserved from old device."""
        mock_nautobot_device.position = None
        mock_nautobot_device.face = None
        device_info = DeviceInfo(
            uuid="test-uuid",
            position=42,
            face="front",
        )

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is True
        assert mock_nautobot_device.position == 42
        assert mock_nautobot_device.face == "front"
        mock_nautobot_device.save.assert_called_once()

    def test_update_position_defaults_face_to_front(self, mock_nautobot_device):
        """Test that face defaults to 'front' when position is set but face is not."""
        mock_nautobot_device.position = None
        mock_nautobot_device.face = None
        device_info = DeviceInfo(
            uuid="test-uuid",
            position=10,
            # face is None
        )

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is True
        assert mock_nautobot_device.position == 10
        assert mock_nautobot_device.face == "front"

    def test_update_position_preserves_existing_rear_face(self, mock_nautobot_device):
        """A rear-mounted device isn't flipped to 'front' when face is unset."""
        mock_nautobot_device.position = None
        mock_nautobot_device.face = MagicMock(value="rear")
        device_info = DeviceInfo(
            uuid="test-uuid",
            position=10,
            # face is None (extra-based flow never sets it)
        )

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is True
        assert mock_nautobot_device.position == 10
        # Face already "rear" and matches target, so it is left untouched
        # rather than being reassigned to "front".
        assert _get_record_value(mock_nautobot_device.face, "value") == "rear"

    def test_update_position_no_change_when_same(self, mock_nautobot_device):
        """Test that no update occurs when position/face are already set correctly."""
        mock_nautobot_device.position = 42
        mock_nautobot_device.face = MagicMock(value="front")
        device_info = DeviceInfo(
            uuid="test-uuid",
            position=42,
            face="front",
        )

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is False
        mock_nautobot_device.save.assert_not_called()

    def test_rack_change_without_position_clears_old_position(
        self, mock_nautobot_device
    ):
        mock_nautobot_device.position = 12
        mock_nautobot_device.face = MagicMock(value="rear")
        device_info = DeviceInfo(uuid="test-uuid", rack_id="new-rack")

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is True
        assert mock_nautobot_device.rack == "new-rack"
        assert mock_nautobot_device.position is None
        # Only position is cleared; the existing face is preserved.
        assert _get_record_value(mock_nautobot_device.face, "value") == "rear"
        mock_nautobot_device.save.assert_called_once()

    def test_same_rack_without_position_preserves_old_position(
        self, mock_nautobot_device
    ):
        mock_nautobot_device.rack = MagicMock(id="same-rack")
        mock_nautobot_device.position = 12
        device_info = DeviceInfo(uuid="test-uuid", rack_id="same-rack")

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is False
        assert mock_nautobot_device.position == 12
        mock_nautobot_device.save.assert_not_called()


class TestExtractNodeUuidFromEvent:
    """Test cases for _extract_node_uuid_from_event function."""

    def test_extract_from_payload(self):
        event_data = {
            "payload": {
                "ironic_object.data": {"uuid": "12345678-1234-5678-9abc-123456789abc"}
            }
        }

        result = _extract_node_uuid_from_event(event_data)

        assert result == "12345678-1234-5678-9abc-123456789abc"

    def test_extract_from_ironic_object(self):
        event_data = {"ironic_object": {"uuid": "12345678-1234-5678-9abc-123456789abc"}}

        result = _extract_node_uuid_from_event(event_data)

        assert result == "12345678-1234-5678-9abc-123456789abc"

    def test_extract_returns_none_for_missing_uuid(self):
        event_data = {"payload": {"ironic_object.data": {}}}

        result = _extract_node_uuid_from_event(event_data)

        assert result is None


class TestSyncDeviceToNautobot:
    """Test cases for sync_device_to_nautobot function."""

    @pytest.fixture
    def mock_nautobot(self):
        return MagicMock()

    @pytest.fixture
    def location(self):
        return MagicMock()

    @patch("understack_workflows.oslo_event.nautobot_device_sync.IronicClient")
    @patch("understack_workflows.oslo_event.nautobot_device_sync.fetch_node_details")
    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.sync_interfaces_from_data"
    )
    def test_sync_creates_new_device(
        self,
        mock_sync_interfaces,
        mock_fetch,
        mock_ironic_class,
        mock_nautobot,
        location,
    ):
        node_uuid = str(uuid.uuid4())
        device_info = DeviceInfo(
            uuid=node_uuid,
            name="Dell-ABC123",
            manufacturer="Dell",
            model="PowerEdge R640",
            location_id="location-uuid",
            status="Active",
        )
        mock_fetch.return_value = (device_info, {}, [], MagicMock())
        mock_nautobot.dcim.devices.get.return_value = None
        mock_nautobot.dcim.devices.create.return_value = MagicMock()
        mock_sync_interfaces.return_value = EXIT_STATUS_SUCCESS

        result = sync_device_to_nautobot(node_uuid, mock_nautobot, location)

        assert result == EXIT_STATUS_SUCCESS
        mock_nautobot.dcim.devices.create.assert_called_once()

    @patch("understack_workflows.oslo_event.nautobot_device_sync.IronicClient")
    @patch("understack_workflows.oslo_event.nautobot_device_sync.fetch_node_details")
    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.sync_interfaces_from_data"
    )
    def test_sync_updates_existing_device(
        self,
        mock_sync_interfaces,
        mock_fetch,
        mock_ironic_class,
        mock_nautobot,
        location,
    ):
        node_uuid = str(uuid.uuid4())
        device_info = DeviceInfo(
            uuid=node_uuid,
            name="Dell-ABC123",
            status="Active",
        )
        mock_fetch.return_value = (device_info, {}, [], MagicMock())

        existing_device = MagicMock()
        existing_device.status = MagicMock(name="Planned")
        existing_device.name = "Dell-ABC123"
        existing_device.serial = None
        existing_device.location = None
        existing_device.rack = None
        existing_device.tenant = None
        existing_device.custom_fields = {}
        mock_nautobot.dcim.devices.get.return_value = existing_device
        mock_sync_interfaces.return_value = EXIT_STATUS_SUCCESS

        result = sync_device_to_nautobot(node_uuid, mock_nautobot, location)

        assert result == EXIT_STATUS_SUCCESS
        mock_nautobot.dcim.devices.create.assert_not_called()

    def test_sync_with_empty_uuid_returns_error(self, mock_nautobot, location):
        result = sync_device_to_nautobot("", mock_nautobot, location)

        assert result == EXIT_STATUS_FAILURE

    @patch("understack_workflows.oslo_event.nautobot_device_sync.IronicClient")
    @patch("understack_workflows.oslo_event.nautobot_device_sync.fetch_node_details")
    def test_sync_without_location_skips_for_uninspected_node(
        self, mock_fetch, mock_ironic_class, mock_nautobot, location
    ):
        """Test that sync skips gracefully for uninspected nodes without location."""
        node_uuid = str(uuid.uuid4())
        device_info = DeviceInfo(uuid=node_uuid)  # No location
        mock_fetch.return_value = (device_info, {}, [], MagicMock())
        mock_nautobot.dcim.devices.get.return_value = None

        result = sync_device_to_nautobot(node_uuid, mock_nautobot, location)

        # Should fail since no location available
        assert result == EXIT_STATUS_FAILURE
        # Should not attempt to create device
        mock_nautobot.dcim.devices.create.assert_not_called()

    @patch("understack_workflows.oslo_event.nautobot_device_sync.IronicClient")
    @patch("understack_workflows.oslo_event.nautobot_device_sync.fetch_node_details")
    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.sync_interfaces_from_data"
    )
    def test_sync_recreates_device_with_mismatched_uuid(
        self,
        mock_sync_interfaces,
        mock_fetch,
        mock_ironic_class,
        mock_nautobot,
        location,
    ):
        """Test device with mismatched UUID is deleted and recreated."""
        node_uuid = str(uuid.uuid4())
        old_uuid = str(uuid.uuid4())  # Different UUID
        device_info = DeviceInfo(
            uuid=node_uuid,
            name="Dell-ABC123",
            manufacturer="Dell",
            model="PowerEdge R640",
            location_id="location-uuid",
            status="Active",
        )
        mock_fetch.return_value = (device_info, {}, [], MagicMock())

        # First get by ID returns None
        # Second get by name returns device with different UUID
        existing_device = MagicMock()
        existing_device.id = old_uuid  # Different UUID
        existing_device.status = MagicMock(name="Planned")
        existing_device.name = "Dell-ABC123"

        mock_nautobot.dcim.devices.get.side_effect = [None, existing_device]
        mock_nautobot.dcim.devices.create.return_value = MagicMock()
        mock_sync_interfaces.return_value = EXIT_STATUS_SUCCESS

        result = sync_device_to_nautobot(node_uuid, mock_nautobot, location)

        assert result == EXIT_STATUS_SUCCESS
        # Should delete old device
        existing_device.delete.assert_called_once()
        # Should create new device with correct UUID
        mock_nautobot.dcim.devices.create.assert_called_once()

    @patch("understack_workflows.oslo_event.nautobot_device_sync.IronicClient")
    @patch("understack_workflows.oslo_event.nautobot_device_sync.fetch_node_details")
    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.sync_interfaces_from_data"
    )
    def test_sync_device_not_found_by_name_creates_new(
        self,
        mock_sync_interfaces,
        mock_fetch,
        mock_ironic_class,
        mock_nautobot,
        location,
    ):
        """Test that device not found by UUID or name is created."""
        node_uuid = str(uuid.uuid4())
        device_info = DeviceInfo(
            uuid=node_uuid,
            name="Dell-ABC123",
            manufacturer="Dell",
            model="PowerEdge R640",
            location_id="location-uuid",
            status="Active",
        )
        mock_fetch.return_value = (device_info, {}, [], MagicMock())

        # Both lookups return None
        mock_nautobot.dcim.devices.get.side_effect = [None, None]
        mock_nautobot.dcim.devices.create.return_value = MagicMock()
        mock_sync_interfaces.return_value = EXIT_STATUS_SUCCESS

        result = sync_device_to_nautobot(node_uuid, mock_nautobot, location)

        assert result == EXIT_STATUS_SUCCESS
        mock_nautobot.dcim.devices.create.assert_called_once()

    @patch("understack_workflows.oslo_event.nautobot_device_sync.IronicClient")
    @patch("understack_workflows.oslo_event.nautobot_device_sync.fetch_node_details")
    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.sync_interfaces_from_data"
    )
    def test_sync_uuid_mismatch_uses_old_device_location(
        self,
        mock_sync_interfaces,
        mock_fetch,
        mock_ironic_class,
        mock_nautobot,
        location,
    ):
        """Test that location is preserved from old device when new node has none.

        When re-enrolling a node that hasn't been inspected yet, we should use
        the location from the old Nautobot device to create the new one.
        """
        node_uuid = str(uuid.uuid4())
        old_uuid = str(uuid.uuid4())
        device_info = DeviceInfo(
            uuid=node_uuid,
            name="Dell-ABC123",
            manufacturer="Dell",
            model="PowerEdge R640",
            # No location_id from switch lookup
            status="Active",
        )
        mock_fetch.return_value = (device_info, {}, [], MagicMock())

        # Old device has location
        existing_device = MagicMock()
        existing_device.id = old_uuid
        existing_device.name = "Dell-ABC123"
        existing_device.location = MagicMock(id="old-location-uuid")
        existing_device.rack = MagicMock(id="old-rack-uuid")
        existing_device.position = 42
        existing_device.face = MagicMock(value="front")

        mock_nautobot.dcim.devices.get.side_effect = [None, existing_device]
        mock_nautobot.dcim.devices.create.return_value = MagicMock()
        mock_sync_interfaces.return_value = EXIT_STATUS_SUCCESS

        result = sync_device_to_nautobot(node_uuid, mock_nautobot, location)

        assert result == EXIT_STATUS_SUCCESS
        # Should delete old device after preserving location
        existing_device.delete.assert_called_once()
        # Should create new device
        mock_nautobot.dcim.devices.create.assert_called_once()


class TestDeleteDeviceFromNautobot:
    """Test cases for delete_device_from_nautobot function."""

    @pytest.fixture
    def mock_nautobot(self):
        return MagicMock()

    def test_delete_existing_device(self, mock_nautobot):
        node_uuid = str(uuid.uuid4())
        mock_device = MagicMock()
        mock_nautobot.dcim.devices.get.return_value = mock_device

        result = delete_device_from_nautobot(node_uuid, mock_nautobot)

        assert result == EXIT_STATUS_SUCCESS
        mock_device.delete.assert_called_once()

    def test_delete_nonexistent_device(self, mock_nautobot):
        node_uuid = str(uuid.uuid4())
        mock_nautobot.dcim.devices.get.return_value = None

        result = delete_device_from_nautobot(node_uuid, mock_nautobot)

        assert result == EXIT_STATUS_SUCCESS

    def test_delete_with_empty_uuid(self, mock_nautobot):
        result = delete_device_from_nautobot("", mock_nautobot)

        assert result == EXIT_STATUS_FAILURE


class TestHandleNodeEvent:
    """Test cases for handle_node_event function."""

    @pytest.fixture
    def mock_conn(self):
        return MagicMock()

    @pytest.fixture
    def mock_nautobot(self):
        return MagicMock()

    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.sync_device_to_nautobot"
    )
    def test_handle_node_event_success(self, mock_sync, mock_conn, mock_nautobot):
        node_uuid = str(uuid.uuid4())
        event_data = {
            "event_type": "baremetal.node.provision_set.end",
            "payload": {
                "ironic_object.data": {
                    "uuid": node_uuid,
                }
            },
        }
        mock_conn.config.region_name = "iad3"
        mock_sync.return_value = EXIT_STATUS_SUCCESS

        result = handle_node_event(mock_conn, mock_nautobot, event_data)

        assert result == EXIT_STATUS_SUCCESS
        # The connection's region resolves a Nautobot Location that is threaded
        # through to the sync.
        mock_nautobot.dcim.locations.get.assert_called_once_with(name="iad3")
        location = mock_nautobot.dcim.locations.get.return_value
        mock_sync.assert_called_once_with(node_uuid, mock_nautobot, location)

    def test_handle_node_event_no_uuid(self, mock_conn, mock_nautobot):
        event_data = {"payload": {"ironic_object.data": {}}}

        result = handle_node_event(mock_conn, mock_nautobot, event_data)

        assert result == EXIT_STATUS_FAILURE


class TestHandleNodeDeleteEvent:
    """Test cases for handle_node_delete_event function."""

    @pytest.fixture
    def mock_conn(self):
        return MagicMock()

    @pytest.fixture
    def mock_nautobot(self):
        return MagicMock()

    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.delete_device_from_nautobot"
    )
    def test_handle_delete_event_success(self, mock_delete, mock_conn, mock_nautobot):
        node_uuid = str(uuid.uuid4())
        event_data = {
            "payload": {
                "ironic_object.data": {
                    "uuid": node_uuid,
                }
            },
        }
        mock_delete.return_value = EXIT_STATUS_SUCCESS

        result = handle_node_delete_event(mock_conn, mock_nautobot, event_data)

        assert result == EXIT_STATUS_SUCCESS
        mock_delete.assert_called_once_with(node_uuid, mock_nautobot)


class TestIsRetryableError:
    """Test cases for _is_retryable_error function."""

    def test_connection_error_is_retryable(self):
        exc = requests.exceptions.ConnectionError("Connection refused")
        assert _is_retryable_error(exc) is True

    def test_503_service_unavailable_is_retryable(self):
        from pynautobot import RequestError

        mock_response = MagicMock()
        mock_response.status_code = 503
        mock_response.reason = "Service Unavailable"
        mock_response.json.return_value = {"detail": "Service temporarily unavailable"}
        mock_response.request.body = None
        mock_response.url = "http://nautobot/api/dcim/devices/"
        mock_response.text = "Service Unavailable"

        exc = RequestError(mock_response)
        assert _is_retryable_error(exc) is True

    def test_502_bad_gateway_is_retryable(self):
        from pynautobot import RequestError

        mock_response = MagicMock()
        mock_response.status_code = 502
        mock_response.reason = "Bad Gateway"
        mock_response.json.return_value = {}
        mock_response.request.body = None
        mock_response.url = "http://nautobot/api/dcim/devices/"
        mock_response.text = "Bad Gateway"

        exc = RequestError(mock_response)
        assert _is_retryable_error(exc) is True

    def test_504_gateway_timeout_is_retryable(self):
        from pynautobot import RequestError

        mock_response = MagicMock()
        mock_response.status_code = 504
        mock_response.reason = "Gateway Timeout"
        mock_response.json.return_value = {}
        mock_response.request.body = None
        mock_response.url = "http://nautobot/api/dcim/devices/"
        mock_response.text = "Gateway Timeout"

        exc = RequestError(mock_response)
        assert _is_retryable_error(exc) is True

    def test_400_bad_request_is_not_retryable(self):
        from pynautobot import RequestError

        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.reason = "Bad Request"
        mock_response.json.return_value = {"device_type": ["Not found"]}
        mock_response.request.body = None
        mock_response.url = "http://nautobot/api/dcim/devices/"
        mock_response.text = "Bad Request"

        exc = RequestError(mock_response)
        assert _is_retryable_error(exc) is False

    def test_404_not_found_is_not_retryable(self):
        from pynautobot import RequestError

        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_response.reason = "Not Found"
        mock_response.json.return_value = {}
        mock_response.request.body = None
        mock_response.url = "http://nautobot/api/dcim/devices/123/"
        mock_response.text = "Not Found"

        exc = RequestError(mock_response)
        assert _is_retryable_error(exc) is False

    def test_value_error_is_not_retryable(self):
        exc = ValueError("Invalid value")
        assert _is_retryable_error(exc) is False


class TestExternalCmdbIdPopulateFromNode:
    """Test cases for external_cmdb_id handling in _populate_from_node."""

    @pytest.fixture
    def device_info(self):
        return DeviceInfo(uuid="test-uuid")

    @pytest.fixture
    def mock_node_with_external_cmdb_id(self):
        """Node with external_cmdb_id in extra field."""
        node = MagicMock()
        node.properties = {}
        node.traits = None
        node.provision_state = "active"
        node.lessee = None
        node.extra = {"external_cmdb_id": "CORE-12345"}
        return node

    @pytest.fixture
    def mock_node_without_external_cmdb_id(self):
        """Node without external_cmdb_id in extra field."""
        node = MagicMock()
        node.properties = {}
        node.traits = None
        node.provision_state = "active"
        node.lessee = None
        node.extra = {}
        return node

    @pytest.fixture
    def mock_node_with_empty_external_cmdb_id(self):
        """Node with empty external_cmdb_id (cleared) in extra field."""
        node = MagicMock()
        node.properties = {}
        node.traits = None
        node.provision_state = "active"
        node.lessee = None
        node.extra = {"external_cmdb_id": ""}
        return node

    @pytest.fixture
    def mock_node_with_null_external_cmdb_id(self):
        """Node with null external_cmdb_id in extra field."""
        node = MagicMock()
        node.properties = {}
        node.traits = None
        node.provision_state = "active"
        node.lessee = None
        node.extra = {"external_cmdb_id": None}
        return node

    def test_populate_with_external_cmdb_id(
        self, device_info, mock_node_with_external_cmdb_id
    ):
        """Test that external_cmdb_id is populated from node extra field.

        WHEN a Nautobot_Device is synced from
        an Ironic_Node containing external_cmdb_id in extra, THE Nautobot_Device
        SHALL have the value set in a custom field named "external_cmdb_id"
        """
        _populate_from_node(device_info, mock_node_with_external_cmdb_id)

        assert device_info.external_cmdb_id == "CORE-12345"

    def test_populate_without_external_cmdb_id(
        self, device_info, mock_node_without_external_cmdb_id
    ):
        """Test that external_cmdb_id is None when not in node extra field.

        WHEN a Nautobot_Device is synced from
        an Ironic_Node without external_cmdb_id in extra, THE Nautobot_Device
        SHALL NOT have the "external_cmdb_id" custom field modified
        """
        _populate_from_node(device_info, mock_node_without_external_cmdb_id)

        # None means "don't modify" the custom field
        assert device_info.external_cmdb_id is None

    def test_populate_with_empty_external_cmdb_id(
        self, device_info, mock_node_with_empty_external_cmdb_id
    ):
        """Test that empty external_cmdb_id is normalized to None.

        WHEN the external_cmdb_id is empty in Ironic_Node extra,
        THE device_info.external_cmdb_id SHALL be None (no value)
        """
        _populate_from_node(device_info, mock_node_with_empty_external_cmdb_id)

        # Empty string is normalized to None
        assert device_info.external_cmdb_id is None

    def test_populate_with_null_external_cmdb_id(
        self, device_info, mock_node_with_null_external_cmdb_id
    ):
        """Test that null external_cmdb_id stays None.

        WHEN the external_cmdb_id is null in Ironic_Node extra,
        THE device_info.external_cmdb_id SHALL be None
        """
        _populate_from_node(device_info, mock_node_with_null_external_cmdb_id)

        # Null value stays None
        assert device_info.external_cmdb_id is None


class TestExternalCmdbIdUpdateNautobotDevice:
    """Test cases for external_cmdb_id handling in _update_nautobot_device."""

    @pytest.fixture
    def mock_nautobot_device(self):
        device = MagicMock()
        device.status = MagicMock(name="Active")
        device.name = "Dell-ABC123"
        device.serial = None
        device.location = None
        device.rack = None
        device.tenant = None
        device.custom_fields = {}
        return device

    @pytest.fixture
    def mock_nautobot_device_with_existing_cmdb_id(self):
        device = MagicMock()
        device.status = MagicMock(name="Active")
        device.name = "Dell-ABC123"
        device.serial = None
        device.location = None
        device.rack = None
        device.tenant = None
        device.custom_fields = {"external_cmdb_id": "OLD-CORE-ID"}
        return device

    def test_update_with_external_cmdb_id_populates_custom_field(
        self, mock_nautobot_device
    ):
        """Test sync with external_cmdb_id populates custom field.

        WHEN a Nautobot_Device is synced from
        an Ironic_Node containing external_cmdb_id in extra, THE Nautobot_Device
        SHALL have the value set in a custom field named "external_cmdb_id"
        """
        device_info = DeviceInfo(uuid="test-uuid", external_cmdb_id="CORE-12345")

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        assert result is True
        assert mock_nautobot_device.custom_fields["external_cmdb_id"] == "CORE-12345"
        mock_nautobot_device.save.assert_called_once()

    def test_update_clears_custom_field_when_device_info_has_none(
        self, mock_nautobot_device_with_existing_cmdb_id
    ):
        """Test sync clears custom field when device_info has None.

        WHEN device_info.external_cmdb_id is None (Ironic has no value) and
        Nautobot device has an existing value, THE field SHALL be cleared.
        Note: In practice, if Ironic has a value, _populate_from_node will
        set device_info.external_cmdb_id before _update_nautobot_device is called.
        """
        device_info = DeviceInfo(uuid="test-uuid", external_cmdb_id=None)

        result = _update_nautobot_device(
            device_info, mock_nautobot_device_with_existing_cmdb_id
        )

        # Change should be made: None != "OLD-CORE-ID"
        assert result is True
        assert (
            mock_nautobot_device_with_existing_cmdb_id.custom_fields["external_cmdb_id"]
            is None
        )
        mock_nautobot_device_with_existing_cmdb_id.save.assert_called_once()

    def test_update_with_removed_external_cmdb_id_clears_custom_field(
        self, mock_nautobot_device_with_existing_cmdb_id
    ):
        """Test sync with removed external_cmdb_id clears custom field.

        WHEN the external_cmdb_id is removed
        from Ironic_Node extra, THE Nautobot_Device custom field SHALL be cleared
        """
        # Empty string means "clear the field"
        device_info = DeviceInfo(uuid="test-uuid", external_cmdb_id="")

        result = _update_nautobot_device(
            device_info, mock_nautobot_device_with_existing_cmdb_id
        )

        assert result is True
        # Field should be cleared (set to None)
        assert (
            mock_nautobot_device_with_existing_cmdb_id.custom_fields["external_cmdb_id"]
            is None
        )
        mock_nautobot_device_with_existing_cmdb_id.save.assert_called_once()

    def test_update_external_cmdb_id_changes_value(
        self, mock_nautobot_device_with_existing_cmdb_id
    ):
        """Test sync with changed external_cmdb_id updates custom field.

        WHEN the external_cmdb_id value in
        Ironic_Node extra is modified, THE Nautobot_Device custom field SHALL
        be updated to reflect the new value
        """
        device_info = DeviceInfo(uuid="test-uuid", external_cmdb_id="NEW-CORE-ID")

        result = _update_nautobot_device(
            device_info, mock_nautobot_device_with_existing_cmdb_id
        )

        assert result is True
        assert (
            mock_nautobot_device_with_existing_cmdb_id.custom_fields["external_cmdb_id"]
            == "NEW-CORE-ID"
        )
        mock_nautobot_device_with_existing_cmdb_id.save.assert_called_once()

    def test_update_external_cmdb_id_no_change_when_same(
        self, mock_nautobot_device_with_existing_cmdb_id
    ):
        """Test no update when external_cmdb_id value is unchanged."""
        # Set the same value as existing
        mock_nautobot_device_with_existing_cmdb_id.custom_fields = {
            "external_cmdb_id": "SAME-VALUE"
        }
        device_info = DeviceInfo(uuid="test-uuid", external_cmdb_id="SAME-VALUE")

        result = _update_nautobot_device(
            device_info, mock_nautobot_device_with_existing_cmdb_id
        )

        assert result is False
        mock_nautobot_device_with_existing_cmdb_id.save.assert_not_called()

    def test_update_external_cmdb_id_clear_when_already_none(
        self, mock_nautobot_device
    ):
        """Test no update when clearing already-empty external_cmdb_id."""
        # Device has no external_cmdb_id set (empty dict)
        device_info = DeviceInfo(uuid="test-uuid", external_cmdb_id="")

        result = _update_nautobot_device(device_info, mock_nautobot_device)

        # Should still update since we're explicitly setting to None
        # (current_cf.get("external_cmdb_id") returns None, new_value is None)
        assert result is False
        mock_nautobot_device.save.assert_not_called()


SWITCH_INVENTORY = {
    "inventory": {
        "system_vendor": {
            "manufacturer": "Cisco Systems, Inc.",
            "product_name": "C93180YC-FX3",
            "serial_number": "SWSERIAL01",
        },
        "chassis": {"hostname": "leaf-1", "mac_address": "aa:bb:cc:00:10:00"},
        "components": [
            {"name": "Power Supply 1", "product_id": "NXA-PAC-650W-PE"},
            {"name": "Chassis", "product_id": "N9K-C93180YC-FX3"},
        ],
        "interfaces": [
            {"name": "Ethernet1/1", "mac_address": "aa:bb:cc:00:10:01"},
            {"name": "Ethernet1/2", "mac_address": "aa:bb:cc:00:10:02"},
            {"name": "Ethernet1/99", "mac_address": "aa:bb:cc:00:10:63"},
        ],
    }
}


def _switch_node(node_uuid, properties=None):
    node = MagicMock()
    node.uuid = node_uuid
    node.driver = "cisco_nxos"
    node.properties = properties if properties is not None else {}
    return node


def _nautobot_interface(device_id, name, mac=None):
    intf = MagicMock()
    intf.name = name
    intf.mac_address = mac
    intf.device = MagicMock(id=device_id)
    return intf


class TestSwitchSync:
    """A cisco_nxos node only fills in its existing Nautobot device."""

    @pytest.fixture
    def node_uuid(self):
        return str(uuid.uuid4())

    @pytest.fixture
    def ironic(self, node_uuid):
        ironic = MagicMock()
        ironic.get_node.return_value = _switch_node(
            node_uuid, {"chassis_mac": "aa:bb:cc:00:10:00"}
        )
        ironic.get_node_inventory.return_value = SWITCH_INVENTORY
        ironic.list_ports.return_value = []
        return ironic

    @pytest.fixture
    def device_type(self):
        device_type = MagicMock()
        device_type.id = "new-type"
        return device_type

    @pytest.fixture
    def device(self):
        device = MagicMock()
        device.serial = "SWSERIAL01"
        device.device_type = MagicMock(id="new-type")
        device.custom_fields = {"chassis_mac_address": "AA:BB:CC:00:10:00"}
        return device

    @pytest.fixture
    def interfaces(self, node_uuid):
        return [
            _nautobot_interface(node_uuid, "Ethernet1/1"),
            _nautobot_interface(node_uuid, "Ethernet1/2", "AA:BB:CC:00:10:02"),
            _nautobot_interface(node_uuid, "mgmt0"),
        ]

    @pytest.fixture
    def nautobot(self, device, device_type, interfaces):
        nautobot = MagicMock()
        nautobot.dcim.devices.get.return_value = device
        nautobot.dcim.device_types.filter.return_value = [device_type]
        nautobot.dcim.interfaces.filter.return_value = interfaces
        return nautobot

    @pytest.fixture
    def sync(self, ironic, nautobot, node_uuid):
        with (
            patch(
                "understack_workflows.oslo_event.nautobot_device_sync.IronicClient",
                return_value=ironic,
            ),
            patch(
                "understack_workflows.oslo_event.nautobot_device_sync."
                "sync_interfaces_from_data"
            ) as server_interfaces,
        ):
            yield lambda: (
                sync_device_to_nautobot(node_uuid, nautobot, MagicMock()),
                server_interfaces,
            )

    def test_fetch_reads_switch_fields(self, ironic, node_uuid):
        device_info, _, _, _ = fetch_node_details(
            node_uuid, ironic, MagicMock(), MagicMock()
        )

        assert device_info.serial_number == "SWSERIAL01"
        assert device_info.part_number == "N9K-C93180YC-FX3"
        assert device_info.custom_fields == {"chassis_mac_address": "AA:BB:CC:00:10:00"}
        assert device_info.name is None
        assert device_info.status is None

    def test_chassis_mac_comes_from_the_inventory(self, ironic, node_uuid):
        ironic.get_node.return_value = _switch_node(
            node_uuid, {"chassis_mac": "aa:bb:cc:00:99:99"}
        )

        device_info, _, _, _ = fetch_node_details(
            node_uuid, ironic, MagicMock(), MagicMock()
        )

        assert device_info.custom_fields["chassis_mac_address"] == "AA:BB:CC:00:10:00"

    def test_finds_device_by_node_uuid(self, sync, nautobot, node_uuid):
        result, _ = sync()

        assert result == EXIT_STATUS_SUCCESS
        nautobot.dcim.devices.get.assert_called_once_with(id=node_uuid)
        nautobot.dcim.devices.create.assert_not_called()

    def test_unchanged_device_is_not_saved(self, sync, device):
        sync()

        device.save.assert_not_called()

    def test_updates_serial_and_chassis_mac(self, sync, device):
        device.serial = "OLDSERIAL"
        device.custom_fields = {"chassis_mac_address": None, "external_cmdb_id": "x"}

        sync()

        assert device.serial == "SWSERIAL01"
        assert device.custom_fields == {
            "chassis_mac_address": "AA:BB:CC:00:10:00",
            "external_cmdb_id": "x",
        }
        device.save.assert_called_once_with()

    def test_device_type_mismatch_is_only_logged(self, sync, nautobot, device, caplog):
        current = MagicMock(id="old-type")
        device.device_type = current

        result, _ = sync()

        assert result == EXIT_STATUS_SUCCESS
        nautobot.dcim.device_types.filter.assert_called_once_with(
            part_number="N9K-C93180YC-FX3"
        )
        assert device.device_type is current
        device.save.assert_not_called()
        assert "does not match" in caplog.text

    def test_unknown_part_number_is_not_a_warning(self, sync, nautobot, device, caplog):
        nautobot.dcim.device_types.filter.return_value = []
        caplog.set_level(logging.INFO)

        sync()

        assert "matched 0 Nautobot device types" in caplog.text
        assert not [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING and "device types" in r.getMessage()
        ]

    def test_ambiguous_part_number_is_not_reported_as_mismatch(
        self, sync, nautobot, device, device_type, caplog
    ):
        device.device_type = MagicMock(id="old-type")
        nautobot.dcim.device_types.filter.return_value = [device_type, device_type]

        sync()

        assert "matched 2 Nautobot device types" in caplog.text
        assert "does not match" not in caplog.text

    def test_leaves_owned_fields_alone(self, sync, device):
        status, name, role, rack = (
            device.status,
            device.name,
            device.role,
            device.rack,
        )

        sync()

        assert (device.status, device.name, device.role, device.rack) == (
            status,
            name,
            role,
            rack,
        )

    def test_sets_interface_macs_by_name(self, sync, interfaces):
        sync()

        eth1, eth2, mgmt0 = interfaces
        assert eth1.mac_address == "AA:BB:CC:00:10:01"
        eth1.save.assert_called_once_with()
        eth2.save.assert_not_called()
        assert mgmt0.mac_address is None
        mgmt0.save.assert_not_called()

    def test_peer_switch_interfaces_are_left_alone(
        self, sync, nautobot, node_uuid, interfaces
    ):
        # A virtual chassis master's device filter also returns its peers'
        # interfaces, and a peer's may come first.
        peer = _nautobot_interface(str(uuid.uuid4()), "Ethernet1/1")
        nautobot.dcim.interfaces.filter.return_value = [peer, *interfaces]

        sync()

        assert peer.mac_address is None
        peer.save.assert_not_called()
        assert interfaces[0].mac_address == "AA:BB:CC:00:10:01"
        interfaces[0].save.assert_called_once_with()

    def test_interfaces_skipped_when_not_requested(
        self, ironic, nautobot, node_uuid, interfaces
    ):
        with patch(
            "understack_workflows.oslo_event.nautobot_device_sync.IronicClient",
            return_value=ironic,
        ):
            result = sync_device_to_nautobot(
                node_uuid, nautobot, MagicMock(), sync_interfaces=False
            )

        assert result == EXIT_STATUS_SUCCESS
        nautobot.dcim.interfaces.filter.assert_not_called()

    def test_null_inventory(self, ironic, nautobot, node_uuid, interfaces):
        ironic.get_node.return_value = _switch_node(
            node_uuid, {"chassis_mac": "aa:bb:cc:00:99:99"}
        )
        ironic.get_node_inventory.return_value = {"inventory": None}

        device_info, _, _, _ = fetch_node_details(
            node_uuid, ironic, MagicMock(), MagicMock()
        )

        assert device_info.serial_number is None
        assert device_info.custom_fields == {}

    def test_null_inventory_sections(self, ironic, node_uuid):
        ironic.get_node.return_value = _switch_node(node_uuid)
        ironic.get_node_inventory.return_value = {
            "inventory": {"system_vendor": None, "chassis": None, "components": None}
        }

        device_info, _, _, _ = fetch_node_details(
            node_uuid, ironic, MagicMock(), MagicMock()
        )

        assert device_info.serial_number is None
        assert device_info.part_number is None
        assert device_info.custom_fields == {}

    def test_never_creates_or_deletes_interfaces(self, sync, nautobot, interfaces):
        _, server_interfaces = sync()

        server_interfaces.assert_not_called()
        nautobot.dcim.interfaces.create.assert_not_called()
        nautobot.dcim.cables.create.assert_not_called()
        for intf in interfaces:
            intf.delete.assert_not_called()

    def test_missing_device_is_not_created(self, sync, nautobot):
        nautobot.dcim.devices.get.return_value = None

        result, _ = sync()

        assert result == EXIT_STATUS_FAILURE
        nautobot.dcim.devices.create.assert_not_called()
        nautobot.dcim.devices.delete.assert_not_called()


class TestSwitchDelete:
    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.delete_device_from_nautobot"
    )
    def test_switch_device_is_not_deleted(self, mock_delete):
        event_data = {
            "payload": {
                "ironic_object.data": {
                    "uuid": str(uuid.uuid4()),
                    "driver": "cisco_nxos",
                }
            },
        }

        result = handle_node_delete_event(MagicMock(), MagicMock(), event_data)

        assert result == EXIT_STATUS_SUCCESS
        mock_delete.assert_not_called()

    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.delete_device_from_nautobot"
    )
    def test_switch_in_top_level_ironic_object_is_not_deleted(self, mock_delete):
        event_data = {
            "ironic_object": {"uuid": str(uuid.uuid4()), "driver": "cisco_nxos"},
        }

        result = handle_node_delete_event(MagicMock(), MagicMock(), event_data)

        assert result == EXIT_STATUS_SUCCESS
        mock_delete.assert_not_called()

    @patch(
        "understack_workflows.oslo_event.nautobot_device_sync.delete_device_from_nautobot",
        return_value=EXIT_STATUS_SUCCESS,
    )
    def test_server_in_top_level_ironic_object_is_deleted(self, mock_delete):
        node_uuid = str(uuid.uuid4())
        event_data = {"ironic_object": {"uuid": node_uuid, "driver": "idrac"}}

        handle_node_delete_event(MagicMock(), MagicMock(), event_data)

        mock_delete.assert_called_once()
        assert mock_delete.call_args.args[0] == node_uuid
