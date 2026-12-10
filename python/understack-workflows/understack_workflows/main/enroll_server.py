# pylint: disable=E1131,C0103

import argparse
import json
import logging
import os
import time
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import quote

from ironicclient import exc as ironic_exc
from ironicclient.v1.node import Node

from understack_workflows import helpers
from understack_workflows import ironic_node
from understack_workflows.bmc import Bmc
from understack_workflows.bmc import bmc_for_ip_address
from understack_workflows.bmc_bios import update_dell_bios_settings
from understack_workflows.bmc_chassis_info import ChassisInfo
from understack_workflows.bmc_chassis_info import chassis_info
from understack_workflows.bmc_credentials import set_bmc_password
from understack_workflows.bmc_hostname import bmc_set_hostname
from understack_workflows.bmc_settings import update_dell_drac_settings
from understack_workflows.raid import configure_raid

logger = logging.getLogger(__name__)

MAX_PXE_INTERFACES = 8

# How long after power-on to keep re-inspecting until the BMC reports LLDP
# neighbours. A powered-off server has no link; ~5 minutes has been seen.
LLDP_TIMEOUT_SECS = 15 * 60
# Pause between inspections while waiting for LLDP.
LLDP_RETRY_DELAY_SECS = 30
# Ports come up within ~30s of each other, so an inspection can catch only some
# of them and fail the understack-ports topology check. Retry that only this
# many times: a real cabling fault looks the same and won't fix itself.
TOPOLOGY_ERROR_RETRIES = 1

ENROLLABLE_STATES = {"clean failed", "inspect failed", "enroll", "manageable"}

MAINTENANCE_REASON_PREFIX = "enroll: "
MAINTENANCE_REASON_MAX_LENGTH = 200
REDACTED = "***REDACTED***"


class NodeUpdateError(Exception):
    """Updating the Ironic node's attributes (which include BMC credentials) failed.

    Its message is deliberately generic: Ironic or ironicclient may echo the
    rejected patch, password included, in the underlying error.  That error is
    kept as __cause__ for the logs but must never reach the maintenance reason.
    """


# Provision states in which Ironic is still working on the node.  Setting
# maintenance in these states would stall the operation: Ironic ignores agent
# heartbeats from a node in maintenance (or aborts cleaning, depending on
# allow_provisioning_in_maintenance), so e.g. "clean wait" would never complete.
IN_PROGRESS_STATES = {
    "adopting",
    "clean wait",
    "cleaning",
    "deleting",
    "deploying",
    "inspect wait",
    "inspecting",
    "rescue wait",
    "rescuing",
    "service wait",
    "servicing",
    "unrescuing",
    "verifying",
    "wait call-back",
}


def main() -> None:
    """On-board a new baremetal node, or refresh an existing one.

    - Connect to the BMC using standard password, if that fails then use the
      password supplied in --old-bmc-password option, or factory default.

    - Ensure standard BMC password is set, and other basic BMC settings.

    - From BMC, discover basic chassis info: manufacturer, model, serial,

    - Find or create this baremetal node in Ironic:
      - Set the name to "{manufacturer}-{servicetag}".
      - Set the driver as appropriate for the manufacturer/model.
      - Set the node's external_cmdb_id, if one was provided.

    - If the node is in maintenance from a previous failed enrollment, clear
      it. If it is in maintenance for any other reason, refuse to proceed.

    - If node is not in an enrollable state then refuse to proceed.

    - Make ironic node "manageable" and run redfish inspection.  Post-inspection
      hooks will populate node attributes, traits, inventory  and create
      baremetal ports with all the required attributes based on the inventory
      data and its LLDP-discovered switch topology.

    - Configure the Dell HTTP-boot BIOS entries using the LLDP-confirmed PXE
      interfaces

    - Run configured post-inspection runbooks in order. Log each failure.
      After a runbook failure:
      - Maintenance on: preserve maintenance and stop enrollment.
      - Maintenance off: check the node state:
        - 'clean failed': move to 'manageable' and retry the runbook once.
        - Any other state, including 'manageable': stop enrollment.
        - Failed recovery or failed retry: stop enrollment.
      Setup errors (missing runbook, trait mismatch) stop enrollment.
      Cleaning-step failures normally enable maintenance and require an
      operator to clear it before re-enrollment.

    - Optionally configure RAID.

    - Optionally apply firmware updates.

    - Transition the node to the 'available' state (implies cleaning).

    - If enrollment fails after the node is found or created, put the node into
      maintenance mode with the failure as the reason, unless Ironic is still
      working on it (e.g. our wait timed out during cleaning).
    """
    helpers.setup_logger()
    args = argument_parser().parse_args()

    node_uuid = enroll(
        ip_address=args.ip_address,
        old_password=args.old_password,
        firmware_update=args.firmware_update,
        raid_configure=args.raid_configure,
        external_cmdb_id=args.external_cmdb_id,
        post_inspection_runbooks=args.post_inspection_runbooks,
    )

    if args.node_uuid_output:
        Path(args.node_uuid_output).write_text(node_uuid + "\n")


