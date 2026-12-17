import hashlib
import importlib.util
import json
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "refresh", Path(__file__).resolve().parents[1] / "refresh-oidc-cert.py"
)
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


URL = "https://dex.example/discovery"


def recorded(fingerprint="current", url=URL, slot="9"):
    return {
        "oidc_sso_record": {
            slot: {"certificate_sha256": fingerprint, "discovery_url": url}
        }
    }


def failure(attempts, at, fingerprint="current", url=URL, slot="9"):
    return {
        "oidc_sso_failure": {
            slot: {
                "certificate_sha256": fingerprint,
                "discovery_url": url,
                "attempts": attempts,
                "last_failure": at,
            }
        }
    }


def node(identifier="node-1", **kwargs):
    data = dict(
        id=identifier,
        management_interface="idrac-redfish",
        traits=["DELL"],
        driver_internal_info={},
        provision_state="active",
        is_maintenance=False,
        reservation=None,
        target_provision_state=None,
        target_power_state=None,
        last_error=None,
    )
    data.update(kwargs)
    return SimpleNamespace(**data)


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.api = mock.Mock()
        self.runbook = {
            "uuid": "runbook-1",
            "disable_ramdisk": True,
            "traits": ["DELL"],
            "steps": [
                {
                    "interface": "management",
                    "step": "set_oidc_config",
                    "args": {"provider_index": 9},
                    "order": 4,
                },
            ],
        }
        self.api.get.return_value.json.return_value = self.runbook
        self.addCleanup(mock.patch.stopall)

    def reconcile(self):
        refresh.reconcile_sso(self.api, "current", URL)

    def serve(self, *nodes, after=None):
        """Nodes listed first; get_node returns them, then `after` if given."""
        self.api.nodes.return_value = list(nodes)
        self.api.get_node.side_effect = lambda key: (after or {}).get(
            key, next(n for n in nodes if n.id == key)
        )

    def test_runs_in_existing_state_and_checks_driver_record(self):
        for state, action in [("active", "service"), ("manageable", "clean")]:
            with self.subTest(state=state):
                self.api.reset_mock()
                before = node(provision_state=state)
                after = node(provision_state=state, driver_internal_info=recorded())
                self.serve(before, after={"node-1": after})
                self.reconcile()
                self.api.put.assert_called_once_with(
                    "/nodes/node-1/states/provision",
                    json={"target": action, "runbook": "runbook-1"},
                    raise_exc=True,
                )
                self.api.wait_for_nodes_provision_state.assert_called_once_with(
                    ["node-1"], state, timeout=refresh.NODE_TIMEOUT
                )

    def test_job_never_writes_a_marker(self):
        before = node()
        self.serve(before, after={"node-1": node(driver_internal_info=recorded())})
        self.reconcile()
        self.api.patch.assert_not_called()

    def test_api_errors_are_raised_not_swallowed(self):
        self.serve(node(), after={"node-1": node(driver_internal_info=recorded())})
        self.reconcile()
        self.assertTrue(self.api.get.call_args.kwargs["raise_exc"])
        self.assertTrue(self.api.put.call_args.kwargs["raise_exc"])

    def test_api_error_on_provision_request_is_reported(self):
        self.serve(node())
        self.api.put.side_effect = RuntimeError("409 conflict")
        with self.assertRaisesRegex(RuntimeError, "node-1"):
            self.reconcile()
        self.api.wait_for_nodes_provision_state.assert_not_called()

    def test_wait_timeout_is_not_a_failure(self):
        self.serve(node())
        self.api.wait_for_nodes_provision_state.side_effect = (
            refresh.os_exceptions.ResourceTimeout("slow")
        )
        self.reconcile()
        self.api.get_node.assert_called_once_with("node-1")

    def test_missing_slot_record_stops_the_run(self):
        nodes = [node(f"n{i}") for i in range(3)]
        self.serve(*nodes)
        with self.assertRaises(refresh.DriverRecordMissing):
            self.reconcile()
        self.assertEqual(1, self.api.put.call_count)

    def test_stale_ca_file_mismatch_does_not_stop_the_run(self):
        stale = {"oidc_sso_record": {"9": {"certificate_sha256": "old"}}}
        first, second = node("n1"), node("n2")
        self.serve(
            first,
            second,
            after={
                "n1": node("n1", driver_internal_info=stale),
                "n2": node("n2", driver_internal_info=recorded()),
            },
        )
        with self.assertRaisesRegex(RuntimeError, "n1|n2"):
            self.reconcile()
        self.assertEqual(2, self.api.put.call_count)

    def test_nodes_backing_off_are_skipped(self):
        for attempts, age, expected in [
            (1, 3000, 0),
            (1, 3700, 1),
            (3, 3 * 3600, 0),
            (3, 5 * 3600, 1),
            (20, 25 * 3600, 1),
            (20, 23 * 3600, 0),
        ]:
            with self.subTest(attempts=attempts, age=age):
                self.api.reset_mock()
                failed = node(driver_internal_info=failure(attempts, 10_000 - age))
                self.serve(
                    failed,
                    after={"node-1": node(driver_internal_info=recorded())},
                )
                refresh.reconcile_sso(self.api, "current", URL, now=10_000)
                self.assertEqual(expected, self.api.put.call_count)

    def test_failure_with_another_certificate_does_not_back_off(self):
        old = node(driver_internal_info=failure(5, 9_999, fingerprint="older"))
        self.serve(old, after={"node-1": node(driver_internal_info=recorded())})
        refresh.reconcile_sso(self.api, "current", URL, now=10_000)
        self.api.put.assert_called_once()

    def test_never_failed_nodes_run_before_failed_ones(self):
        failed = node("failed", driver_internal_info=failure(1, 1))
        fresh = [node(f"n{i}") for i in range(refresh.MAX_NODES_PER_RUN)]
        self.serve(
            failed,
            *fresh,
            after={n.id: node(n.id, driver_internal_info=recorded()) for n in fresh},
        )
        refresh.reconcile_sso(self.api, "current", URL, now=10**9)
        started = [c.args[0] for c in self.api.put.call_args_list]
        self.assertNotIn("/nodes/failed/states/provision", started)

    def test_skipped_rechecks_do_not_use_the_cap(self):
        busy = [node(f"b{i}") for i in range(refresh.MAX_NODES_PER_RUN)]
        ready = [node(f"r{i}") for i in range(refresh.MAX_NODES_PER_RUN)]
        self.serve(
            *busy,
            *ready,
            after={
                **{b.id: node(b.id, reservation="c") for b in busy},
                **{r.id: node(r.id, driver_internal_info=recorded()) for r in ready},
            },
        )
        self.reconcile()
        self.assertEqual(refresh.MAX_NODES_PER_RUN, self.api.put.call_count)

    def test_recorded_nodes_and_non_targets_are_skipped(self):
        self.serve(
            node(driver_internal_info=recorded()),
            node(management_interface="redfish"),
            node(traits=["OTHER"]),
        )
        self.reconcile()
        self.api.put.assert_not_called()

    def test_record_must_match_certificate_url_and_slot(self):
        for info in [
            recorded("old"),
            recorded(url="https://other.example/discovery"),
            recorded(slot="2"),
            {},
        ]:
            with self.subTest(info=info):
                self.api.reset_mock()
                current = node(driver_internal_info=info)
                self.serve(
                    current,
                    after={"node-1": node(driver_internal_info=recorded())},
                )
                self.reconcile()
                self.api.put.assert_called_once()

    def test_deferred_nodes_are_not_modified(self):
        for values in [
            {"provision_state": state}
            for state in (
                "available",
                "clean wait",
                "servicing",
                "service failed",
                "clean failed",
            )
        ] + [
            {"is_maintenance": True},
            {"reservation": "conductor-1"},
            {"target_provision_state": "active"},
            {"target_power_state": "power on"},
        ]:
            with self.subTest(values=values):
                self.serve(node(**values))
                self.reconcile()
                self.api.put.assert_not_called()

    def test_node_becoming_busy_is_deferred(self):
        self.serve(node(), after={"node-1": node(reservation="conductor-1")})
        self.reconcile()
        self.api.put.assert_not_called()

    def test_failure_does_not_block_other_nodes(self):
        failing, working = node("failed"), node("success")
        self.serve(
            failing,
            working,
            after={"success": node("success", driver_internal_info=recorded())},
        )
        self.api.wait_for_nodes_provision_state.side_effect = [TimeoutError(), None]
        with self.assertRaisesRegex(RuntimeError, "failed"):
            self.reconcile()
        self.assertEqual(2, self.api.put.call_count)

    def test_registration_failure_fails_the_job(self):
        self.serve(node(), after={"node-1": node(last_error="registration failed")})
        with self.assertRaises(RuntimeError):
            self.reconcile()

    def test_missing_driver_record_after_run_fails_the_job(self):
        self.serve(node())
        with self.assertRaisesRegex(RuntimeError, "node-1"):
            self.reconcile()

    def test_nodes_per_run_are_capped(self):
        nodes = [node(f"n{i}") for i in range(refresh.MAX_NODES_PER_RUN + 3)]
        self.serve(
            *nodes,
            after={n.id: node(n.id, driver_internal_info=recorded()) for n in nodes},
        )
        self.reconcile()
        self.assertEqual(refresh.MAX_NODES_PER_RUN, self.api.put.call_count)

    def test_unsafe_runbook_is_rejected(self):
        for change in [
            {"disable_ramdisk": False},
            {"steps": []},
            {
                "steps": [
                    {"interface": "management", "step": "clear_oidc_config"},
                    *self.runbook["steps"],
                ]
            },
        ]:
            with self.subTest(change=change):
                self.api.get.return_value.json.return_value = self.runbook | change
                with self.assertRaises(ValueError):
                    self.reconcile()
                self.api.put.assert_not_called()


class MainTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        config = root / "oidc.conf"
        config.write_text(
            "[drac]\noidc_discovery_url=https://dex.example/discovery\n"
            "oidc_https_certificate_file=/cert.pem\n"
        )
        namespace = root / "namespace"
        namespace.write_text("openstack")
        mock.patch.object(refresh, "CONF", config).start()
        mock.patch.object(refresh, "NAMESPACE_FILE", namespace).start()
        mock.patch.object(refresh.socket, "create_connection").start()
        context = mock.patch.object(refresh.ssl, "create_default_context").start()
        self.tls = context.return_value.wrap_socket.return_value.__enter__.return_value
        self.tls.get_verified_chain.return_value = [b"leaf", b"issuer", b"root"]
        mock.patch.object(
            refresh.ssl, "DER_cert_to_PEM_cert", return_value="pem"
        ).start()
        mock.patch.object(
            refresh.ssl, "PEM_cert_to_DER_cert", return_value=b"der"
        ).start()
        self.kubectl = mock.patch.object(refresh, "kubectl").start()
        self.kubectl.return_value = json.dumps({"data": {"dex-server.pem": "old"}})
        self.reconcile = mock.patch.object(refresh, "reconcile_sso").start()
        self.openstack = mock.patch.object(refresh, "openstack").start()
        self.sleep = mock.patch.object(refresh.time, "sleep").start()
        self.addCleanup(mock.patch.stopall)

    def run_main(self, *args):
        with mock.patch("sys.argv", ["refresh-oidc-cert.py", *args]):
            refresh.main()

    def test_startup_fetches_certificate_without_rollout(self):
        self.run_main()
        self.assertEqual(2, self.kubectl.call_count)
        self.reconcile.assert_not_called()
        self.openstack.connect.assert_not_called()

    def configmap(self, age=None):
        metadata = {}
        if age is not None:
            stamp = str(int(refresh.time.time()) - age)
            metadata = {"annotations": {refresh.CA_UPDATED_AT: stamp}}
        return json.dumps({"metadata": metadata, "data": {"dex-server.pem": "pem"}})

    def test_unchanged_certificate_still_retries_pending_nodes(self):
        self.kubectl.return_value = self.configmap()
        self.run_main("--runbook")
        self.kubectl.assert_called_once()
        self.sleep.assert_not_called()
        self.reconcile.assert_called_once_with(
            self.openstack.connect.return_value.__enter__.return_value.baremetal,
            hashlib.sha256(b"der").hexdigest(),
            "https://dex.example/discovery",
        )

    def test_changed_certificate_waits_for_propagation_then_reconciles(self):
        events = []
        self.kubectl.side_effect = lambda *a, **kw: (
            events.append(a[1]) or ("" if a[1] == "get" else "applied")
        )
        self.sleep.side_effect = lambda seconds: events.append("sleep")
        self.reconcile.side_effect = lambda *a: events.append("reconcile")
        self.run_main("--runbook")
        self.assertEqual(["get", "apply", "sleep", "reconcile"], events)
        self.assertGreater(self.sleep.call_args.args[0], 0)

    def test_certificate_written_by_the_init_container_still_waits(self):
        self.kubectl.return_value = self.configmap(age=60)
        self.run_main("--runbook")
        self.kubectl.assert_called_once()
        waited = self.sleep.call_args.args[0]
        self.assertTrue(0 < waited <= refresh.PROPAGATION_SECONDS - 59)
        self.reconcile.assert_called_once()

    def test_old_enough_certificate_does_not_wait(self):
        self.kubectl.return_value = self.configmap(age=refresh.PROPAGATION_SECONDS + 5)
        self.run_main("--runbook")
        self.sleep.assert_not_called()
        self.reconcile.assert_called_once()

    def test_init_container_never_waits_or_reconciles(self):
        self.run_main()
        self.sleep.assert_not_called()
        self.reconcile.assert_not_called()

    def test_published_configmap_is_stamped(self):
        self.run_main()
        payload = json.loads(self.kubectl.call_args.kwargs["input"])
        stamp = payload["metadata"]["annotations"][refresh.CA_UPDATED_AT]
        self.assertAlmostEqual(int(stamp), refresh.time.time(), delta=5)

    def test_configmap_failure_prevents_rollout(self):
        self.kubectl.side_effect = subprocess.CalledProcessError(1, "kubectl")
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_main("--runbook")
        self.reconcile.assert_not_called()

    def test_tls_failure_does_not_publish_or_roll_out(self):
        refresh.ssl.create_default_context.side_effect = ssl.SSLError("untrusted")
        with self.assertRaises(ssl.SSLError):
            self.run_main("--runbook")
        self.kubectl.assert_not_called()
        self.reconcile.assert_not_called()

    def test_verified_root_is_published(self):
        self.run_main()
        refresh.ssl.DER_cert_to_PEM_cert.assert_called_once_with(b"root")
        payload = json.loads(self.kubectl.call_args.kwargs["input"])
        self.assertEqual("pem", payload["data"]["dex-server.pem"])

    def test_missing_ca_does_not_publish_or_reconcile(self):
        for chain in ([], [b"leaf"]):
            self.tls.get_verified_chain.return_value = chain
            with self.assertRaisesRegex(ValueError, "no CA certificate"):
                self.run_main("--runbook")
        self.kubectl.assert_not_called()
        self.reconcile.assert_not_called()

    def test_invalid_url_does_not_connect(self):
        refresh.CONF.write_text("[drac]\noidc_discovery_url=http://dex.example\n")
        with self.assertRaises(ValueError):
            self.run_main("--runbook")
        refresh.ssl.create_default_context.assert_not_called()
        self.kubectl.assert_not_called()

    def test_site_without_sso_is_noop(self):
        refresh.CONF.write_text("")
        self.run_main("--runbook")
        self.kubectl.assert_not_called()
        self.reconcile.assert_not_called()


