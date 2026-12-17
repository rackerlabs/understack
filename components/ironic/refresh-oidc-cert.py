"""Refresh Ironic's Dex root CA and reconcile eligible iDRAC SSO slots."""

import argparse
import configparser
import hashlib
import json
import random
import socket
import ssl
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import openstack
from openstack import exceptions as os_exceptions

CONF = Path("/etc/ironic/ironic.conf.d/bmc-sso-oidc.conf")
NAMESPACE_FILE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
CONFIGMAP = "ironic-oidc-https-cert"
RUNBOOK = "bmc-sso-dex"
SSO_RECORD = "oidc_sso_record"
SSO_FAILURE = "oidc_sso_failure"
# Stamped on the ConfigMap by whichever writer changes it (this job or the
# conductor init container), so the reconcile can wait for the mounted file.
CA_UPDATED_AT = "understack.rackspace.com/ca-updated-at"
# Kubelet refreshes ConfigMap volumes within about two minutes.
PROPAGATION_SECONDS = 300
# A bound on waiting, not a failure threshold: a node still running after
# this is rechecked on a later run once it is idle again.
NODE_TIMEOUT = 1800
MAX_NODES_PER_RUN = 5
# A node that fails with the same certificate waits 1h, 2h, 4h ... up to 24h.
BACKOFF_BASE_SECONDS = 3600
BACKOFF_MAX_SECONDS = 86400


class DriverRecordMissing(RuntimeError):
    """The node finished the runbook but the driver wrote no record."""


def kubectl(namespace, *args, **kwargs):
    return subprocess.run(
        ["kubectl", "--request-timeout=30s", "-n", namespace, *args],
        text=True,
        check=True,
        stdout=subprocess.PIPE,
        **kwargs,
    ).stdout


def eligible(node, runbook):
    return node.management_interface == "idrac-redfish" and bool(
        set(node.traits).intersection(runbook["traits"])
    )


def idle(node):
    return (
        node.provision_state in {"active", "manageable"}
        and not node.is_maintenance
        and not node.reservation
        and not node.target_provision_state
        and not node.target_power_state
    )


def provider_slot(runbook):
    for step in runbook["steps"]:
        if step["interface"] == "management" and step["step"] == "set_oidc_config":
            return str(step.get("args", {}).get("provider_index", 1))
    raise ValueError(f"{RUNBOOK} has no set_oidc_config step")


def slot_record(node, key, slot):
    return (node.driver_internal_info or {}).get(key, {}).get(slot, {})


def registered(node, slot, fingerprint, discovery_url):
    """True if the driver recorded this certificate for this slot and URL."""
    record = slot_record(node, SSO_RECORD, slot)
    return (
        record.get("certificate_sha256") == fingerprint
        and record.get("discovery_url") == discovery_url
    )


def last_failure(node, slot, fingerprint, discovery_url):
    """Seconds-since-epoch of the driver's last failure for this certificate."""
    record = slot_record(node, SSO_FAILURE, slot)
    if (
        record.get("certificate_sha256") != fingerprint
        or record.get("discovery_url") != discovery_url
    ):
        return 0, 0
    return record.get("last_failure", 0), record.get("attempts", 1)


def retry_after(node, slot, fingerprint, discovery_url):
    failed_at, attempts = last_failure(node, slot, fingerprint, discovery_url)
    if not failed_at:
        return 0
    delay = min(BACKOFF_BASE_SECONDS * 2 ** (max(attempts, 1) - 1), BACKOFF_MAX_SECONDS)
    return failed_at + delay


def run_node(api, node, runbook, slot, fingerprint, discovery_url):
    """Run the runbook on one node; return False if it was skipped."""
    # Recheck in case the node changed while earlier nodes ran.
    node = api.get_node(node.id)
    if not eligible(node, runbook) or not idle(node):
        print(f"Deferring node {node.id}: state={node.provision_state}", flush=True)
        return False
    source = node.provision_state
    print(f"Running {RUNBOOK} on node {node.id}", flush=True)
    api.put(
        f"/nodes/{node.id}/states/provision",
        json={
            "target": "service" if source == "active" else "clean",
            "runbook": runbook["uuid"],
        },
        raise_exc=True,
    )
    try:
        api.wait_for_nodes_provision_state([node.id], source, timeout=NODE_TIMEOUT)
    except os_exceptions.ResourceTimeout:
        print(
            f"Node {node.id} is still running {RUNBOOK}; it is rechecked once idle",
            flush=True,
        )
        return True
    result = api.get_node(node.id)
    if result.last_error:
        raise RuntimeError(result.last_error)
    if not registered(result, slot, fingerprint, discovery_url):
        if not slot_record(result, SSO_RECORD, slot) and not slot_record(
            result, SSO_FAILURE, slot
        ):
            raise DriverRecordMissing(
                f"node {node.id} finished {RUNBOOK} but the driver recorded nothing"
                " for the slot; the conductor image may lack record support"
            )
        raise RuntimeError(
            "recorded certificate does not match; conductors may still hold"
            " the previous CA file"
        )
    print(f"SSO certificate refreshed on node {node.id}", flush=True)
    return True