def enroll(
    ip_address: str,
    firmware_update: bool,
    raid_configure: bool,
    old_password: str | None,
    external_cmdb_id: int | str | None,
    post_inspection_runbooks: list[str],
) -> str:
    logger.info("Starting enroll workflow for bmc_ip_address=%s", ip_address)

    if external_cmdb_id:
        logger.info("  external_cmdb_id=%s", external_cmdb_id)

    bmc = bmc_for_ip_address(ip_address)
    device_info = initialize_bmc(bmc, old_password)
    node_attributes = ironic_node.NodeAttributes(
        bmc=bmc,
        name=device_name(device_info),
        manufacturer=device_info.manufacturer,
        external_cmdb_id=external_cmdb_id,
    )

    node = ironic_node.find_or_create(node_attributes)

    if node.provision_state not in ENROLLABLE_STATES:
        raise Exception(
            f"Re-enroll cannot proceed unless node is in one of the states "
            f"{sorted(ENROLLABLE_STATES)} but node {node.uuid} "
            f"is in '{node.provision_state}'."
        )

    # Someone else put the node into maintenance for their own reasons, so
    # leave it alone (and don't overwrite their reason with ours).
    if node.maintenance and not is_our_maintenance(node):
        raise Exception(
            f"Re-enroll cannot proceed because node {node.uuid} is in maintenance "
            f"mode with reason {node.maintenance_reason!r}. An operator should "
            f"clear maintenance mode on the node before re-enrolling it."
        )

    try:
        # Maintenance set by a previous failed enrollment: clear it before
        # touching the node. Ironic refuses manual cleaning (runbooks) in
        # maintenance and pauses automated cleaning until it is cleared.
        if node.maintenance:
            logger.info(
                "[node:%s] Clearing maintenance mode, previous reason: %s",
                node.uuid,
                node.maintenance_reason,
            )
            ironic_node.clear_maintenance(node)

        if node.provision_state == "enroll":
            # From "enroll", "manage" validates the BMC credentials, so update
            # first in case Ironic holds a stale BMC address or password.
            update_node(node, node_attributes)
            ironic_node.make_manageable(node)
        else:
            # Ironic refuses driver/interface changes in failed states such as
            # "inspect failed", so make those nodes manageable before updating.
            ironic_node.make_manageable(node)
            update_node(node, node_attributes)

        do_destructive_enroll(
            bmc, node, firmware_update, raid_configure, post_inspection_runbooks
        )
        logger.info(
            "Enroll successful for node %s %s %s", node.uuid, node.name, ip_address
        )
        return str(node.uuid)
    except Exception as exc:
        record_failure(node, exc, secrets=(bmc.password, old_password))
        raise


def update_node(node: Node, attrs: ironic_node.NodeAttributes) -> None:
    """Update the node's attributes, hiding the error detail (see NodeUpdateError)."""
    try:
        ironic_node.update_ironic_node(node, attrs)
    except Exception as exc:
        raise NodeUpdateError(
            f"failed to update Ironic node {node.uuid} attributes "
            f"({type(exc).__name__}), see workflow logs"
        ) from exc


