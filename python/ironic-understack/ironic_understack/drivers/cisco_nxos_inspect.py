"""Non-destructive inspect interface for Cisco NX-OS switches."""

import re
from typing import ClassVar

import requests
from ironic.common import exception
from ironic.common import states
from ironic.common.inspection_rules import engine
from ironic.drivers import base
from ironic.drivers.modules import inspect_utils
from oslo_log import log

from ironic_understack.conf import CONF
from ironic_understack.drivers import cisco_nxos_base
from ironic_understack.drivers import cisco_nxos_firmware
from ironic_understack.drivers.cisco_nxos_base import CiscoNxosInterface
from ironic_understack.utils import nxos_api

LOG = log.getLogger(__name__)

# NX-OS reports ``manufacturer`` in ``show version``; this is the fallback.
MANUFACTURER = "Cisco Systems, Inc."

# ``show version`` chassis_id wraps the model in the vendor, the family and
# the word Chassis, e.g. ``cisco Nexus9000 C93180YC-FX3 Chassis``. Older
# platforms have no separate model (``Nexus 5548 Chassis``) or describe the
# supervisor after it (``cisco Nexus 3064 Chassis ("48x10GE Supervisor")``).
CHASSIS_VENDOR = re.compile(r"^cisco\s+", re.IGNORECASE)
CHASSIS_SUFFIX = re.compile(r"(?:^|\s+)chassis\b.*$", re.IGNORECASE)
CHASSIS_FAMILY = re.compile(r"^nexus\s*\d+\s+(?=\S)", re.IGNORECASE)

# Read in one NX-API request. The first two are required; the rest only
# enrich the inventory, so a switch that cannot answer them is still inspected.
COMMANDS = [
    "show version",
    "show interface",
    "show vdc detail",
    "show system resources",
    "show inventory",
    "show interface transceiver",
]

# Read in a second request, as text: ``show ssh key`` has no structured
# output on every release.
SSH_KEY_COMMAND = "show ssh key"


class CiscoNxosInspect(CiscoNxosInterface, base.InspectInterface):
    """Inspect an NX-OS switch over NX-API using only ``show`` commands.

    Records the NX-OS version and the SSH host keys, runs the
    ``[cisco_nxos] inspection_hooks`` on the inspection data (see
    :func:`_inspection_data`), stores it and applies inspection rules to it,
    as redfish inspection does. Baremetal ports are not created here; that is
    left to an inspection hook working from the inventory's interfaces.

    A server's LLDP chassis ID matches an interface's MAC when the switch
    sends per-interface chassis IDs (the NX-OS default), or the inventory's
    ``chassis.mac_address`` when it is configured with
    ``lldp chassis-id switch``. The
    LLDP port ID matches the interface name either way.

    The switch configuration is never changed.
    """

    # A switch has no memory_mb/local_gb/cpu_arch to report.
    ESSENTIAL_PROPERTIES: ClassVar[set] = set()

    def __init__(self):
        super().__init__()
        enabled = [
            name.strip()
            for name in CONF.cisco_nxos.inspection_hooks.split(",")
            if name.strip()
        ]
        self.hooks = inspect_utils.validate_inspection_hooks("cisco_nxos", enabled)

    def inspect_hardware(self, task):
        node = task.node
        client = cisco_nxos_base.client(node)
        try:
            with client:
                version, iface, vdc, resources, inv, xcvr = client.show_many(COMMANDS)
                ssh_host_keys = _ssh_host_keys(node, client)
        except (nxos_api.NxosApiError, requests.RequestException) as e:
            raise exception.HardwareInspectionFailure(
                error=f"NX-API {client.url}: {nxos_api.describe_error(e)}"
            ) from e

        try:
            version = _required(version)
            interfaces = nxos_api.parse_ethernet_interfaces(_required(iface))
        except nxos_api.NxosApiError as e:
            raise exception.HardwareInspectionFailure(
                error=f"NX-API {client.url}: {e}"
            ) from e

        details = {
            "chassis_mac": _optional(
                node, nxos_api.parse_chassis_mac, vdc, "the switch MAC"
            ),
            "cpu_count": _optional(
                node, nxos_api.parse_cpu_count, resources, "the CPU count"
            ),
            "components": _optional(
                node, nxos_api.parse_inventory, inv, "the hardware inventory"
            ),
            "transceivers": _optional(
                node, nxos_api.parse_transceivers, xcvr, "the transceivers"
            ),
        }

        _record_firmware(task, version)
        inventory, plugin_data = _inspection_data(
            version, interfaces, ssh_host_keys=ssh_host_keys, **details
        )
        inspect_utils.run_inspection_hooks(
            task, inventory, plugin_data, self.hooks, None
        )
        inspect_utils.store_inspection_data(node, inventory, plugin_data, task.context)
        engine.apply_rules(task, inventory, plugin_data, "main")
        node.save()
        return states.MANAGEABLE


def _required(body: dict | nxos_api.NxosApiError) -> dict:
    """Return a command's output from ``show_many``, raising its error."""
    if isinstance(body, nxos_api.NxosApiError):
        raise body
    return body


def _optional(node, parse, body: dict | nxos_api.NxosApiError, what: str):
    """Return ``parse(body)``, or None if the switch cannot report it.

    Used for the details that only enrich the inventory, so a switch that
    rejects the command or reports nothing is logged rather than failed.
    """
    if isinstance(body, nxos_api.NxosApiError):
        LOG.warning("[node:%s] Could not read %s: %s", node.uuid, what, body)
        return None
    value = parse(body)
    if not value:
        LOG.warning("[node:%s] Switch did not report %s", node.uuid, what)
        return None
    return value