def reconcile_sso(api, fingerprint, discovery_url, now=None):
    now = time.time() if now is None else now
    runbook = api.get(f"/runbooks/{RUNBOOK}", raise_exc=True).json()
    if not runbook["disable_ramdisk"] or any(
        step["step"] == "clear_oidc_config" for step in runbook["steps"]
    ):
        raise ValueError(f"{RUNBOOK} must disable the ramdisk and must not clear OIDC")
    slot = provider_slot(runbook)

    nodes = []
    for node in api.nodes(details=True):
        if not eligible(node, runbook):
            continue
        if registered(node, slot, fingerprint, discovery_url):
            continue
        if not idle(node):
            print(f"Deferring node {node.id}: state={node.provision_state}", flush=True)
            continue
        until = retry_after(node, slot, fingerprint, discovery_url)
        if until > now:
            print(
                f"Backing off node {node.id} after repeated failures; "
                f"next try in {int(until - now)}s",
                flush=True,
            )
            continue
        nodes.append(node)
    if not nodes:
        print("No eligible idle iDRACs need a certificate refresh", flush=True)
        return
    # Nodes that never failed with this certificate go first; shuffling keeps a
    # node that errors before the driver records anything from starving others.
    random.shuffle(nodes)
    nodes.sort(key=lambda n: last_failure(n, slot, fingerprint, discovery_url)[0])
    failures = []
    started = 0
    for node in nodes:
        if started >= MAX_NODES_PER_RUN:
            print(
                f"{len(nodes)} candidates; handled {MAX_NODES_PER_RUN} this run",
                flush=True,
            )
            break
        try:
            if run_node(api, node, runbook, slot, fingerprint, discovery_url):
                started += 1
        except DriverRecordMissing as exc:
            # Every other node would repeat this, so stop the whole run.
            print(f"Stopping: {exc}", flush=True)
            raise
        except Exception as exc:
            started += 1
            failures.append(node.id)
            print(f"SSO refresh failed on node {node.id}: {exc}", flush=True)
    if failures:
        raise RuntimeError(f"SSO refresh failed on nodes: {', '.join(failures)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runbook",
        action="store_true",
        help="Also reconcile existing iDRACs (scheduled job only)",
    )
    args = parser.parse_args()
    config = configparser.ConfigParser(interpolation=None)
    config.read(CONF)  # silently no-ops when CONF is absent (secret is optional)
    discovery_url = config.get("drac", "oidc_discovery_url", fallback="").strip()
    if not discovery_url:
        print(f"No oidc_discovery_url in {CONF}, skipping", flush=True)
        return

    endpoint = urlsplit(discovery_url)
    if endpoint.scheme != "https" or not endpoint.hostname:
        raise ValueError("oidc_discovery_url must be an HTTPS URL with a hostname")

    print(f"Fetching TLS root CA from {endpoint.netloc}", flush=True)
    context = ssl.create_default_context()
    with socket.create_connection(
        (endpoint.hostname, endpoint.port or 443), timeout=15
    ) as connection:
        with context.wrap_socket(connection, server_hostname=endpoint.hostname) as tls:
            # Only use the verified chain: leaf first, trust anchor last. The
            # root is stable across renewals, unlike the intermediate that
            # the CA may pick at random on each issuance.
            chain = tls.get_verified_chain()
            if len(chain) < 2:
                raise ValueError("Dex TLS chain has no CA certificate above the leaf")
            pem = ssl.DER_cert_to_PEM_cert(chain[-1])
    namespace = NAMESPACE_FILE.read_text().strip()
    current = kubectl(
        namespace,
        "get",
        "configmap",
        CONFIGMAP,
        "--ignore-not-found",
        "-o",
        "json",
    )
    current = json.loads(current) if current.strip() else {}
    changed_at = current.get("metadata", {}).get("annotations", {}).get(CA_UPDATED_AT)
    if current.get("data", {}).get("dex-server.pem") != pem:
        changed_at = str(int(time.time()))
        configmap = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": CONFIGMAP,
                "namespace": namespace,
                "annotations": {CA_UPDATED_AT: changed_at},
            },
            "data": {"dex-server.pem": pem},
        }
        kubectl(namespace, "apply", "-f", "-", input=json.dumps(configmap))
        print(f"ConfigMap {CONFIGMAP} updated", flush=True)
    if args.runbook:
        try:
            wait = int(changed_at or 0) + PROPAGATION_SECONDS - time.time()
        except ValueError:
            wait = 0
        if wait > 0:
            # The conductors read the mounted file; let the new CA reach them.
            print(
                f"Waiting {int(wait)}s for the CA to reach the conductors", flush=True
            )
            time.sleep(wait)
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        with openstack.connect(baremetal_api_version="1.112") as connection:
            reconcile_sso(connection.baremetal, fingerprint, discovery_url)


if __name__ == "__main__":
    main()
