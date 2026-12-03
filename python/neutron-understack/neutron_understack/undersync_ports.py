"""Fast bulk port listing for Undersync: ``GET /v2.0/undersync-ports``.

Undersync downloads every port to generate switch configuration. Through
``GET /v2.0/ports`` that is slow at tens of thousands of ports, and asking for
fewer ``fields`` barely helps, because neutron trims the fields only after it
has done all the work for each port:

- it loads an ORM ``Port`` with a dozen or so eagerly loaded relationships,
- every extension's ``extend_port_dict`` hook runs, ML2 extension drivers too,
- the trunk extension's bulk hook calls ``get_ports()`` *again* for all trunk
  subports, just to copy their MAC addresses into ``trunk_details``,
- the policy hook then checks every port, and every policy-guarded attribute
  of every port, against the caller's roles.

This plugin answers one admin-only policy check per request, then a handful of
flat SELECT's over the tables backing the fields Undersync reads, assembled
straight into dicts with no ORM objects.

Each entry matches the corresponding ``GET /v2.0/ports?fields=...`` entry for
the fields below, including which keys are omitted: ``binding:profile`` is
absent when a port has no ACTIVE binding, ``trunk_details`` when it is not a
trunk parent. Fields Undersync does not read are left out, which is what
Undersync already asks /v2.0/ports for with ``fields=``.

Not reproduced: ML2 copies the ``trusted`` port attribute into the profile
when the ``port_trusted`` extension is enabled. Undersync does not read it.
"""

from collections import defaultdict
from typing import ClassVar

import sqlalchemy as sa
from neutron import policy
from neutron.db import models_v2
from neutron.db.models import allowed_address_pair as aap_models
from neutron.plugins.ml2 import models as ml2_models
from neutron.services.trunk import models as trunk_models
from neutron_lib import constants as n_const
from neutron_lib.api.definitions import portbindings
from neutron_lib.db import api as db_api
from neutron_lib.services import base as service_base
from oslo_log import log as logging
from oslo_serialization import jsonutils

from neutron_understack.api.definitions import undersync_ports as apidef

LOG = logging.getLogger(__name__)


class UndersyncPortsPlugin(service_base.ServicePluginBase):
    """Advertises the undersync-ports extension. Holds no state of its own."""

    supported_extension_aliases: ClassVar[list[str]] = [apidef.ALIAS]

    @classmethod
    def get_plugin_type(cls):
        return "UNDERSYNC_PORTS"

    def get_plugin_description(self):
        return "Bulk port listing for Undersync"


class UndersyncPortsController:
    """Collection controller with a single action, ``index`` (GET)."""

    def index(self, request, **_kwargs):
        context = request.context
        policy.enforce(
            context, apidef.POLICY_NAME, target={"project_id": context.project_id}
        )
        return {apidef.COLLECTION_NAME: list_ports(context)}


def list_ports(context) -> list[dict]:
    """Every port, shaped like ``/v2.0/ports`` for the fields Undersync reads.

    All queries run in one reader transaction, so the result is a consistent
    snapshot (subject to the database's isolation level).
    """
    with db_api.CONTEXT_READER.using(context):
        session = context.session
        ports = _base_ports(session)
        _add_binding_profiles(session, ports)
        _add_fixed_ips(session, ports)
        _add_allowed_address_pairs(session, ports)
        _add_trunk_details(session, ports)
    return list(ports.values())


def _base_ports(session) -> dict[str, dict]:
    port = models_v2.Port
    rows = session.execute(
        sa.select(
            port.id,
            port.network_id,
            port.mac_address,
            port.device_owner,
            port.device_id,
        )
    )
    return {
        row.id: {
            "id": row.id,
            "network_id": row.network_id,
            "mac_address": row.mac_address,
            "device_owner": row.device_owner,
            "device_id": row.device_id,
            "fixed_ips": [],
            "allowed_address_pairs": [],
        }
        for row in rows
    }


