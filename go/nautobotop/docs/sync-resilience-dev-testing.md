# Testing sync resilience on a dev setup

A step-by-step guide to test each sync-resilience feature one at a time against a real
Nautobot. Names in `<angle brackets>` are placeholders for your environment. See
[vlan-group-sync-resilience.md](vlan-group-sync-resilience.md) for the design and the
task map.

Tests 1–8 use VLAN groups and VLANs, which are covered by the base change. The other
resource types get the same per-item handling on their own branches; see
[On the resource branches](#on-the-resource-branches) for the tests that need them.

## Step 0: Setup (once)

1. **Use a non-production Nautobot you can write to.** The tests create, break and
   delete items.
2. **Run the operator from this branch.** The operator always talks to
   `http://<nautobotServiceRef.name>.<nautobotServiceRef.namespace>.svc.cluster.local/api`,
   so it must be able to resolve that name. Either:
   - **In the cluster:** build and push the image and upgrade the chart with
     `prometheus.enabled: true` (or `metrics.enabled: true` if the cluster has no
     prometheus-operator). For Tests 5 and 8, run
     `kubectl -n <operator-namespace> port-forward svc/<fullname>-metrics 8443`
     (`nautobotop-metrics` in the `nautobotop` namespace for the standard install).
     Metrics are served over HTTPS and need a token that is allowed to read them, such
     as Prometheus's:
     `METRICS_URL=https://localhost:8443 METRICS_TOKEN=$(kubectl -n monitoring create token kube-prometheus-stack-prometheus)`.
     On a dev cluster you can set `metrics.secure: false` instead and skip the token.
   - **On your machine:** from `go/nautobotop`, run `make install` (installs the CRD),
     then `go run ./cmd --metrics-bind-address=:8443 --metrics-secure=false`. Metrics are
     off by default (`"0"`), so the flag is required. To make the service name resolve,
     add `127.0.0.1 <service>.<namespace>.svc.cluster.local` to `/etc/hosts` and run
     `sudo kubectl -n <namespace> port-forward svc/<service> 80:<service-port>`.
3. **Set up shell helpers:**
   ```sh
   CR=<nautobot-cr-name>
   status() { kubectl get nautobot $CR -o jsonpath='{.status.ready}{"\n"}{.status.message}{"\n"}{.status.syncItemFailures}{"\n"}'; }
   report() { kubectl get nautobot $CR -o jsonpath='{.status.nautobotStatusReport}{"\n"}'; }
   gauge()  { curl -sk ${METRICS_TOKEN:+-H "Authorization: Bearer $METRICS_TOKEN"} "${METRICS_URL:-http://localhost:8443}/metrics" | grep '^nautobotop_sync_item_failures'; }
   ```
4. **Get a clean baseline.** Set `requeueAfter` low (for example 30) and wait for
   `status` to say `Sync Successful` and `gauge` to print nothing.

A resource type only syncs when its ConfigMap data changes, when the sync interval
(`syncIntervalSeconds`, two days by default) has elapsed, or when it failed or was
skipped on the previous run. So in these tests only the types you edit, and the ones
that failed, run on each reconcile; the rest log `skipping resource sync`.

## Test 1: A bad item is skipped and the rest still apply

- **Do:** in the vlanGroup ConfigMap, add one valid new group. Then shrink the `range`
  of an existing group that has a VLAN in it (the `n11-21-network` case) so Nautobot
  returns a 400.
- **Expect:**
  - The valid new group appears in Nautobot.
  - The logs show `resource synced with item failures` for `vlanGroup`.
  - Prune still runs for VLAN groups.
  - Other resource types you changed in the same edit still sync, unless they depend on
    `vlanGroup` (see Test 3).
- **Before the fix:** the sync stopped at the 400 and nothing after it ran.

## Test 2: The failure is visible in status

- **Do:** run `status` and `report`.
- **Expect:**
  - `ready` is `true`.
  - The message is `sync completed with 1 item failure(s) across 1 resource(s)`.
  - `syncItemFailures` is `{"vlanGroup":1}`.
  - The report has a `vlanGroupDataError` entry naming `n11-21-network` and the reason
    from Nautobot.

## Test 3: Types that depend on a failed type are skipped

- **Do:** keep the VLAN group from Test 1 broken, and add a new VLAN to the vlan
  ConfigMap so `vlan` has a reason to sync.
- **Expect:**
  - The logs show `skipping resource because a dependency failed` with
    `resource=vlan` and `dependencies=[vlanGroup]`.
  - The new VLAN is not created yet.
  - The message ends with `; skipped vlan because a dependency failed` (and `prefix`, if
    it was due to sync too, since it depends on `vlan`).
  - A change to a type that does not depend on `vlanGroup`, such as a tenant, still
    syncs in the same run.
- **Then fix the VLAN group** (Test 4): on the next run `vlanGroup` syncs, then `vlan`,
  and the new VLAN appears.
- **Before the fix:** `vlan` ran anyway, and a VLAN in a group that failed to sync was
  created without its group.

## Test 4: The resource retries until the data is fixed

- **Do:** wait one requeue and check the logs.
- **Expect:** `vlanGroup` (and anything skipped in Test 3) logs `resource needs sync`
  with reason `data changed` on every run, because its `SyncHash` is cleared after a
  failure. Types you did not touch log `skipping resource sync`.
- **Then fix it:** move or delete the blocking VLAN in Nautobot, or revert the range.
- **Expect:** the next run succeeds, the message is `Sync Successful`, the report entry
  clears, and `vlanGroup` disappears from `syncItemFailures`.

## Test 5: The metric

Needs the metrics endpoint from Step 0.

- **Do:** re-break the item and run `gauge`.
- **Expect:** `nautobotop_sync_item_failures{nautobot="<cr>",resource="vlanGroup"} 1`.
- **Then fix it:** the series disappears completely; it does not show 0.

## Test 6: The alert

Needs an operator deployed with the chart and `prometheus.enabled: true`, which creates
the ServiceMonitor and the PrometheusRule.

- **Do:** in Prometheus, check that the `nautobotop` target on the Targets page is up,
  and that the rule with the `NautobotopSyncItemFailures` alert is loaded.
- **Expect:** with a failure in place, `nautobotop_sync_item_failures > 0` returns the
  series, and the alert goes pending, fires after `prometheus.alertForDuration` (10m by
  default), and resolves after the fix.
- **If the target is down** with a 401 or 403: Prometheus's service account is not
  allowed to GET `/metrics`. kube-prometheus-stack grants this by default; other setups
  need a ClusterRole with `nonResourceURLs: ["/metrics"]` and `get` bound to it.

## Test 7: Infrastructure errors still abort

- **Do:** with a failure from Test 1 in place, edit the Secret so the token is wrong,
  then change any ConfigMap so a sync triggers.
- **Expect:**
  - The reconcile returns an error and backs off.
  - `ready` is `false` and the message is `sync aborted on resource "<name>": ...`.
  - No prune runs for the resource that hit the error.
  - `syncItemFailures` keeps its previous values: resources the run did not reach keep
    their last known count instead of looking recovered.
- **Then fix it:** restore the token. A 5xx or "no response" can be simulated by
  scaling Nautobot to 0.

## Test 8: Failure count and gauge cleanup

Each step starts with a failing item, so `syncItemFailures` and `gauge` show it.

- **Disable the CR:**
  `kubectl patch nautobot $CR --type merge -p '{"spec":{"isEnabled":false}}'`.
  **Expect:** the series is gone after the next reconcile. When you re-enable it, the
  series comes back from `syncItemFailures` on the next reconcile, before the item is
  retried.
- **Remove the config ref:** remove the `vlanGroupRef` entry from the CR spec.
  **Expect:** after the next reconcile, `vlanGroup` is gone from both
  `syncItemFailures` and `gauge`. Nothing is synced or pruned for VLAN groups.
- **Delete the CR.** **Expect:** all of its series are gone.

## Test 9: A real 4xx on a VLAN is classified as a data error

Checks that a rejection from Nautobot on a type other than VLAN group is skipped rather
than aborting the sync (task 10). Make sure the VLAN groups are healthy first.

- **Do:** in the vlan ConfigMap, list three new VLANs in this order:
  - `ok-vlan` with a free `vid`;
  - one with `vid: 5000` (Nautobot allows 1–4094, so it returns a 400);
  - `ok-vlan-2` with another free `vid`.
- **Expect:**
  - `ok-vlan` and `ok-vlan-2` both exist in Nautobot.
  - `syncItemFailures` is `{"vlan":1}` and the message is
    `sync completed with 1 item failure(s) across 1 resource(s)`.
  - The report has a `vlanDataError` entry naming the bad VLAN.
- **Before the fix:** `ok-vlan-2` was missing, the reconcile returned an error, and the
  types after `vlan` did not sync.

## On the resource branches

These need the matching `feat/nautobotop-classify-<resource>` branch.

### Other resource types

Repeat Test 9 with another type. Bad inputs that should get a 4xx from Nautobot:

| Package | Resource | Bad input |
|---|---|---|
| ipam | prefix | `prefix: 10.0.0.0/33` (invalid CIDR) |
| dcim | rack | a negative or oversized `u_height` |
| tenancy | tenant | a field value that is too long, such as a very long name |
| virtualization | cluster | a malformed field value (see the model for field names) |

These are guesses at what Nautobot rejects, so check `response_body` in the operator log
and adjust the value if Nautobot accepts it. One or two types per package is enough;
`classification_<resource>_test.go` covers every service against a real HTTP response.

### Prefix pruning (prefix branch)

- **Do:** break the update of an existing prefix (for example an invalid field value).
- **Expect:** the prefix is still in Nautobot after the sync, and the log shows
  `skipping prefix prune because some prefixes failed to sync`. Obsolete prefixes are
  pruned on the next clean run.
- **Before the fix:** the prefix whose update was rejected was deleted by prune.

### Recursive types (location, locationType and rackGroup branches)

- **Do:** add a parent with a bad field and a child under it, plus a healthy sibling
  tree.
- **Expect:** the healthy tree syncs, the bad parent is recorded, its children are
  skipped, and prune still runs for the rest.

## Rules of thumb

- Use a fresh dummy item for each test instead of editing real production-like data.
- After each test, restore the ConfigMap and wait for `Sync Successful` before
  starting the next one.
- A transient API server `Get` error is hard to reproduce on dev; the unit test
  `reconcile_get_error_test.go` covers it.
