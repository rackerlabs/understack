# understack-diagnostics

NGINX that accepts diagnostic files uploaded by BMCs via the gateway onto its own
volume, and serves them to NodeDash with basic auth. Each kind of file gets its
own top-level directory; Dell SupportAssist collections use `supportassist`.

| Port | Use | Access |
|---|---|---|
| 8080 | `PUT /diagnostics/<kind>/<node-uuid>/<file>` | gateway only, no credentials |
| 8081 | `GET /archives/<kind>/<node-uuid>/` | HTTPS only, basic auth |

Values: `storageClassName` and `storageSize`. Requires the Secret
`diagnostics-download-auth` (key `htpasswd`) in the namespace.

TLS terminates at Envoy. Uploads use the diagnostics hostname, which each
iDRAC must resolve, with certificate verification enabled. The supplied gateway
listeners and routes require that hostname. Provision destination trust using
the [SupportAssist HTTPS trust procedure](../../docs/operator-guide/supportassist-client-trust.md).

Setup steps, routes and operations are in
[docs/deploy-guide/components/diagnostics.md](../../docs/deploy-guide/components/diagnostics.md).
Each deployment must attach a SecurityPolicy to its upload HTTPRoute that allows
only its BMC/OOB source networks. The pod NetworkPolicy alone does not restrict
which clients can upload through the gateway.
