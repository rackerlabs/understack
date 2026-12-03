# Making Nautobot sync keep going when one item fails

## Overview

The `nautobotop` operator syncs several Nautobot resource types (vlan groups, vlans,
locations, devices, prefixes, and so on) from Kubernetes ConfigMaps into Nautobot.
Right now the sync stops at the first item Nautobot rejects. When that happens, the
rest of that resource type and everything that syncs after it are skipped for that run.

A few things worth knowing up front:

- When Nautobot rejects a single item, it's usually because the data needs a fix by
  hand, not because the operator is broken. So the goal is to let the sync move past it
  and make it easy to see, not to hide it.
- Desired state comes from Kubernetes ConfigMaps referenced by one cluster-scoped
  `Nautobot` CR (group `sync.rax.io`, `v1alpha1`). Resource types sync in an order based
  on their `dependsOn` links, so a failure early on (like `vlanGroup`) holds up the
  types that come later (`vlan`, `namespace`, `device`, `prefix`, `cluster`, and so on).
- This keeps the single `Nautobot` CRD and the existing ordering. It does not add a
  separate CRD per resource type.
- The same stop-on-first-error pattern shows up in all 18 sync services, so the change
  is written once as a shared helper and then reused.

## An example failure and the fix

Here's the issue that prompted this, and what the sync does today versus after the
change.

### The failure as seen today

The operator went to apply a list of VLAN groups and Nautobot rejected one of them:

```text
UpdateVlanGroup failed to update id 78d8fe0f-6bdd-4ad7-ad51-317d27cfdf70 model n11-21-network
  error 400 Bad Request
  response_body {"range":["VLAN group range may not be re-sized due to existing VLANs (IDs: 4010)."]}

ERROR failed to sync resource {"resource": "vlanGroup",
  "error": "failed to sync vlan groups: failed to update vlan group n11-21-network: 400 Bad Request"}
```

Note: the `400` is expected here. Nautobot won't shrink a VLAN group range while a VLAN
(ID `4010`) is still in the old range. Someone needs to move or remove that VLAN. The
trouble is how much the single rejection holds up, not the rejection itself.

### Why one item stops everything

There are two places where the sync returns on the first error.

The per-type loop in `internal/nautobot/sync/vlanGroup.go` returns on the first item:

```go
for _, vg := range vlanGroups.VlanGroup {
    if err := s.syncSingleVlanGroup(ctx, vg); err != nil {
        return err // skips every remaining vlan group + the prune step
    }
}
```

The reconcile loop in `internal/controller/nautobot_controller.go` returns on the first
resource type:

```go
if err := res.syncFunc(ctx, nautobotClient, dataMap); err != nil {
    return ctrl.Result{}, err // stops the whole reconcile
}
```

So the one rejected VLAN group:

1. Skips every VLAN group listed after it, plus the cleanup step that removes stale ones.
2. Skips every resource type that syncs later, since `vlanGroup` runs early.
3. Leaves nothing lasting to look at: `Status.NautobotStatusReport` is only saved when
   the run finishes cleanly, so the only record is the operator log.

### The fix: skip the bad item, keep going, make it easy to spot

Sort errors into two kinds, carry on past the ones a human needs to fix, and show the
failure in status and in a metric.

- Sort each error into a *data error* (a per-item Nautobot 4xx — skip it and note it) or
  an *infrastructure error* (auth, 5xx, client/cache setup — still stop, so
  controller-runtime backs off and retries).
- Carry on past data errors in each `SyncAll` (collect them with `errors.Join`) and in
  the reconcile loop across resource types. A type that had item failures does not
  update its `SyncHash`, so it's tried again next run; a clean type does update it.
- Note the failure in `Status`, publish a per-resource failure count, and alert on it.

With the change, the same input finishes the run instead of stopping: the other VLAN
groups and the later types sync, and the one bad item shows up in status.

```shell
$ kubectl get nautobot nautobot-prod -o yaml
...
status:
  ready: true
  message: "sync completed with 1 item failure across 1 resource"
  nautobotStatusReport:
    UpdateVlanGroup:
    - 'failed to update n11-21-network: 400 Bad Request: range: VLAN group range may
      not be re-sized due to existing VLANs (IDs: 4010).'
```