def record_failure(node: Node, exc: Exception, secrets: Iterable[str | None]) -> None:
    """Put the node into maintenance with the failure as the reason.

    The failure may just be our own wait timing out while Ironic is still
    working on the node (e.g. cleaning after "provide" is in "clean wait").
    Maintenance would stall that operation, so we re-fetch the node and leave
    it alone if it is still in progress or already in maintenance.

    Anyone with read access to the node can see the reason, so it is built by
    maintenance_reason(), which scrubs ``secrets`` out of it.

    Never raises: the original enrollment error is what matters.
    """
    try:
        reason = maintenance_reason(exc, secrets)
        current = ironic_node.refresh(node, fields=["provision_state", "maintenance"])
        if current.maintenance:
            logger.warning(
                "[node:%s] Preserving existing maintenance after enrollment failure",
                node.uuid,
            )
            return
        provision_state = current.provision_state
        if provision_state in IN_PROGRESS_STATES:
            logger.warning(
                "[node:%s] Not setting maintenance after enrollment failure because "
                "node is still in progress in provision state %r: %s",
                node.uuid,
                provision_state,
                reason,
            )
            return
        ironic_node.set_maintenance(node, reason)
    except Exception:
        logger.exception("[node:%s] Failed to set maintenance reason", node.uuid)


def is_our_maintenance(node: Node) -> bool:
    """Whether the node's maintenance was set by a previous enrollment failure."""
    return (node.maintenance_reason or "").startswith(MAINTENANCE_REASON_PREFIX)


def maintenance_reason(exc: Exception, secrets: Iterable[str | None] = ()) -> str:
    """Format an enrollment failure as an Ironic maintenance reason.

    The reason is visible to anyone who can read the node, so every secret in
    ``secrets`` (the BMC passwords) is scrubbed out of the exception text,
    including the escaped forms it takes when an error echoes it as JSON, as a
    Python repr, or URL-encoded.  Scrubbing happens before truncation so a
    secret can't survive by being cut in half.
    """
    message = _scrub(str(exc), secrets) or f"failed with {type(exc).__name__}"
    return f"{MAINTENANCE_REASON_PREFIX}{message}"[:MAINTENANCE_REASON_MAX_LENGTH]


def _scrub(text: str, secrets: Iterable[str | None]) -> str:
    variants = set()
    for secret in secrets:
        if not isinstance(secret, str) or not secret:
            continue
        variants.update(
            {
                secret,
                json.dumps(secret)[1:-1],
                json.dumps(secret, ensure_ascii=False)[1:-1],
                repr(secret)[1:-1],
                quote(secret, safe=""),
            }
        )
    # Longest first, so a secret that contains another is replaced whole.
    for variant in sorted(variants, key=len, reverse=True):
        text = text.replace(variant, REDACTED)
    return text


def do_destructive_enroll(
    bmc: Bmc,
    node: Node,
    firmware_update: bool,
    raid_configure: bool,
    post_inspection_runbooks: list[str],
):
    """Inspect, configure and clean the node, leaving it available."""
    # Out-of-band redfish inspection creates the baremetal ports, and the
    # understack-ports hook names them and sets their switch connections and
    # PXE flag from the LLDP neighbours the BMC reports.
    inventory = inspect_until_lldp(node)

    # If normal PXE/HTTP port is available then tell BIOS to use that interface
    # for future network boots into the IPA image for cleaning or deployment:

    pxe_interface = ironic_node.pxe_enabled_bios_name(node)
    if not pxe_interface:
        raise RuntimeError(
            f"[node:{node.uuid}] Redfish inspection produced no pxe_enabled ports "
            "cannot configure HTTP boot."
        )
    logger.info("[node:%s] Selected PXE interface %s", node.uuid, pxe_interface)
    update_dell_bios_settings(bmc, pxe_interface=pxe_interface)

    run_post_inspection_runbooks(node, post_inspection_runbooks)

    if raid_configure:
        configure_raid(node, inventory)
        # RAID reconfiguration changes the disk layout; refresh inventory.
        ironic_node.inspect_out_of_band(node)
    else:
        logger.info("%s RAID configuration was not requested", node.uuid)

    if firmware_update:
        ironic_node.apply_firmware_updates(node)

    ironic_node.transition(node, target_state="provide", expected_state="available")


