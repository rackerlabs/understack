---
charts:
- ironic
kustomize_paths:
- components/ironic/
argocd_extra:
- The shared site-level `secret-openstack.yaml` and optional `images-openstack.yaml`
  files are loaded before the service-specific values file.
deploy_overrides:
  helm:
    mode: values
  kustomize:
    mode: second_source
---

# ironic

Ironic control-plane overlays for provisioning services and site networking.

## Deployment Scope

- Cluster scope: site
- Values key: `site.ironic`
- ArgoCD Application template: `charts/argocd-understack/templates/application-openstack-helm.yaml`

## How ArgoCD Builds It

{{ component_argocd_builds() }}

## How to Enable

Enable this component under the scope that matches your deployment model:

```yaml title="$CLUSTER_NAME/deploy.yaml"
site:
  ironic:
    enabled: true
```

## Deployment Repo Content

{{ secrets_disclaimer }}

Required or commonly required items:

- `values.yaml`: Provide the service values consumed by the base Ironic manifests.
- `ironic-db-password` Secret: Provide `username` and `password` for the Ironic database user.
- `ironic-rabbitmq-password` Secret: Provide `username` and `password` for the Ironic messaging user.
- `dnsmasq ConfigMap`: Provide the provisioning-network settings that dnsmasq needs, typically including DNS and NTP servers, ingress addresses, interface names, DHCP ranges, routes, MTU values, and any per-network tags.
- `LoadBalancer Service manifests`: Create the Services needed to expose the Ironic API, dnsmasq endpoint, and any graphical console endpoints required by your environment.

Optional additions:

- `Additional network or console Services`: Add more Services if your hardware workflow needs extra listener addresses or per-rack console endpoints.

## Notes

- This service is rendered by `application-openstack-helm.yaml`, which also reads the shared site-level `secret-openstack.yaml` and optional `images-openstack.yaml` files before it reads `ironic/values.yaml`.

## Automatic BMC SSO Certificate Refresh

On sites with `ironic-bmc-sso-oidc-ini`, the `ironic-oidc-cert-refresh`
CronJob checks Dex hourly, at minute zero. It uses normal TLS and hostname
verification and publishes the root CA from the verified certificate chain.
The existing `ironic-oidc-https-cert` ConfigMap and `dex-server.pem` key hold
that root CA. Dex still serves its intermediate in the handshake, so the iDRAC
can build the path to the root. The root does not change when the CA picks a
different intermediate, so a routine leaf renewal never updates the ConfigMap
or reconfigures nodes.

When the root CA changes, the job updates the ConfigMap and stamps it with a
`understack.rackspace.com/ca-updated-at` annotation. The conductor init
container stamps it the same way. Before reconciling, the job waits until five
minutes have passed since that stamp, so the mounted file reaches the
conductors. It then runs `bmc-sso-dex` on eligible idle iDRACs whose recorded
CA or discovery URL differs. Pending nodes are checked on every run even when
the CA is unchanged. The job uses the existing `ironic-keystone-user`
credentials and requires only ConfigMap permissions in Kubernetes, with no
`pods/exec` access.

Deploy the Ironic image with driver-owned fingerprint tracking and the
`bmc-sso-dex` runbook before enabling reconciliation. The runbook must disable
the ramdisk and configure DNS, NTP, then `set_oidc_config` on slot 9 directly,
without `clear_oidc_config`. The job rejects runbooks containing a clear step.
After successful registration, the driver records the certificate fingerprint
and discovery URL in `driver_internal_info.oidc_sso_record`, keyed by slot. A
failed, timed-out or aborted registration is recorded in
`driver_internal_info.oidc_sso_failure` with the attempt count and time. The
job only reads these records; it never writes a completion marker.

The runbook's traits and the `idrac-redfish` management interface select the
nodes. Active nodes use servicing; manageable nodes use manual cleaning.
Available, maintenance and busy nodes are deferred. At most five nodes are
started per run; nodes skipped on re-check do not count toward the limit.

### Failures and retries

A failing node does not fail its neighbors. Each run makes one attempt:
the Job uses `restartPolicy: Never` and `backoffLimit: 0`. The Job still exits
non-zero when a node failed, so the failed Job is visible. A node that fails
with the same certificate and URL is skipped for one hour after its first
failure, then two, four and so on, up to 24 hours. A new CA starts the count
again. Nodes that never failed run first. A node left in a failure state is
not touched until an operator returns it to `active` or `manageable`; the
backoff still applies afterwards. A node that is still running when the job
stops waiting (30 minutes) is not counted as a failure and is rechecked once it
is idle.

If a node finishes the runbook but the driver recorded neither a success nor a
failure for the slot, the conductor image lacks record support. The job stops
the run at that node and exits non-zero, so a missing driver change costs one
node per run instead of every eligible node. If the recorded fingerprint differs
from the expected one, the conductors probably still hold the previous CA file;
the node counts as a failure and the next run checks again.

A CA change can still interrupt SSO until reconciliation completes. After the
five-minute propagation wait, nodes update in batches of up to five per hourly
run, plus runbook execution time. The record shows what the driver registered,
not that browser login works or that the iDRAC has not been reset.

The CronJob and the `bmc-sso-cert-init` container use
`ghcr.io/rackerlabs/understack/ironic:2026.2` with `imagePullPolicy: Always`.
They need only Python 3.14, `kubectl` and OpenStackSDK; the driver runs in the
conductors, so the conductor image from `images-openstack.yaml` is what must
include the record support.
