"""/v2.0/undersync-ports must agree with /v2.0/ports for the fields it serves.

The parity test drives a real ML2 + trunk plugin over SQLite, so the expected
side is whatever neutron's own port listing produces.
"""

import uuid
from unittest import mock

from neutron.plugins.ml2 import models as ml2_models
from neutron_lib import constants as n_const
from neutron_lib.api.definitions import portbindings

from neutron_understack import undersync_ports
from neutron_understack.api.definitions import undersync_ports as apidef
from neutron_understack.tests.scenarios.base import DEFAULT_PHYSNET
from neutron_understack.tests.scenarios.base import UnderstackMl2TrunkScenarioBase

# The fields undersync asks /v2.0/ports for (OpenStack::Api::NeutronPort).
UNDERSYNC_FIELDS = (
    "id",
    "mac_address",
    "network_id",
    "trunk_details",
    portbindings.PROFILE,
    "device_owner",
    "device_id",
    "fixed_ips",
    "allowed_address_pairs",
)

_FAKE_NN_TRUNK = str(uuid.uuid4())


def _normalised(ports):
    """Order-insensitive where neutron's own order is not defined."""
    result = {}
    for original in ports:
        port = dict(original)
        port["allowed_address_pairs"] = sorted(
            port["allowed_address_pairs"],
            key=lambda p: (p["ip_address"], p["mac_address"]),
        )
        if "trunk_details" in port:
            details = dict(port["trunk_details"])
            details["sub_ports"] = sorted(
                details["sub_ports"], key=lambda s: s["port_id"]
            )
            port["trunk_details"] = details
        result[port["id"]] = port
    return result


class TestUndersyncPortsParity(UnderstackMl2TrunkScenarioBase):
    def _port(self, net_id, **kwargs):
        res = self._create_port(
            self.fmt, net_id, arg_list=tuple(kwargs), is_admin=True, **kwargs
        )
        assert res.status_int == 201, res.body
        return self.deserialize(self.fmt, res)["port"]["id"]

    def _ports_api(self):
        query = "&".join(f"fields={field}" for field in UNDERSYNC_FIELDS)
        return self._list("ports", query_params=query, as_admin=True)["ports"]

    def _build_fixture_ports(self):
        net_a = self._make_network(self.fmt, "net-a", True)
        net_b = self._make_network(self.fmt, "net-b", True)
        subnet_a1 = self._make_subnet(
            self.fmt, net_a, gateway="10.1.0.1", cidr="10.1.0.0/24"
        )["subnet"]
        subnet_a2 = self._make_subnet(
            self.fmt, net_a, gateway="10.2.0.1", cidr="10.2.0.0/24"
        )["subnet"]
        self._make_subnet(self.fmt, net_b, gateway="10.3.0.1", cidr="10.3.0.0/24")
        net_a_id = net_a["network"]["id"]
        net_b_id = net_b["network"]["id"]

        # A port with one IP, and one with an IP on each subnet plus an
        # allowed address pair.
        self._port(net_a_id)
        self._port(
            net_a_id,
            fixed_ips=[
                {"subnet_id": subnet_a2["id"]},
                {"subnet_id": subnet_a1["id"]},
            ],
            allowed_address_pairs=[
                {"ip_address": "10.1.0.200"},
                {"ip_address": "10.1.0.100", "mac_address": "fa:16:3e:00:00:01"},
            ],
        )
        # A port with an owner and device id. (A router interface port needs
        # a real router to get past understack's SVI validation.)
        self._port(
            net_a_id,
            device_owner=n_const.DEVICE_OWNER_DHCP,
            device_id=str(uuid.uuid4()),
        )
        # A port without any IP.
        self._port(net_b_id, fixed_ips=[])

        # A bound baremetal trunk parent with two subports, and a trunk with
        # none.
        parent_id = self._bind_baremetal_port(net_a_id, DEFAULT_PHYSNET, "host-a")
        trunk = self.trunk_plugin.create_trunk(
            self.context,
            {
                "trunk": {
                    "port_id": parent_id,
                    "project_id": self._project_id,
                    "admin_state_up": True,
                    "sub_ports": [],
                }
            },
        )
        with mock.patch(
            "neutron_understack.utils.fetch_network_node_trunk_id",
            return_value=_FAKE_NN_TRUNK,
        ):
            self.trunk_plugin.add_subports(
                self.context,
                trunk["id"],
                {
                    "sub_ports": [
                        {
                            "port_id": self._port(net_b_id),
                            "segmentation_type": "vlan",
                            "segmentation_id": 1500 + offset,
                        }
                        for offset in range(2)
                    ]
                },
            )
        self.trunk_plugin.create_trunk(
            self.context,
            {
                "trunk": {
                    "port_id": self._port(net_b_id),
                    "project_id": self._project_id,
                    "admin_state_up": True,
                    "sub_ports": [],
                }
            },
        )

        # A port whose only binding is INACTIVE: ML2 omits binding:profile.
        inactive_id = self._port(net_b_id)
        with self.context.session.begin():
            self.context.session.query(ml2_models.PortBinding).filter_by(
                port_id=inactive_id
            ).update({"status": n_const.INACTIVE})

    def test_matches_ports_api(self):
        self._build_fixture_ports()

        expected = _normalised(self._ports_api())
        actual = _normalised(undersync_ports.list_ports(self.context))

        assert len(expected) == 9
        assert actual == expected

    def test_empty(self):
        assert undersync_ports.list_ports(self.context) == []


class TestUndersyncPortsApi(UnderstackMl2TrunkScenarioBase):
    """Through neutron's own API stack: routing, the shim controller, policy."""

    def get_additional_service_plugins(self):
        plugins = super().get_additional_service_plugins()
        plugins["undersync_ports_plugin_name"] = (
            "neutron_understack.undersync_ports.UndersyncPortsPlugin"
        )
        return plugins

    def _get(self, **kwargs):
        req = self.new_list_request(apidef.COLLECTION_PATH, **kwargs)
        return req.get_response(self.api)

    def test_admin_gets_collection(self):
        port_id = self._port_on_new_network()
        res = self._get(as_admin=True)
        assert res.status_int == 200, res.body
        body = self.deserialize(self.fmt, res)
        assert [port["id"] for port in body[apidef.COLLECTION_NAME]] == [port_id]

    def test_project_member_is_refused(self):
        self._port_on_new_network()
        res = self._get()
        assert res.status_int == 403, res.body

    def test_extension_is_advertised(self):
        req = self.new_list_request("extensions", as_admin=True)
        body = self.deserialize(self.fmt, req.get_response(self.api))
        assert apidef.ALIAS in {ext["alias"] for ext in body["extensions"]}

    def _port_on_new_network(self):
        net_id = self._make_network(self.fmt, "net", True)["network"]["id"]
        res = self._create_port(self.fmt, net_id, is_admin=True)
        assert res.status_int == 201, res.body
        return self.deserialize(self.fmt, res)["port"]["id"]
