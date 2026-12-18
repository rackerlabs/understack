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
- `bmc-tenant-user-master` Secret: Enables iDRAC tenant accounts. See [BMC tenant user master key](#bmc-tenant-user-master-key).

## BMC tenant user master key

The Ironic conductor derives each project's iDRAC tenant username from the
project ID and its password from a site master key and the project ID. The
`bmc-tenant-user-master` Secret supplies that key. It is optional: sites without
it run with `[drac]tenant_master_key_file` unset, which disables automatic tenant
cleanup. Explicit `configure_tenant_user` calls require the key; explicit
`remove_tenant_users` calls can run without it.

The Secret in the `openstack` namespace needs both keys:

| Key | Contents | Used by |
| --- | --- | --- |
| `key` | The master key. It is read literally, including any trailing newline. | Mounted at `/etc/ironic/tenant-master/key` on the conductor. |
| `tenant-user.conf` | An oslo.config snippet that points Ironic at `key`, shown below. | Projected into the conductor's Ironic configuration. |

```ini title="tenant-user.conf"
[drac]
tenant_master_key_file = /etc/ironic/tenant-master/key
```

`tenant-user.conf` must set `tenant_master_key_file` to
`/etc/ironic/tenant-master/key`, the path where the conductor mounts `key`. If
the master key value is empty, leave `tenant-user.conf` empty too, so the option
stays unset and cleaning does not fail.

The `tenant-user-password` workflow in the `argo-events` namespace prints a
project's tenant credentials. It needs its own `bmc-tenant-user-master` Secret in
that namespace. That Secret only needs `key`, and the value must match the
`openstack` Secret byte for byte. A different key derives different passwords
from the ones the conductor programmed. To rotate the key, update it in both
namespaces and rerun `bmc-configure-tenant-user` on affected nodes after the new
key is available to the conductor. Updating the Secrets changes the derived
passwords but does not update existing BMC accounts; until the runbook runs,
the password workflow returns passwords that do not match those accounts.

## Notes

- This service is rendered by `application-openstack-helm.yaml`, which also reads the shared site-level `secret-openstack.yaml` and optional `images-openstack.yaml` files before it reads `ironic/values.yaml`.
