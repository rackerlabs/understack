---
charts:
- components/understack-diagnostics
deploy_overrides:
  helm:
    mode: values_files
    paths:
    - understack-diagnostics/values.yaml
  kustomize:
    mode: second_source
---
# diagnostics

Receives diagnostic files that BMCs upload through Envoy and lets NodeDash read
them back. Each kind of file has its own top-level directory, named in the URL.
Dell SupportAssist collections use `supportassist`. A new kind needs no chart
change: the client uploads under a new name.

```text
iDRAC --HTTPS PUT /diagnostics/<kind>/<node-uuid>/<file>--> gateway :443
        --> Service diagnostics :8080 --> /data/<kind>/<node-uuid>/<file>

NodeDash --GET https://diagnostics.<site>/archives/<kind>/<node-uuid>/ (basic auth)
        --> Service diagnostics :8081 --> /data/<kind>/<node-uuid>/
```

## Deployment Scope

- Cluster scope: site
- Values key: `site.understack_diagnostics`
- ArgoCD Application template: `charts/argocd-understack/templates/application-diagnostics.yaml`

## How to Enable

Set this component to enabled in your deployment values file:

```yaml title="$CLUSTER_NAME/deploy.yaml"
site:
  understack_diagnostics:
    enabled: true
```

## How ArgoCD Builds It

{{ component_argocd_builds() }}

## Deployment Repo Content

{{ secrets_disclaimer }}

Set these up for each site:

1. **Reader password.** In `$CLUSTER_NAME/understack-diagnostics/`, create
   the Secret `diagnostics-download-auth` with one key, `htpasswd`, holding
   an NGINX password file. The pod does not start without it.
2. **Upload route.** In `$CLUSTER_NAME/envoy-configs/`, add an HTTPRoute on
   the diagnostics HTTPS listener that sends `PUT /diagnostics/` to Service
   `diagnostics` port `8080`. TLS terminates at Envoy. Allow long requests
   (15 minutes). Add the upload SecurityPolicy below before exposing this route.

    ```yaml
    apiVersion: gateway.networking.k8s.io/v1
    kind: HTTPRoute
    metadata:
      name: diagnostics-upload
      namespace: understack-diagnostics
    spec:
      parentRefs:
        - name: external-gateway
          namespace: envoy-gateway
          sectionName: diagnostics
      hostnames:
        - diagnostics.<site>.undercloud.rackspace.net
      rules:
        - matches:
            - path: {type: PathPrefix, value: /diagnostics/}
              method: PUT
          backendRefs:
            - {name: diagnostics, port: 8080}
          timeouts: {request: 15m, backendRequest: 15m}
    ```

3. **Diagnostics hostname.** In `$CLUSTER_NAME/envoy-configs/values.yaml`,
   add an `fqdn` entry that creates the HTTPS listener and publishes Service
   `diagnostics` port `8081` for reads. The more specific PUT route above
   sends uploads to port `8080` on the same hostname.

    ```yaml
    - fqdn: diagnostics.<site>.undercloud.rackspace.net
      namespace: understack-diagnostics
      service:
        name: diagnostics
        port: 8081
    ```

4. **Ironic share URL (SupportAssist).** In `$CLUSTER_NAME/ironic/values.yaml`,
   set `conf.ironic.drac.support_assist_share_url` to
   `https://diagnostics.<site>.undercloud.rackspace.net/diagnostics/supportassist/{node_uuid}/`.
   Use the diagnostics certificate hostname. Each iDRAC must resolve that
   hostname and reach the gateway on TCP 443.
5. **NodeDash (SupportAssist).** Set `SUPPORT_ASSIST_ARCHIVE_URL` to
   `https://diagnostics.<site>.undercloud.rackspace.net/archives/supportassist/`
   and give NodeDash the reader username and password.

Optional: `$CLUSTER_NAME/understack-diagnostics/values.yaml` with
`storageClassName` (default `openebs-lvm`) and `storageSize` (default `40Gi`).

### Restrict uploads to BMC networks

Uploads have no credentials. Do not expose the upload route to untrusted
networks without a SecurityPolicy. The pod NetworkPolicy only restricts traffic
to the gateway namespace; it cannot distinguish clients behind that gateway.

Keep `securitypolicy-diagnostics-upload.yaml` beside the upload HTTPRoute in
`$CLUSTER_NAME/envoy-configs/`, and include both files in its
`kustomization.yaml`. Replace the example CIDRs with the site's BMC/OOB source
networks from IPAM before deploying:

```yaml
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: SecurityPolicy
metadata:
  name: diagnostics-upload
  namespace: understack-diagnostics
spec:
  targetRefs:
    - group: gateway.networking.k8s.io
      kind: HTTPRoute
      name: diagnostics-upload
  authorization:
    defaultAction: Deny
    rules:
      - name: allow-bmc-networks
        action: Allow
        principal:
          clientCIDRs:
            - 192.0.2.0/24 # Example only: replace with BMC/OOB CIDRs.
```

This policy targets only the upload route. Keep the basic-auth download route
available to NodeDash, which may run outside the BMC networks.

#### Preserve the client IP

Check the Envoy access log's `downstream_remote_address` for an actual iDRAC
upload. It must show the BMC source address used by the allowlist. Check the
generated gateway Service's `spec.externalTrafficPolicy` and the site's Cilium
load-balancing mode; do not assume that a private VIP preserves source IPs.

For a direct connection through a compatible load balancer, use
`gateways.external.externalTrafficPolicy: Local` in the site's
`envoy-configs/values.yaml` when required to avoid cross-node masquerading.
Verify that this works with the site's Cilium announcement mode and gateway
placement before changing the shared gateway Service.
Cilium [L2 announcements](https://docs.cilium.io/en/stable/network/l2-announcements/#limitations)
are incompatible with `externalTrafficPolicy: Local`; do not switch an L2
deployment to `Local` without resolving the load-balancing design first.

If an intermediate HTTP proxy supplies the client IP, configure a
`ClientTrafficPolicy` only for the trusted proxy path. Follow Envoy Gateway's
[original source IP guidance](https://gateway.envoyproxy.io/docs/tasks/security/restrict-ip-access/#original-source-ip).
Do not trust arbitrary client-supplied `X-Forwarded-For` headers or allow node
and pod networks to compensate for a lost BMC source address.

#### Verify enforcement

1. Check `kubectl -n understack-diagnostics get securitypolicy diagnostics-upload -o yaml`.
   Confirm that the policy is accepted for `diagnostics-upload`; also confirm
   that the HTTPRoute is accepted and its references resolve.
2. Start a SupportAssist collection on an iDRAC in an allowed CIDR. Verify
   that its HTTPS PUT succeeds, the gateway logs the expected BMC source
   address, and NodeDash can list and download the new archive.
3. From a client outside the allowed CIDRs, send a PUT to a dedicated test path:

    ```sh
    curl --fail-with-body --request PUT --data-binary 'deny-test' \
      'https://diagnostics.<site>.undercloud.rackspace.net/diagnostics/supportassist/policy-test/deny-test.txt'
    ```

    Expect HTTP 403 from Envoy and no file written to the diagnostics volume.
    Repeat with an `X-Forwarded-For` header containing an allowed BMC address;
    it must still be denied. A timeout or TLS failure does not prove enforcement.
4. Verify that NodeDash downloads still work with the reader credentials and
   that unauthenticated reads remain denied.

### HTTPS trust

Uploads use
`https://diagnostics.<site>.undercloud.rackspace.net/diagnostics/supportassist/{node_uuid}/`
with certificate verification enabled (`IgnoreCertWarning=Off`). Each iDRAC
must resolve the diagnostics hostname, reach the gateway on TCP 443, and trust
its certificate chain. The supplied gateway listeners and routes require the
diagnostics hostname; they do not support IP URLs.

Before changing a site's Ironic share URL, follow the
[SupportAssist HTTPS trust procedure](../../operator-guide/supportassist-client-trust.md)
to provision and verify trust on each target iDRAC.

## Behavior

- **Uploads** need no credentials. The deployment's SecurityPolicy restricts
  the upload route to BMC/OOB source networks. Any client in those networks
  can upload or overwrite a file of any kind. HTTPS encrypts uploads; it does
  not authenticate an individual BMC. Only `PUT` under
  `/diagnostics/` is accepted. It
  needs a `Content-Length`, rejects query strings and allows up to 2 GiB.
- **Reads** need the reader password and allow only GET and HEAD. One
  credential reads every file of every kind, so keep it in NodeDash and away
  from browsers.
- **Rollouts** use `Recreate` because the volume is `ReadWriteOnce`. Uploads
  fail briefly while the pod restarts. BMC export jobs can be retried.

## Storage and retention

Files are never deleted automatically, and uploads fail when the volume is
full. The volume is kept when the Argo CD app is removed; delete the
PersistentVolumeClaim by hand to release the storage. Check free space:

```sh
kubectl -n understack-diagnostics exec deploy/diagnostics -- df -h /data
```

To list, copy or delete files, see the
[diagnostics archives](../../operator-guide/diagnostics-archives.md)
operator guide.
