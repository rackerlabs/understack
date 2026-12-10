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
verification and selects the leaf's immediate issuer from the verified certificate chain.
The existing `ironic-oidc-https-cert` ConfigMap and `dex-server.pem` key hold
that issuing CA. A leaf renewal under the same CA does not update the ConfigMap
or reconfigure nodes whose driver record already matches.

When the issuing CA changes, the job updates the ConfigMap and defers runbooks
until the next hourly run to allow the mounted file to reach conductors. It then
runs `bmc-sso-dex` on eligible idle iDRACs whose recorded CA or discovery URL differs.
Pending nodes are checked on every run even when the CA is unchanged. The job
uses the existing `ironic-keystone-user` credentials and requires only ConfigMap
permissions in Kubernetes, with no `pods/exec` access.

Deploy the Ironic image with driver-owned fingerprint tracking and the
`bmc-sso-dex` runbook before enabling reconciliation. The runbook must disable
the ramdisk and configure DNS, NTP, then `set_oidc_config` on slot 9 directly,
without `clear_oidc_config`. The job rejects runbooks containing a clear step.
After successful registration, the driver records the certificate fingerprint
and discovery URL in `driver_internal_info.oidc_sso_record`, keyed by slot. The
job only reads this record; it never writes a completion marker.

The runbook's traits and the `idrac-redfish` management interface select the
nodes. Active nodes use servicing; manageable nodes use manual cleaning.
Available, maintenance and busy nodes are deferred, and at most five nodes are
handled per run. Failure states require manual recovery; the job retries a
pending node once it is eligible again, without changing its state itself.

An issuing CA change can still interrupt SSO until reconciliation completes.
With successful hourly runs and file propagation, the first node updates begin
about one to two hours after the CA changes, plus runbook execution time.
Each additional batch of up to five nodes waits another hourly run.
The file propagation delay is not checked through conductor exec; a stale
file results in a nonmatching driver record and remains pending. A registration
failure can require manual recovery. The record shows what the driver
registered, not that browser login works or that the iDRAC has not been reset.
