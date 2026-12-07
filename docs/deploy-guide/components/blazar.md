---
charts:
- blazar
kustomize_paths:
- components/blazar/
argocd_extra:
- The shared site-level `secret-openstack.yaml` and optional `images-openstack.yaml`
  files are loaded before the service-specific values file.
deploy_overrides:
  helm:
    mode: values
  kustomize:
    mode: second_source
---

# blazar

OpenStack Reservation service (leases for hosts, instances, flavors and floating IPs).

## Deployment Scope

- Cluster scope: site
- Values key: `site.blazar`
- ArgoCD Application template: `charts/argocd-understack/templates/application-openstack-helm.yaml`

## How to Enable

Set this component to enabled in your deployment values file:

```yaml title="$CLUSTER_NAME/deploy.yaml"
site:
  blazar:
    enabled: true
```

## How ArgoCD Builds It

{{ component_argocd_builds() }}

## Deployment Repo Content

{{ secrets_disclaimer }}

Required or commonly required items:

- `values.yaml`: Provide the Blazar-specific chart or manifest values.
- `blazar-db-password` Secret: Provide `username` and `password` for the Blazar database user.
- `blazar-rabbitmq-password` Secret: Provide `username` and `password` for the messaging user Blazar should use.

- `blazar-keystone-conf` Secret: Provide a `blazar-keystone.conf` key with the credentials of the Blazar Keystone service user. Blazar's own Keystone and Nova clients do not read `[keystone_authtoken]`, so this is separate from the `blazar-ks-etc` Secret. It is projected into `/etc/blazar/blazar.conf.d/` of the API and manager pods. An `ExternalSecret` that extracts the Password Safe credential of the service user can render it:

    ```ini
    [DEFAULT]
    os_admin_username = <username>
    os_admin_password = <password>
    [physical_host_plugin]
    blazar_username = <username>
    blazar_password = <password>
    ```

- `blazar-rabbitmq-conf` Secret: Provide a `blazar-rabbitmq.conf` key with the `transport_url` for the `[DEFAULT]` and `[oslo_messaging_notifications]` sections, built from the same Password Safe credential as `blazar-rabbitmq-password`. It is projected into `/etc/blazar/blazar.conf.d/` of the API and manager pods, so no RabbitMQ password is needed in `secret-openstack.yaml`:

    ```ini
    [DEFAULT]
    transport_url = rabbit://<username>:<password>@rabbitmq-server-0.rabbitmq-nodes.openstack.svc.cluster.local:5672,<username>:<password>@rabbitmq-server-1.rabbitmq-nodes.openstack.svc.cluster.local:5672,<username>:<password>@rabbitmq-server-2.rabbitmq-nodes.openstack.svc.cluster.local:5672/blazar
    [oslo_messaging_notifications]
    transport_url = <same value>
    ```

The database password is not needed in the Helm values either: the chart projects the MariaDB operator's `blazar-db-conn` Secret, which is built from `blazar-db-password`. The shared `secret-openstack.yaml` only needs the `blazar.<dns zone>` endpoint.

Set `conf.blazar.DEFAULT.os_region_name` in `blazar/values.yaml` to the region name, the chart default is `RegionOne`.

Optional additions:

- `blazar-tls-public` Secret: Provide `tls.crt` and `tls.key` when the public endpoint is exposed with TLS.
- `Extra manifests`: Add provider-network, certificate, or post-deploy supporting resources if the base component is not sufficient.

## Notes

- Container image: `containers/blazar/` currently re-publishes the upstream `quay.io/airshipit/blazar` image.
- The Horizon image includes `blazar-dashboard`, and the `openstack-client` image includes `python-blazarclient` for the `openstack reservation` commands.
- Host reservation moves Nova hypervisors in and out of a `freepool` host aggregate and relies on the `BlazarFilter` Nova scheduler filter (from `blazar-nova`), which Understack's Nova image and scheduler config do not include yet.
- This service is rendered by `application-openstack-helm.yaml`, which also reads the shared site-level `secret-openstack.yaml` and optional `images-openstack.yaml` files before it reads `blazar/values.yaml`.