The failure is also published so Alertmanager can notify until the data is fixed:

```text
nautobotop_sync_item_failures{nautobot="nautobot-prod",resource="vlanGroup"} 1
```

Once someone moves VLAN `4010` out of the way, the next run applies the range change,
clears the report entry, and the count drops back to `0`.

### Why not a separate CRD per resource type

One option we looked at was splitting the single `Nautobot` CR into a CRD per resource
type — a `VlanGroup` CRD, a `Vlan` CRD, and so on — so each one reconciles on its own
and a bad item only affects its own object. We decided against it for now:

- It doesn't actually solve this problem on its own. A list of VLAN groups still comes
  from one ConfigMap and is applied in a loop, so we'd still need the per-item handling
  from this change. Separate CRDs would be extra work on top, not instead.
- We'd lose the ordering we get for free today. The types sync in a `dependsOn` order
  (vlans need their vlan group, prefixes need their namespace, and so on) that lives in
  one place. Splitting into separate CRDs means rebuilding that ordering across
  controllers.
- It's a lot more surface area: ~18 new CRDs, controllers, and RBAC rules to define and
  keep in step, versus one shared helper.
- The desired state is bulk data in ConfigMaps, which doesn't map cleanly to one CRD per
  item anyway.

Separate CRDs might still make sense later if we want to manage these objects
one-by-one for other reasons, but it's a bigger change and not needed to stop one bad
item from holding up the rest.

## Task map

The work is split into the GitHub issues below.

### 1. Sort sync errors into data vs infrastructure

**Labels:** `area/nautobotop`, `kind/enhancement`, `refactor`
**Depends on:** none

**Background.** A per-item Nautobot `400 Bad Request` is handled the same as an auth/5xx
failure. The first is a data problem to note and skip; the second should stop and back
off.

**Scope.**
- Add an error type/sentinel that separates a **data error** (per-item, not worth
  retrying, Nautobot 4xx) from an **infrastructure error** (auth, 5xx, client/cache
  setup).
- Add a helper that sorts an error from the generated nautobot client + HTTP response by
  status code.
- Unit tests: 400/404/409 → data; 401/403/500/timeout/transport → infra.

**Acceptance criteria.**
- One exported helper for sorting errors.
- No change to the reconcile/sync loops yet.

### 2. Add an item-loop helper for SyncAll

**Labels:** `area/nautobotop`, `kind/enhancement`, `refactor`
**Depends on:** #1

**Background.** Every `SyncAll` in `internal/nautobot/sync/*.go` loops over items and
returns on the first failure. We want one shared way to carry on past data errors and
collect what failed.

**Scope.**
- Add a helper (e.g. `syncItems`) in `internal/nautobot/sync/helpers.go` that loops over
  items, calls a per-item sync func, notes-and-continues on a data error, stops on an
  infrastructure error, and returns the collected per-item failures plus any stopping
  infra error.
- Unit tests: all-success; one data error (continues, cleanup still runs); one infra
  error (stops); mixed.

**Acceptance criteria.**
- Helper has tests and is ready to use.

### 3. Use per-item handling in the VLAN group sync (first example)

**Labels:** `area/nautobotop`, `kind/bug`, `kind/enhancement`
**Depends on:** #1, #2

**Background.** The case from the logs: `n11-21-network` returns `400` and holds up every
other VLAN group plus all the later resource types.

**Scope.**
- Update `VlanGroupSync.SyncAll` (`internal/nautobot/sync/vlanGroup.go`) to use the #2
  helper: carry on past per-item data errors, still run `deleteObsoleteVlanGroups`, stop
  only on infrastructure errors.
- Note per-item failures (item name + response body reason).

**Acceptance criteria.**
- With one VLAN group failing on a 400, the rest are applied and the failure is noted.
- An auth/5xx failure still stops.
- A test covers the `n11-21-network` case and checks the other items succeed.

