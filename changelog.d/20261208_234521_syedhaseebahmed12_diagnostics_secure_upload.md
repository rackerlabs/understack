### Action required

Deployments exposing the diagnostics upload route must add an Envoy Gateway
SecurityPolicy beside the upload HTTPRoute in the deployment repository. Allow
only the site's confirmed BMC/OOB source CIDRs and deny other clients. The pod
NetworkPolicy alone does not restrict clients reaching the gateway.

Follow the diagnostics deployment guide to configure the policy and verify the
BMC source address in Envoy logs, an allowed upload, an outside-source HTTP 403,
and NodeDash downloads. Keep the basic-auth download route accessible to
NodeDash. This change documents the required policy; updating UnderStack alone
does not install it in existing deployments.