def _add_binding_profiles(session, ports: dict[str, dict]) -> None:
    """``binding:profile`` from the port's ACTIVE binding, as ML2 reports it.

    ML2 leaves the binding attributes out entirely when a port has no ACTIVE
    binding, and uses the first ACTIVE one if (unexpectedly) there are several.
    """
    binding = ml2_models.PortBinding
    rows = session.execute(
        sa.select(binding.port_id, binding.profile).where(
            binding.status == n_const.ACTIVE
        )
    )
    for row in rows:
        port = ports.get(row.port_id)
        if port is None or portbindings.PROFILE in port:
            continue
        port[portbindings.PROFILE] = _load_profile(row.port_id, row.profile)


def _load_profile(port_id: str, profile: str | None) -> dict:
    # Same fallback as Ml2Plugin._get_profile: unset or unparsable is {}.
    if not profile:
        return {}
    try:
        return jsonutils.loads(profile)
    except Exception:
        LOG.error(
            "Serialized profile DB value %(value)r for port %(port)s is invalid",
            {"value": profile, "port": port_id},
        )
        return {}


def _add_fixed_ips(session, ports: dict[str, dict]) -> None:
    alloc = models_v2.IPAllocation
    # Port.fixed_ips is ordered by (ip_address, subnet_id); undersync takes the
    # first fixed IP of a router interface port, so keep that order.
    rows = session.execute(
        sa.select(alloc.port_id, alloc.subnet_id, alloc.ip_address).order_by(
            alloc.port_id, alloc.ip_address, alloc.subnet_id
        )
    )
    for row in rows:
        port = ports.get(row.port_id)
        if port is not None:
            port["fixed_ips"].append(
                {"subnet_id": row.subnet_id, "ip_address": row.ip_address}
            )


def _add_allowed_address_pairs(session, ports: dict[str, dict]) -> None:
    pair = aap_models.AllowedAddressPair
    rows = session.execute(sa.select(pair.port_id, pair.mac_address, pair.ip_address))
    for row in rows:
        port = ports.get(row.port_id)
        if port is not None:
            port["allowed_address_pairs"].append(
                {"mac_address": row.mac_address, "ip_address": row.ip_address}
            )


def _add_trunk_details(session, ports: dict[str, dict]) -> None:
    """``trunk_details`` on each trunk parent, as the trunk plugin reports it.

    The subport MAC comes from an outer join rather than a second port listing.
    """
    trunk = trunk_models.Trunk
    subport = trunk_models.SubPort
    subport_port = models_v2.Port
    rows = session.execute(
        sa.select(
            trunk.id.label("trunk_id"),
            trunk.port_id.label("parent_port_id"),
            subport.port_id,
            subport.segmentation_type,
            subport.segmentation_id,
            subport_port.mac_address,
        )
        .select_from(trunk)
        .outerjoin(subport, subport.trunk_id == trunk.id)
        .outerjoin(subport_port, subport_port.id == subport.port_id)
    )

    trunks: dict[str, tuple[str, list[dict]]] = {}
    sub_ports: defaultdict[str, list[dict]] = defaultdict(list)
    for row in rows:
        trunks.setdefault(row.trunk_id, (row.parent_port_id, sub_ports[row.trunk_id]))
        if row.port_id is None:  # a trunk with no subports
            continue
        entry = {
            "segmentation_id": row.segmentation_id,
            "segmentation_type": row.segmentation_type,
            "port_id": row.port_id,
        }
        if row.mac_address is not None:
            entry["mac_address"] = row.mac_address
        sub_ports[row.trunk_id].append(entry)

    for trunk_id, (parent_port_id, trunk_sub_ports) in trunks.items():
        port = ports.get(parent_port_id)
        if port is not None:
            port["trunk_details"] = {"trunk_id": trunk_id, "sub_ports": trunk_sub_ports}