class VerifiedChainTest(unittest.TestCase):
    """Exercise real TLS verification and CA selection across leaf renewal."""

    def test_real_leaf_rotation_keeps_same_ca(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def openssl(*args):
                subprocess.run(
                    ["openssl", *args],
                    cwd=root,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )

            openssl(
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout",
                "ca.key",
                "-out",
                "ca.pem",
                "-days",
                "1",
                "-subj",
                "/CN=Test CA",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign",
            )
            (root / "extensions").write_text(
                "subjectAltName=DNS:localhost\nbasicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                "authorityKeyIdentifier=keyid,issuer\nsubjectKeyIdentifier=hash\n"
            )
            config = root / "oidc.conf"
            namespace = root / "namespace"
            namespace.write_text("openstack")
            ca = (root / "ca.pem").read_text()
            client = ssl.create_default_context(cafile=str(root / "ca.pem"))
            current = ""
            for index in (1, 2):
                openssl(
                    "req",
                    "-new",
                    "-newkey",
                    "ec",
                    "-pkeyopt",
                    "ec_paramgen_curve:prime256v1",
                    "-nodes",
                    "-keyout",
                    "leaf.key",
                    "-out",
                    "leaf.csr",
                    "-subj",
                    "/CN=localhost",
                )
                openssl(
                    "x509",
                    "-req",
                    "-in",
                    "leaf.csr",
                    "-CA",
                    "ca.pem",
                    "-CAkey",
                    "ca.key",
                    "-set_serial",
                    str(index),
                    "-out",
                    "leaf.pem",
                    "-days",
                    "1",
                    "-extfile",
                    "extensions",
                )
                server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                server.load_cert_chain(root / "leaf.pem", root / "leaf.key")
                with socket.socket() as listener:
                    listener.bind(("127.0.0.1", 0))
                    listener.listen()
                    listener.settimeout(5)
                    errors = []

                    def serve():
                        try:
                            with listener.accept()[0] as connection:
                                with server.wrap_socket(connection, server_side=True):
                                    pass
                        except Exception as exc:
                            errors.append(exc)

                    worker = threading.Thread(target=serve)
                    worker.start()
                    config.write_text(
                        f"[drac]\noidc_discovery_url=https://localhost:{listener.getsockname()[1]}/discovery\n"
                    )
                    with (
                        mock.patch("sys.argv", ["refresh-oidc-cert.py"]),
                        mock.patch.object(refresh, "CONF", config),
                        mock.patch.object(refresh, "NAMESPACE_FILE", namespace),
                        mock.patch.object(
                            refresh.ssl, "create_default_context", return_value=client
                        ),
                        mock.patch.object(refresh.subprocess, "run") as run,
                    ):
                        run.return_value.stdout = current
                        try:
                            refresh.main()
                        finally:
                            worker.join(timeout=6)
                        self.assertFalse(worker.is_alive())
                        self.assertEqual([], errors)
                        if index == 1:
                            published = json.loads(run.call_args.kwargs["input"])
                            self.assertEqual(ca, published["data"]["dex-server.pem"])
                            current = json.dumps(published)
                        else:
                            self.assertEqual(1, run.call_count)

    def test_intermediate_change_keeps_published_root(self):
        """Renewals via a different intermediate must not change the CA."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def openssl(*args):
                subprocess.run(
                    ["openssl", *args],
                    cwd=root,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )

            ca_ext = (
                "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n"
                "authorityKeyIdentifier=keyid,issuer\nsubjectKeyIdentifier=hash\n"
            )
            (root / "ca.ext").write_text(ca_ext)
            (root / "leaf.ext").write_text(
                "subjectAltName=DNS:localhost\nbasicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                "authorityKeyIdentifier=keyid,issuer\nsubjectKeyIdentifier=hash\n"
            )

            def key_and_csr(name):
                openssl(
                    "req", "-new", "-newkey", "ec", "-pkeyopt",
                    "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", f"{name}.key", "-out", f"{name}.csr",
                    "-subj", f"/CN={name}",
                )  # fmt: skip

            def sign(name, issuer, ext, serial):
                openssl(
                    "x509", "-req", "-in", f"{name}.csr", "-CA", f"{issuer}.pem",
                    "-CAkey", f"{issuer}.key", "-set_serial", str(serial),
                    "-out", f"{name}.pem", "-days", "1", "-extfile", ext,
                )  # fmt: skip

            openssl(
                "req", "-x509", "-newkey", "ec", "-pkeyopt",
                "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "root.key",
                "-out", "root.pem", "-days", "1", "-subj", "/CN=root",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign",
            )  # fmt: skip
            for name, serial in (("inter1", 10), ("inter2", 11)):
                key_and_csr(name)
                sign(name, "root", "ca.ext", serial)
            root_pem = (root / "root.pem").read_text()
            client = ssl.create_default_context(cafile=str(root / "root.pem"))
            config = root / "oidc.conf"
            namespace = root / "namespace"
            namespace.write_text("openstack")
            published = []
            for index, inter in enumerate(("inter1", "inter2"), start=1):
                key_and_csr(f"leaf{index}")
                sign(f"leaf{index}", inter, "leaf.ext", 20 + index)
                (root / "chain.pem").write_text(
                    (root / f"leaf{index}.pem").read_text()
                    + (root / f"{inter}.pem").read_text()
                )
                server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                server.load_cert_chain(root / "chain.pem", root / f"leaf{index}.key")
                with socket.socket() as listener:
                    listener.bind(("127.0.0.1", 0))
                    listener.listen()
                    listener.settimeout(5)

                    def serve():
                        try:
                            with listener.accept()[0] as connection:
                                with server.wrap_socket(connection, server_side=True):
                                    pass
                        except Exception:
                            pass

                    worker = threading.Thread(target=serve)
                    worker.start()
                    port = listener.getsockname()[1]
                    config.write_text(
                        f"[drac]\noidc_discovery_url=https://localhost:{port}/d\n"
                    )
                    with (
                        mock.patch("sys.argv", ["refresh-oidc-cert.py"]),
                        mock.patch.object(refresh, "CONF", config),
                        mock.patch.object(refresh, "NAMESPACE_FILE", namespace),
                        mock.patch.object(
                            refresh.ssl, "create_default_context", return_value=client
                        ),
                        mock.patch.object(refresh.subprocess, "run") as run,
                    ):
                        run.return_value.stdout = ""
                        try:
                            refresh.main()
                        finally:
                            worker.join(timeout=6)
                        payload = json.loads(run.call_args.kwargs["input"])
                        published.append(payload["data"]["dex-server.pem"])
            self.assertEqual([root_pem, root_pem], published)


if __name__ == "__main__":
    unittest.main()