def _ssh_host_keys(node, client) -> dict[str, dict] | None:
    """Return the SSH host keys, or None if the switch cannot report them.

    Like the other optional details, a failure is logged, not raised.
    """
    try:
        keys = client.show_ssh_host_keys()
    except (nxos_api.NxosApiError, requests.RequestException) as e:
        LOG.warning(
            "[node:%s] Could not read the SSH host keys: %s",
            node.uuid,
            nxos_api.describe_error(e),
        )
        return None
    if not keys:
        LOG.warning("[node:%s] Switch did not report SSH host keys", node.uuid)
        return None
    return keys


def _record_firmware(task, version: dict) -> None:
    """Record the NX-OS and BIOS versions; none reported does not fail inspect."""
    try:
        cisco_nxos_firmware.record_versions(task, version)
    except exception.UnsupportedDriverExtension:
        LOG.warning(
            "[node:%s] show version reported no NX-OS or BIOS version",
            task.node.uuid,
        )


def _inspection_data(
    version: dict,
    interfaces: list[dict[str, str]],
    chassis_mac: str | None = None,
    cpu_count: int | None = None,
    components: list[dict[str, str]] | None = None,
    transceivers: dict[str, dict[str, str]] | None = None,
    ssh_host_keys: dict[str, dict] | None = None,
) -> tuple[dict, dict]:
    """Build the inventory and plugin data stored for the node.

    The inventory uses the standard keys where they fit: ``interfaces``
    (always present, even if empty), ``system_vendor``, ``cpu`` and
    ``memory`` (see :func:`cpu` and :func:`memory`), the others each left
    out if not reported.

    - ``chassis`` describes the switch itself (see :func:`chassis`): its
      MAC is kept out of ``interfaces`` because it is not a port, as agent
      inspection keeps ``bmc_mac``.
    - An interface with a transceiver has it under ``transceiver``.
    - ``components`` lists the chassis, slots, power supplies and fans from
      ``show inventory``.

    The plugin data has ``ssh_host_keys``, keyed by algorithm (see
    :func:`nxos_api.parse_ssh_host_keys`), if the switch reported any: they
    describe the switch's configuration, not its hardware.
    """
    transceivers = transceivers or {}
    found: list[dict] = []
    for i in interfaces:
        entry: dict = {"name": i["interface"], "mac_address": i["mac"]}
        if xcvr := transceivers.get(i["interface"]):
            entry["transceiver"] = xcvr
        found.append(entry)

    inventory = {
        "system_vendor": system_vendor(version),
        "cpu": cpu(version, cpu_count),
        "memory": memory(version),
        "chassis": chassis(version, chassis_mac),
        "components": components,
    }
    plugin_data = {"ssh_host_keys": ssh_host_keys} if ssh_host_keys else {}
    return {
        "interfaces": found,
        **{k: v for k, v in inventory.items() if v},
    }, plugin_data


def chassis(version: dict, mac_address: str | None) -> dict[str, str]:
    """Return the inventory's ``chassis``: ``hostname`` and ``mac_address``.

    ``hostname`` is ``show version`` host_name; ``mac_address`` is the
    switch MAC from ``show vdc detail``. Either is left out if not reported.
    """
    name = version.get("host_name")
    found = {
        "hostname": name.strip() if isinstance(name, str) else None,
        "mac_address": mac_address,
    }
    return {k: v for k, v in found.items() if v}


def system_vendor(version: dict) -> dict[str, str]:
    """Return the inventory's ``system_vendor`` from ``show version``.

    Has ``manufacturer``, ``product_name`` (the chassis model, e.g.
    ``C93180YC-FX3``) and ``serial_number``, each left out if not
    reported.
    """
    found = {
        "manufacturer": version.get("manufacturer") or MANUFACTURER,
        "product_name": product_name(version.get("chassis_id")),
        "serial_number": version.get("proc_board_id"),
    }
    return {k: str(v) for k, v in found.items() if v}


def product_name(chassis_id) -> str | None:
    """Return the chassis model from ``show version`` chassis_id.

    Drops the leading ``cisco``, then ``Chassis`` and anything after it,
    then the family (``Nexus9000``) if a model follows it. A platform with
    no separate model keeps the family name: ``Nexus 5548 Chassis`` is
    ``Nexus 5548``. The original (trimmed) is kept if nothing would be left.
    """
    if not isinstance(chassis_id, str):
        return None
    raw = chassis_id.strip()
    model = CHASSIS_SUFFIX.sub("", CHASSIS_VENDOR.sub("", raw)).strip()
    model = CHASSIS_FAMILY.sub("", model)
    return model or raw or None


def cpu(version: dict, count: int | None) -> dict:
    """Return the inventory's ``cpu``: ``model_name`` and ``count``.

    ``model_name`` is ``show version`` cpu_name; ``count`` is the number of
    logical CPUs. Either is left out if not reported.
    """
    model = version.get("cpu_name")
    found = {
        "model_name": model.strip() if isinstance(model, str) else None,
        "count": count,
    }
    return {k: v for k, v in found.items() if v}


def memory(version: dict) -> dict:
    """Return the inventory's ``memory``: ``total`` bytes and ``physical_mb``.

    From ``show version`` memory, which is the memory NX-OS sees (a little
    under what is installed), and is only used when reported in kB. The
    amount is converted to an integer, since some releases report it as a
    string.
    """
    amount = _to_int(version.get("memory"))
    unit = version.get("mem_type")
    if amount is None or amount <= 0:
        return {}
    if not isinstance(unit, str) or unit.strip().lower() != "kb":
        return {}
    total = amount * 1024
    return {"total": total, "physical_mb": total // (1024 * 1024)}


def _to_int(value) -> int | None:
    """Return a reported number as an int, or None if it is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None
