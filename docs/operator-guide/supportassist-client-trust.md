# SupportAssist HTTPS trust

SupportAssist uploads use the site's diagnostics hostname with certificate
verification enabled. Provision and verify trust on each target iDRAC before
changing the site's upload URL to HTTPS.
OIDC is independent and uses its provider-specific HTTPS certificate; its
configuration is not an input to SupportAssist provisioning.

## Provisioning a node

Use an Ironic image containing the `management.add_client_trust_certificate`
clean/service step and Sushy's Dell certificate export/import operations. The
step retains every existing outbound trust entry, adds missing certificates,
and verifies readback. It does not modify other certificate types, client
identity certificates/private keys, or OIDC attributes. Collection never
installs certificates.

Export and retain the existing outbound bundle before using a firmware version
that has not been tested for multi-PEM retention. A failed update attempts to
restore the original populated bundle; a reported restoration failure requires
operator recovery before continuing. Find the original bundle in the conductor
log using the node UUID and the SHA-256 fingerprints reported in the error.
Restore it and verify its contents before retrying.

Identify the trust root for the diagnostics certificate chain from the site's
Gateway TLS certificate configuration and the issuing CA's chain documentation.
Check that the served leaf certificate matches the diagnostics hostname and
that the Gateway serves the required intermediates. Obtain the root CA's public
PEM from the CA's authenticated distribution endpoint. The example below applies
to a Let's Encrypt chain rooted at ISRG Root X1; use the appropriate root for
the site's actual chain.

With the selected site's OpenStack cloud credentials:

```sh
curl --fail --show-error --location \
  https://letsencrypt.org/certs/isrgrootx1.pem -o diagnostics-ca.pem
jq -n --rawfile certificate diagnostics-ca.pem \
  '[{"interface":"management","step":"add_client_trust_certificate",
     "args":{"certificate":$certificate}}]' > trust-steps.json
openstack baremetal node service --disable-ramdisk \
  --service-steps trust-steps.json NODE
```

Use the root CA appropriate for the site's served certificate chain; do not
import the Gateway's leaf certificate or private key. Service steps require an
active node. For a manageable node, use
`openstack baremetal node clean --disable-ramdisk --clean-steps trust-steps.json NODE`.
Wait for the step to finish successfully, then collect through NodeDash and
check the terminal job status and downloaded archive. An untrusted destination
fails the upload; do not disable verification to proceed.

## Certificate updates

Gateway leaf certificates can renew under the same trusted CA without changing
iDRAC trust. Before switching to a chain that requires a different root, add the
new CA with the same explicit step and verify an upload on the installed
firmware. Repeated installation is a no-op, and existing entries are retained
for other outbound HTTPS consumers. OIDC's provider-specific trust is managed
separately. Keep certificate verification and hostname matching enabled.