### 4. Carry on across resource types; only update SyncHash on success

**Labels:** `area/nautobotop`, `kind/bug`, `kind/enhancement`
**Depends on:** #2 (helped by #3)

**Background.** The reconcile loop (`internal/controller/nautobot_controller.go`, ~line
174) returns on the first resource type that fails, which holds up the later types.

**Scope.**
- Carry on to the next resource type when a type reports only per-item data failures;
  still return early on an infrastructure error.
- Only update `SetSyncHash(res.name, ...)` for a resource type that finished cleanly.

**Acceptance criteria.**
- A data failure in an early type (vlanGroup) no longer holds up the later types.
- A type with failures is tried again next run; a clean type isn't re-synced for no
  reason.
- Infrastructure errors still return from `Reconcile` so backoff still works.

### 5. Always save status + report, even on a partial failure

**Labels:** `area/nautobotop`, `kind/bug`, `observability`
**Depends on:** #4

**Background.** `Status.NautobotStatusReport` is only saved on a clean run, so when the
run stops the only record is the log. Operators should be able to see the failing item
from `kubectl get nautobot -o yaml`.

**Scope.**
- Save `Status` (report, `Message`, `Ready`, `LastSyncedAt`) even when some items failed.
- Add a per-resource failure summary to `NautobotStatus` (e.g. `map[resource]failureCount`
  and/or conditions), separate from the free-text report.
