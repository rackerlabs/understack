"""Refresh Ironic's Dex issuing CA and reconcile eligible iDRAC SSO slots."""

import argparse
import configparser
import hashlib
import json
import socket
import ssl
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

CONF = Path("/etc/ironic/ironic.conf.d/bmc-sso-oidc.conf")
NAMESPACE_FILE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
CONFIGMAP = "ironic-oidc-https-cert"
RUNBOOK = "bmc-sso-dex"
SSO_RECORD = "oidc_sso_record"
# Longer than Ironic's 1800s clean/service callback timeout.
NODE_TIMEOUT = 2000
MAX_NODES_PER_RUN = 5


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


def registered(node, slot, fingerprint, discovery_url):
    """True if the driver recorded this certificate for this slot and URL."""
    record = (node.driver_internal_info or {}).get(SSO_RECORD, {}).get(slot, {})
    return (
        record.get("certificate_sha256") == fingerprint
        and record.get("discovery_url") == discovery_url
    )


def reconcile_sso(api, fingerprint, discovery_url):
    runbook = api.get(f"/runbooks/{RUNBOOK}").json()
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
        nodes.append(node)
    if not nodes:
        print("No eligible idle iDRACs need a certificate refresh", flush=True)
        return
    if len(nodes) > MAX_NODES_PER_RUN:
        print(
            f"{len(nodes)} nodes pending; handling {MAX_NODES_PER_RUN} this run",
            flush=True,
        )
        nodes = nodes[:MAX_NODES_PER_RUN]
    failures = []
    for node in nodes:
        try:
            # Recheck in case the node changed while earlier nodes ran.
            node = api.get_node(node.id)
            if not eligible(node, runbook) or not idle(node):
                print(
                    f"Deferring node {node.id}: state={node.provision_state}",
                    flush=True,
                )
                continue
            source = node.provision_state
            print(f"Running {RUNBOOK} on node {node.id}", flush=True)
            api.put(
                f"/nodes/{node.id}/states/provision",
                json={
                    "target": "service" if source == "active" else "clean",
                    "runbook": runbook["uuid"],
                },
            )
            api.wait_for_nodes_provision_state([node.id], source, timeout=NODE_TIMEOUT)
            result = api.get_node(node.id)
            if result.last_error:
                raise RuntimeError(result.last_error)
            if not registered(result, slot, fingerprint, discovery_url):
                raise RuntimeError("driver did not record the current certificate")
            print(f"SSO certificate refreshed on node {node.id}", flush=True)
        except Exception as exc:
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

    print(f"Fetching TLS issuing CA from {endpoint.netloc}", flush=True)
    context = ssl.create_default_context()
    with socket.create_connection(
        (endpoint.hostname, endpoint.port or 443), timeout=15
    ) as connection:
        with context.wrap_socket(connection, server_hostname=endpoint.hostname) as tls:
            # Only use the verified chain: leaf first, then its issuing CA.
            # Renewing a leaf under the same CA requires no iDRAC changes.
            chain = tls.get_verified_chain()
            if len(chain) < 2:
                raise ValueError("Dex TLS chain has no issuing CA certificate")
            pem = ssl.DER_cert_to_PEM_cert(chain[1])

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
    updated = current.get("data", {}).get("dex-server.pem") != pem
    if updated:
        configmap = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": CONFIGMAP, "namespace": namespace},
            "data": {"dex-server.pem": pem},
        }
        kubectl(namespace, "apply", "-f", "-", input=json.dumps(configmap))
        print(f"ConfigMap {CONFIGMAP} updated", flush=True)

    if args.runbook:
        if updated:
            # Give the new ConfigMap time to reach the conductors.
            print("Issuing CA changed; running the runbook next time", flush=True)
            return
        import openstack

        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        with openstack.connect(baremetal_api_version="1.112") as connection:
            reconcile_sso(connection.baremetal, fingerprint, discovery_url)


if __name__ == "__main__":
    main()