class LldpTimeoutError(RuntimeError):
    """The BMC reported no LLDP neighbours before LLDP_TIMEOUT_SECS."""


def inspect_until_lldp(node: Node) -> dict:
    """Run redfish inspection until it finds LLDP neighbours; return the inventory.

    A powered-off server has no link, so the BMC has no LLDP data for it: we
    power it on (into BIOS setup) and re-inspect until some interface has an
    LLDP neighbour, for up to LLDP_TIMEOUT_SECS.

    Only failures that LLDP still coming up explains are retried:

    - inspection succeeds but no interface has an LLDP neighbour yet
    - inspection fails with the understack-ports TopologyError, which happens
      when only some ports are up yet (retried TOPOLOGY_ERROR_RETRIES times)

    Any other inspection failure is raised at once, as is maintenance set on
    the node while we wait (e.g. by Ironic after a power failure).
    """
    powered_on = ironic_node.power_on_parked(node)
    started = time.monotonic()
    deadline = started + LLDP_TIMEOUT_SECS
    topology_retries = TOPOLOGY_ERROR_RETRIES

    while True:
        try:
            ironic_node.inspect_out_of_band(node)
        except ironic_exc.StateTransitionFailed:
            current = _refresh_for_retry(node)
            if topology_retries > 0 and "TopologyError" in (current.last_error or ""):
                topology_retries -= 1
                logger.warning(
                    "[node:%s] Inspection found an incomplete switch topology, "
                    "which could be because not all ports are up yet; "
                    "retrying in %ss: %s",
                    node.uuid,
                    LLDP_RETRY_DELAY_SECS,
                    current.last_error,
                )
                time.sleep(LLDP_RETRY_DELAY_SECS)
                ironic_node.make_manageable(current)
                continue
            raise

        inventory = ironic_node.get_node_inventory(node)
        connected = ironic_node.lldp_connected_interface_names(inventory)
        if connected:
            logger.info(
                "[node:%s] LLDP neighbours found for %s after %ds",
                node.uuid,
                ", ".join(connected),
                time.monotonic() - started,
            )
            return inventory

        if time.monotonic() + LLDP_RETRY_DELAY_SECS > deadline:
            raise LldpTimeoutError(
                f"[node:{node.uuid}] BMC reported no LLDP neighbours for any "
                f"interface after {LLDP_TIMEOUT_SECS // 60} minutes"
                f"{' (powered on at the start)' if powered_on else ''}; "
                "check the cabling and that the switches send LLDP"
            )
        logger.info(
            "[node:%s] No LLDP neighbours yet, re-inspecting in %ss",
            node.uuid,
            LLDP_RETRY_DELAY_SECS,
        )
        time.sleep(LLDP_RETRY_DELAY_SECS)
        _refresh_for_retry(node)


def _refresh_for_retry(node: Node) -> Node:
    """Re-read the node before retrying, refusing to go on if in maintenance."""
    current = ironic_node.refresh(
        node,
        fields=[
            "uuid",
            "provision_state",
            "maintenance",
            "maintenance_reason",
            "last_error",
        ],
    )
    if current.maintenance:
        raise RuntimeError(
            f"[node:{node.uuid}] Node went into maintenance while waiting for "
            f"LLDP: {current.maintenance_reason}"
        )
    return current