- Set `Message` to say the run was partial (e.g. "sync completed with N item failures
  across M resources").
- Regenerate manifests (`make manifests`) and deepcopy (`make generate`).

**Acceptance criteria.**
- After a partial-failure run, `kubectl get nautobot -o yaml` shows which resource(s) and
  item(s) failed and why.
- Status is saved on both the partial-failure and infra-error paths.

### 6. Publish a Prometheus count of per-resource item failures

**Labels:** `area/nautobotop`, `observability`, `kind/enhancement`
**Depends on:** #5

**Background.** The operator uses the default controller-runtime metrics server with no
custom metrics. Alertmanager needs a number to watch.

**Scope.**
- Add a gauge, e.g. `nautobotop_sync_item_failures{nautobot="<cr>",resource="<type>"}`,
  set from the per-resource failure counts from #4/#5 each run.
- Clear the gauge for a resource when it syncs cleanly so a recovery shows up.
- Note the metric name/labels in `go/nautobotop/docs/`.

**Acceptance criteria.**
- Metric is scrapeable and reflects the current per-type failure count.
- A clean run drops it to 0.

### 7. Add a PrometheusRule for failures that stick around

**Labels:** `area/nautobotop`, `observability`, `kind/enhancement`
**Depends on:** #6

**Background.** Closes the loop so on-call gets notified to fix the data (like the
`n11-21-network` range).

**Scope.**
- Add a `PrometheusRule` that alerts when `nautobotop_sync_item_failures > 0` for longer
  than one sync interval, labelled by `resource`, with a note pointing at
  `Status.NautobotStatusReport`.
- Ship it with the operator's deploy manifests/chart, only when prometheus-operator is
  present.

**Acceptance criteria.**
- `promtool`/lint passes on the rule.
- Alert fires on a failure that sticks around and clears when the data is fixed.

### 8. Apply per-item handling to the remaining flat sync services

**Depends on:** #3, #4

**Background.** #3 shows the pattern on vlan groups. The tasks below apply the same
`syncItems` helper to every remaining flat-list `SyncAll`. Each one is self-contained
and can be picked up independently. See `vlanGroup.go` / `vlanGroup_test.go` as the
reference implementation.

**Acceptance criteria (all tasks below).**
- Carries on past per-item data errors (Nautobot 4xx); stops on infra errors.
- `deleteObsolete*` still runs after the apply loop even when some items failed.
- Per-item failures are reported via `client.AddReport` and returned as `PartialSyncError`.
- A one-bad-item test covers the happy path and the single-failure case.

---

#### 8a. `cluster` — `internal/nautobot/sync/cluster.go`

- [x] Wrap loop in `applyClusters(ctx, clusters, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8b. `clusterGroup` — `internal/nautobot/sync/clusterGroup.go`

- [x] Wrap loop in `applyClusterGroups(ctx, clusterGroups, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8c. `clusterType` — `internal/nautobot/sync/clusterType.go`

- [x] Wrap loop in `applyClusterTypes(ctx, clusterTypes, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8d. `device` — `internal/nautobot/sync/device.go`

- [x] Wrap loop in `applyDevices(ctx, devices, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8e. `devicetype` — `internal/nautobot/sync/devicetype.go`

- [x] Wrap loop in `applyDeviceTypes(ctx, deviceTypes, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8f. `namespace` — `internal/nautobot/sync/namespace.go`

- [x] Wrap loop in `applyNamespaces(ctx, namespaces, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8g. `prefix` — `internal/nautobot/sync/prefix.go`

- [x] Wrap loop in `applyPrefixes(ctx, prefixes, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8h. `rack` — `internal/nautobot/sync/rack.go`

- [x] Wrap loop in `applyRacks(ctx, racks, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8i. `rir` — `internal/nautobot/sync/rir.go`

- [x] Wrap loop in `applyRirs(ctx, rirs, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8j. `role` — `internal/nautobot/sync/role.go`

- [x] Wrap loop in `applyRoles(ctx, roles, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8k. `tenant` — `internal/nautobot/sync/tenant.go`

- [x] Wrap loop in `applyTenants(ctx, tenants, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8l. `tenantGroup` — `internal/nautobot/sync/tenantGroup.go`

- [x] Wrap loop in `applyTenantGroups(ctx, tenantGroups, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8m. `vlan` — `internal/nautobot/sync/vlan.go`

- [x] Wrap loop in `applyVlans(ctx, vlans, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

#### 8n. `admin/permissionGroup` — `internal/nautobot/sync/admin/permissionGroup.go`

- [x] Wrap loop in `applyPermissionGroups(ctx, perms, syncOne, prune)`.
- [x] Replace manual for-loop with `syncItems`.
- [x] Add unit test.

---

### 9. Apply per-item handling to the recursive sync services

**Depends on:** #3, #4

**Background.** Three services sync tree-shaped data (parent → children) via recursion.
The `syncItems` helper works on flat slices; these need a small adaptation to collect
failures across recursive calls without breaking the parent-before-child ordering.

**Acceptance criteria (all tasks below).**
- Same as §8: carries on past data errors, stops on infra errors, prune still runs,
  per-item failures reported, one-bad-item test.
- Parent nodes that succeed are applied even when a child fails.

#### 9a. `location` — `internal/nautobot/sync/location.go`

- [x] Collect errors from `syncLocationRecursive` calls instead of returning on first.
- [x] Propagate `PartialSyncError` up through `SyncAll`.
- [x] Add unit test covering a failing child location with a succeeding sibling.

#### 9b. `locationtype` — `internal/nautobot/sync/locationtype.go`

- [x] Collect errors from `syncLocationTypeRecursive` calls instead of returning on first.
- [x] Propagate `PartialSyncError` up through `SyncAll`.
- [x] Add unit test.

#### 9c. `rackGroup` — `internal/nautobot/sync/rackGroup.go`

- [x] Collect errors from `syncRackGroupRecursive` calls instead of returning on first.
- [x] Propagate `PartialSyncError` up through `SyncAll`.
- [x] Add unit test.

## Follow-up task map (review findings)

Review of the first implementation found correctness gaps and an oversized test suite.
Do tasks 10–13 first (each is a code change with its own focused test), then 14–15
(the test refactor), so the refactor covers the final behaviour. Task 16 is independent.

The work is split across branches: this PR (`feat/nautobotop-sync-resilience`) carries
the shared groundwork, the controller, and the vlan/vlanGroup resources; every other
resource has its own `feat/nautobotop-classify-<resource>` branch built on top of it.

| Task | Status |
|---|---|
| 10. Classify errors for every resource | Done (vlan, vlanGroup here; the rest on their resource branches) |
| 11. Safe pruning after failures | Done on `feat/nautobotop-classify-prefix` |
| 12. Skip dependents of a partially failed type | Done |
| 13. Metric lifecycle | Done |
| 14. Remove repeated per-resource tests | Done in this PR; open on the resource branches |
| 15. Focused tests | Partial: flat and tree end-to-end tests open |
| 16. Expose metrics in the Helm chart | Done in the chart; not yet checked on a deployed operator |

### 10. Classify errors at the service boundary for every resource

**Status:** Done.

**Labels:** `area/nautobotop`, `kind/bug`
**Depends on:** #1, #8, #9

**Background.** `syncerr.Classify` is only called in `internal/nautobot/ipam/vlanGroup.go`
(create and update). For every other resource a real Nautobot 400/404/409/422 is never
turned into a `DataError`, so it is handled as an infrastructure error and aborts the
sync. The per-item handling therefore only works for VLAN groups. The existing tests
build a `DataError` by hand, which is why they did not catch this.

**Scope.**
- Add one shared helper for the service layer (create/update/delete) that calls
  `syncerr.Classify(name, err, resp)`, instead of repeating it per service.
- Use it in every service that calls the Nautobot API.

**Acceptance criteria.**
- A 4xx from Nautobot on any resource surfaces as a `DataError`; 401/403/5xx/transport
  still surface as infrastructure errors.
- No service returns a raw SDK error from create/update/delete.

- [x] `ipam`: vlan, vlanGroup (this PR)
- [x] `ipam`: namespace, prefix, rir (resource branches)
- [x] `dcim`: device, devicetype, location, locationtype, manufacturer, rack, rackGroup
  (resource branches)
- [x] `tenancy`: tenant, tenantGroup (resource branches)
- [x] `virtualization`: cluster, clusterGroup, clusterType (resource branches)
- [x] `extras`: role (resource branch)
- [x] `admin`: group, permission (`feat/nautobotop-classify-permissiongroup`, with the
  permissionGroup sync that uses both)
- n/a `dcim/status`, `ipam/ucvniGroup`, `ipam/vrf`, `extras/tag`: lookup only, no
  Create/Update to classify.

**Done.** Create and Update in the services above return `syncerr.Classify(...)` (item =
the same name the existing report line uses: `Name`, `Prefix` for prefix, `Model` for
devicetype, `GetName()` for device). `internal/nautobot/classification_test.go` holds a
shared helper (`assertServiceClassification`) that drives a service call through a real
`httptest` server and checks 400/422 -> `DataError`, 403 -> infrastructure error, with the
vlan and vlanGroup cases. Each resource branch adds `classification_<resource>_test.go`
with its own cases, so the branches do not conflict with each other.

**Not covered here (noted for later).**
- `Destroy` is not classified: prune ignores its errors today (see #11).
- "Referenced object not found" lookups in the sync layer (for example a role or status
  named in the YAML that does not exist in Nautobot) are plain errors, so one such item
  still aborts the whole resource. These are data errors and should be classified too.
- Some references fail silently instead: `buildVlanGroupReference` returns an empty
  reference when the group does not exist, so a VLAN is created or updated without its
  group. #12 covers the case where the group failed to sync this pass, but not a group
  that is missing for another reason (for example a typo in the YAML).

### 11. Make pruning safe when an apply had failures

**Status:** Done on `feat/nautobotop-classify-prefix` (prefix is not part of this PR).

**Labels:** `area/nautobotop`, `kind/bug`
**Depends on:** #8, #9

**Background.** Prune runs after the apply loop even when items failed. `prefix` prunes by
the set of IDs synced this pass (`deleteObsoletePrefixes`), so a prefix whose update was
rejected is not in the set and is **destroyed**. The item that needs a human fix ends up
deleted instead. Other resources prune by desired name, which includes failed items, but
this needs to be checked per resource.

**Scope.**
- Audit each `deleteObsolete*` for what it treats as "desired".
- For `prefix`: skip pruning when the apply had failures, or treat failed items as desired.
- Decide one rule for the rest and apply it consistently.

**Acceptance criteria.**
- A rejected item is never deleted because it failed.
- Test: existing prefix with a rejected update is still present after the sync.

- [x] Audit: only `prefix` prunes by "IDs synced this pass". The other 16 resources
  prune against the full desired list from YAML, which still contains failed items, so
  a failed item is never treated as obsolete there.
- [x] `prefix`: skip pruning when the apply had any data failures (`applyPrefixes`).
- [x] Test: `TestApplyPrefixes_RejectedUpdateIsNotPruned`.

**Done.** Rule: a resource that prunes by "what was synced" must not prune on a pass
with failures; a resource that prunes by "what is desired" can prune as normal.
Skipping, rather than adding the failed item's ID to the synced set, also covers
failures that happen before the existing ID is known (for example a missing status or
namespace reference). The trade-off is that genuinely obsolete prefixes stay until a
pass completes cleanly; a warning is logged when prune is skipped.

### 12. Do not run dependents of a partially failed prerequisite

**Status:** Done.

**Labels:** `area/nautobotop`, `kind/bug`
**Depends on:** #4

**Background.** When a resource type partially fails, the controller moves on and still
syncs types that depend on it (for example `vlan` after `vlanGroup`, `prefix` after
`vlan`). They run against missing parents and fail or create inconsistent data. This
also applies transitively.

**Scope.**
- Track resource types whose sync failed partially; skip every type that depends on one
  directly or transitively.
- Report skipped types in status and log, and do not advance their `SyncHash`.

**Acceptance criteria.**
- Controller test: a failed `vlanGroup` skips `vlan` and `prefix` (which depends on
  `vlan`), but not unrelated types such as `device`, `cluster` or `tenant`.
- Skipped types are retried on the next reconcile.

**Done.** `runResourceSyncs` (`internal/controller/nautobot_controller.go`) records which
types partially failed and skips any type whose dependency failed or was itself
skipped; resources run in topological order, so this covers transitive dependents.
Skipped and partially failed types have their `SyncHash` cleared, so the next reconcile
retries them even when their data is unchanged. Skipped types are logged and named in
`Status.Message`, e.g. "sync completed with 1 item failure(s) across 1 resource(s);
skipped prefix, vlan because a dependency failed". Tests in
`internal/controller/sync_outcome_test.go` run against the real dependency graph.

### 13. Finish the metric lifecycle

**Status:** Done.

**Labels:** `area/nautobotop`, `kind/bug`
**Depends on:** #6

**Background.** The gauge series is now removed at count 0, on CR delete and on disable.
Still open: a series is left behind when a resource is no longer being synced (its
config ref was removed, or it was skipped by #12), and when the sync aborts on an
infrastructure error.

**Scope.**
- Decide the intended value for skipped and aborted resources, and make the gauge and
  `Status.SyncItemFailures` agree with it.
- Remove series for resources no longer in the CR.

**Acceptance criteria.**
- Controller tests assert the series after: recovery, resource removed, skipped, abort.

**Done.** The gauge is published from `Status.SyncItemFailures` on every reconcile exit
(`publishSyncItemFailures`), so the two always agree and the gauge is restored after an
operator restart. Values:

| Case | Gauge and `Status.SyncItemFailures` |
|---|---|
| Synced cleanly | Cleared |
| Partial failure | Number of rejected items |
| Not configured (no ConfigMap refs, or no data) | Cleared |
| Skipped because a dependency failed (#12) | Last known count |
| Not reached because the pass aborted on an infrastructure error | Last known count |
| Resource type the operator no longer syncs | Dropped |
| CR deleted or disabled | All of the CR's series removed |

A resource that was not attempted keeps its last known count, because clearing it would
look like a recovery and resolve its alert while the data is still broken. Tests:
`TestSyncItemFailuresLifecycle` and `TestPublishSyncItemFailures_RestoresGaugeAfterRestart`
in `sync_outcome_test.go`, and an envtest `Reconcile` case for a resource whose ConfigMap
ref was removed.

### 14. Concentrate generic coverage in `SyncItems`; replace per-resource copies

**Status:** Done in this PR; open on the resource branches.

**Labels:** `area/nautobotop`, `kind/test`
**Depends on:** #10, #11

**Background.** The branch adds about 2,200 lines of tests. Most `apply*` tests repeat the
same three cases (one data error continues, one infra error aborts, all succeed) against
injected callbacks.

**Scope.**
- Keep the generic continue/abort/all-succeed cases in the `SyncItems` tests only.
- Replace the per-resource copies with one table-driven smoke harness (one row per
  resource) if each resource still needs a smoke test.
- Delete the duplicated tests.

**Acceptance criteria.**
- No resource test file repeats the three generic cases.
- Net test line count drops substantially with no loss of the paths listed in #15.

- [x] This PR: the vlan copies are removed; vlanGroup keeps only the `n11-21-network`
  case (prune still runs, report line written) and the infra-abort case (prune does not
  run), which test vlanGroup's own glue.
- [ ] Resource branches: each still carries its own copy of the three cases (about
  1,700 lines in total). Trim each to what is specific to that resource before it is
  pushed.

### 15. Add the focused tests that are genuinely different

**Status:** Partial.

**Labels:** `area/nautobotop`, `kind/test`
**Depends on:** #10, #11, #12, #13

**Scope.**
- One real HTTP test (`httptest` server) through a service call to prove classification
  of a real 4xx vs 5xx.
- One flat resource end to end.
- One recursive tree end to end (failed parent skips its children, healthy tree syncs).
- Prefix pruning special case from #11.
- Controller tests: dependency skipping (#12), hash handling, status message and report,
  gauge lifecycle (#13).

**Acceptance criteria.**
- Each test fails if the matching behaviour is removed.

- [x] Real HTTP classification test (#10).
- [ ] One flat resource end to end: vlanGroup `SyncAll` against a fake Nautobot over
  real HTTP, in this PR.
- [ ] One recursive tree end to end: on the location branch.
- [x] Prefix pruning (#11), on the prefix branch.
- [x] Controller tests: dependency skipping, hash handling, status message and gauge
  lifecycle. Checked that the #12 and #13 tests fail when the behaviour is removed.

### 16. Expose metrics in the Helm chart

**Status:** Done in the chart; not yet checked on a deployed operator.

**Labels:** `area/nautobotop`, `kind/bug`, `area/charts`
**Depends on:** #6, #7

**Background.** `--metrics-bind-address` defaults to `0` (off), and the chart passes no
args and declares no metrics port or Service. So the gauge and the alert from #6 and #7
get no data in a deployed operator.

**Scope.**
- Add chart values for container `args` and a metrics `containerPort`.
- Add a metrics Service or PodMonitor so Prometheus can scrape it.

**Acceptance criteria.**
- With `prometheus.enabled`, the metric is scraped and `NautobotopSyncItemFailures` can
  fire on a deployed operator.

**Done.** Same setup as the kustomize config in `config/default` and
`config/prometheus`. Metrics are on when `metrics.enabled` or `prometheus.enabled` is
set; by default nothing changes. When on:

- the operator gets `--metrics-bind-address=:<metrics.port>` (8443) and
  `--metrics-secure=<metrics.secure>` (true), and a `metrics` container port;
- a `<fullname>-metrics` Service exposes the port;
- with `metrics.secure`, a ClusterRole and binding let the operator create
  TokenReviews and SubjectAccessReviews to check the caller's token;
- with `prometheus.enabled`, a ServiceMonitor scrapes over HTTPS with Prometheus's
  service-account token and skips certificate verification (the operator's certificate
  is self-signed).

Prometheus's service account must be allowed to GET `/metrics`; kube-prometheus-stack's
Prometheus ClusterRole already grants this, and that stack selects every ServiceMonitor
and PrometheusRule in the cluster. `helm lint` passes, and `helm template` renders the
expected objects for the default, `prometheus.enabled` and `metrics.secure: false`
setups; the default output is unchanged. To deploy it, set `prometheus.enabled: true` in
the deploy repo's `nautobotop/values.yaml`.