def run_post_inspection_runbooks(
    node: Node, post_inspection_runbooks: list[str]
) -> None:
    """Run configured runbooks, stopping enrollment if one cannot complete.

    Only a cleaning failure (StateTransitionFailed) is recovered. Setup errors
    such as a missing runbook or a trait mismatch propagate unchanged.

    Cleaning-step failures normally enable maintenance. Preserve it and stop;
    an operator must clear it before re-enrollment. A 'clean failed' node with
    maintenance off failed before any step ran (e.g. cleaning preparation), so
    it is moved to 'manageable' and the runbook is retried once.
    """
    for runbook in post_inspection_runbooks:
        for attempt in (1, 2):
            try:
                ironic_node.run_post_inspection_runbook(node, runbook)
                break
            except ironic_exc.StateTransitionFailed as exc:
                logger.exception(
                    "[node:%s] Post-inspection runbook %s failed (attempt %d)",
                    node.uuid,
                    runbook,
                    attempt,
                )
                try:
                    current = ironic_node.refresh(node)
                except Exception:
                    logger.exception("[node:%s] Could not refresh node", node.uuid)
                    raise exc from None
                # Ironic's cleaning error fields cannot establish maintenance
                # ownership.
                if current.maintenance:
                    raise RuntimeError(
                        f"[node:{node.uuid}] Runbook {runbook!r} failed and the "
                        "node is in maintenance; an operator must clear "
                        f"maintenance before re-enrolling: {exc}"
                    ) from exc
                if attempt == 2 or current.provision_state != "clean failed":
                    raise
                ironic_node.make_manageable(current)
                logger.warning(
                    "[node:%s] Retrying post-inspection runbook %s once",
                    node.uuid,
                    runbook,
                )


def initialize_bmc(bmc: Bmc, old_password: str | None) -> ChassisInfo:
    """Discover and configure BMC with Undercloud standard settings."""
    set_bmc_password(
        ip_address=bmc.ip_address,
        new_password=bmc.password,
        old_password=old_password,
    )

    device_info = chassis_info(bmc)
    for line in device_info.dump:
        logger.info("Discovered %s", line)

    if device_info.manufacturer == "Dell":
        update_dell_drac_settings(bmc)

    bmc_set_hostname(bmc, device_info.bmc_hostname, device_name(device_info))
    return device_info


def device_name(device_info: ChassisInfo) -> str:
    return f"{device_info.manufacturer}-{device_info.serial_number}"


def parse_bool(value: str) -> bool:
    return value.lower() == "true"


def parse_runbooks(value: str) -> list[str]:
    """Parse an ordered JSON array of runbook names or UUIDs."""
    try:
        runbooks = json.loads(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "Expected a JSON array of runbook names or UUIDs"
        ) from exc
    if not isinstance(runbooks, list) or any(
        not isinstance(runbook, str) or not runbook.strip() for runbook in runbooks
    ):
        raise argparse.ArgumentTypeError(
            "Expected a JSON array of nonempty runbook names or UUIDs"
        )
    return runbooks


def argument_parser():
    parser = argparse.ArgumentParser(
        prog=os.path.basename(__file__),
        description="Run the server enroll workflow",
    )
    parser.add_argument(
        "--node-uuid-output",
        help="Write node UUID to this file after successful enrollment",
    )
    parser.add_argument("--ip-address", required=True, help="IP Address of BMC")
    parser.add_argument(
        "--old-password",
        required=False,
        help="Old (current) BMC password",
    )
    parser.add_argument(
        "--post-inspection-runbooks",
        type=parse_runbooks,
        default=[],
        help=(
            "JSON array of runbook names or UUIDs to execute in order "
            "after inspection and BIOS configuration"
        ),
    )
    parser.add_argument(
        "--firmware-update",
        type=parse_bool,
        default=False,
        help="Run firmware update runbooks after inspection",
    )
    parser.add_argument(
        "--raid-configure",
        type=parse_bool,
        default=True,
        help="Configure RAID before inspection",
    )
    parser.add_argument(
        "--external-cmdb-id",
        type=helpers.int_or_str,
        required=False,
        default=None,
        help="External CMDB ID",
    )
    return parser


if __name__ == "__main__":
    main()
