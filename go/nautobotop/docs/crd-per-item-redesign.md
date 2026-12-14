# Proposal: one Kubernetes object per Nautobot item

- **Status:** Draft
- **Date:** 2026-12-14
- **Scope:** `nautobotop` input and reconcile model. VlanGroup and Vlan are the first slice.

## Summary

Today `nautobotop` reads each resource type as a YAML list from a ConfigMap and
syncs every type in one pass, in a fixed dependency order. This proposal moves to
**one Kubernetes object per Nautobot item** (for example one `VlanGroup` object per
VLAN group), each reconciled on its own by a controller built from one generic
reconciler.

ConfigMaps stay the input for now. Each resource type moves over separately, and
ConfigMaps are removed only once every type has moved. Several fixes that don't
depend on the redesign can ship first (see [Phasing](#phasing)).

This reverses the "Why not a separate CRD per resource type" section of
[vlan-group-sync-resilience.md](vlan-group-sync-resilience.md). That section should
point here once this proposal is accepted.

## How data reaches the operator today

The data starts as YAML in the deploy repo (`undercloud-deploy`), not in the
ConfigMaps. The ConfigMaps are only how ArgoCD carries the YAML into the cluster.
Everything below was read from `undercloud-deploy` `origin/main` on 2026-12-14.

```mermaid
flowchart LR
  subgraph git["undercloud-deploy"]
    hw["hardware/vlan-groups/prod/vlan-groups.yaml<br/>+ kustomization.yaml (configMapGenerator)"]
    nb["rax-prod-global/nautobot/kustomization.yaml"]
    op["rax-prod-global/nautobotop/nautobotop.yaml<br/>(Nautobot CR)"]
    site["rax-prod-dfw3/openstack/kustomization.yaml"]
  end
  subgraph global["global cluster"]
    cm["ConfigMap vlan-groups<br/>namespace nautobot"]
    cr["Nautobot CR nautobot-prod"]
    ctl["nautobotop"]
  end
  subgraph sitec["site cluster rax-prod-dfw3"]
    cm2["ConfigMap vlan-groups<br/>namespace openstack"]
  end
  hw --> nb -- "nautobot app" --> cm
  op -- "nautobotop app" --> cr
  cr -- "vlanGroupRef" --> cm
  cm -- "watch (#2194)" --> ctl --> nautobot["Nautobot API"]
  hw --> site -- "site app" --> cm2
```

- Each type has one list file and a `configMapGenerator` with a fixed name under
  `hardware/<type>/<env>/`.
- `rax-<env>-global/nautobot/kustomization.yaml` includes those directories, so the
  **nautobot** ArgoCD app creates the ConfigMaps in namespace `nautobot`. The
  nautobotop directory holds only the `Nautobot` CR, the token secret and Helm values.
- The CR refers to each ConfigMap by name and namespace.

### Findings

| Finding | Evidence | Why it matters |
|---|---|---|
| No environment syncs VLANs | `vlanRef` is not set in prod, staging or dev; `hardware/` has no `vlans/` directory | VlanGroup is live everywhere. Vlan can be designed without migrating any data. |
| Every VLAN group carries its Nautobot `id` | All 68 prod items have `id` | New objects can take over existing Nautobot objects instead of creating duplicates. |
| Data sets are small | Prod: 68 VLAN groups, 99 racks, 4 prefixes, 1 location | One object per item is no concern for etcd or ArgoCD. |
| Many names are not valid object names | 50 of 68 prod VLAN group names contain `/` (for example `g6-5/g6-6-network`); 2 of 14 staging names have capitals; dev is clean | Objects need a cleaned-up `metadata.name`, with the real name in the spec. |
| The same files also go to site clusters | `rax-prod-dfw3/openstack`, `rax-staging-iad3-staging/openstack` and `rax-dev-iad3-dev/openstack` include `hardware/vlan-groups/<env>/` | Nothing reading that copy was found in understack or undercloud-deploy. A format change would break any reader that exists. |
| Schemas exist but aren't checked | understack has `schema/hardware/*.schema.json` for every synced type, including `vlan-groups` and `vlans`. undercloud-deploy's `.pre-commit-config.yaml` checks only device types, flavors and runbooks. | Bad input is found by the operator at sync time instead of on the PR. |
| Permission groups are dev-only | Only dev sets `permissionGroupRef` | Lowest priority to migrate. |

## Problems with the current design

1. **A failure blocks whole types.** When one VLAN group is rejected, the whole
   `vlan` type and everything depending on it (`prefix`) is skipped, including items
   whose own VLAN group is fine. The controller can't tell which VLANs use which group.
2. **Failures are hard to see.** A rejected item is one entry in the
   `NautobotStatusReport` on the single `Nautobot` CR, and the gauge
   `nautobotop_sync_item_failures` counts per type, not per item.
3. **An unknown reference in a VLAN aborts the whole pass.** In
   `internal/nautobot/sync/vlan.go` (lines 90, 107 and 115), a missing status, role or
   location returns a plain error. `SyncItems` treats anything that isn't a
   `DataError` as an infrastructure failure, so one typo stops the VLAN loop, skips
   pruning, and aborts every type after `vlan`.
4. **Missing references are silently dropped elsewhere.** A VLAN group with an unknown
   location, or a VLAN with an unknown VLAN group, tenant or tag, is sent with that
   field empty instead of failing.
5. **Deletion is by absence.** Removing a line from the YAML deletes the object in
   Nautobot on the next sync, if the operator created it.
6. **No dedicated access control.** Anyone who can edit ConfigMaps in namespace
   `nautobot` can change Nautobot data.

## Goals

- A rejected or invalid item affects only that item and the items that reference it.
- Each item shows its own state (`Ready`, `Rejected`, `Waiting`) in `kubectl get`.
- Nothing is deleted from Nautobot unless its object is deleted.
- Invalid input is rejected when it's applied, not at sync time.
- People keep editing the same YAML files in `undercloud-deploy`.
- Only one path writes a given type at any time during the migration.

## Non-goals

- Replacing ConfigMaps for every type at once. ConfigMaps stay the input until each
  type is migrated.
- Reducing Nautobot API calls. Reconciling per object means more calls and no
  per-pass lookup cache; this is accepted.

## Proposed design

### Objects

One kind per resource type, in the existing `sync.rax.io` group. The spec fields match
today's models (`internal/nautobot/models`). Kind names, `*Ref` field names and
conditions below are proposals.

```yaml
apiVersion: sync.rax.io/v1alpha1
kind: VlanGroup
metadata:
  name: g6-5-g6-6-network        # cleaned-up name, see below
spec:
  nautobotRef: nautobot-prod      # which Nautobot instance (connection and secret)
  id: 847e6219-5e79-4952-9d39-00f0f1c1b195   # adopt the existing Nautobot object
  name: g6-5/g6-6-network         # real Nautobot name
  locationRef: iad3
  range: "1800-3799"
  ucvniGroup: spine501-11.iad3
status:
  nautobotID: 847e6219-5e79-4952-9d39-00f0f1c1b195
  observedGeneration: 3
  conditions:
    - type: Ready
      status: "True"
      reason: Synced
```

A `Vlan` refers to its group by object name with `vlanGroupRef`, and to role, location,
tenant and status the same way.

The `Nautobot` CR keeps only the connection: `nautobotServiceRef`,
`nautobotSecretRef`, `syncIntervalSeconds` and similar. Its `*Ref` data fields are
removed type by type as each type migrates.

### Reconciling one object

```mermaid
flowchart LR
  start["Reconcile"] --> del{"Being deleted?"}
  del -- yes --> fin["Delete in Nautobot<br/>(only if the operator created it)<br/>then remove finalizer"]
  del -- no --> refs{"All references<br/>exist and Ready?"}
  refs -- no --> wait["Ready=False<br/>reason WaitingForVlanGroup, …<br/>nothing written"]
  refs -- yes --> find["Find in Nautobot by status.nautobotID,<br/>else adopt by spec.id"]
  find --> write["Create or update<br/>(skip if unchanged)"]
  write --> cls{"Classify(resp)"}
  cls -- ok --> ready["Ready=True<br/>store nautobotID"]
  cls -- "400 404 409 422" --> rej["Ready=False<br/>reason Rejected"]
  cls -- "401 403 5xx, no response" --> err["return error<br/>(backoff)"]
  ready -. "wakes objects that reference it" .-> refs
```

- **Finalizer.** Set on first reconcile. Deletion keeps today's ownership check
  (`IsCreatedByUser`), so objects created by hand in Nautobot are never deleted.
- **References replace the global order.** The `dependsOn` list in
  `nautobot_controller.go` goes away. An object whose references aren't Ready waits,
  and an index on each `*Ref` field requeues it when the referenced object becomes
  Ready.
- **Classification is reused.** `syncerr.Classify` and the service-layer `DataError`
  wrapping from #2558 stay as they are.
- **Lookups must surface their own errors.** Today `GetByName` returns an empty object
  on any API error, so a 5xx looks like "not found". Before "not found" can mean
  `Waiting`, the lookups must return infrastructure errors separately.

### One generic reconciler

The create, update, adopt, finalizer and status flow is written once with Go
generics, as `SyncItems` is today. Each kind provides:

- how to build its Nautobot request from the spec,
- which references it has,
- its Nautobot service (create, update, get, destroy).

Each kind's controller sets `MaxConcurrentReconciles` so a large change doesn't send
every request to Nautobot at once.

### Status, metrics and alerts

- `kubectl get vlangroups` shows `READY` and `REASON` columns for each object.
- `nautobotop_sync_item_failures{resource}` is replaced by a count of objects that are
  not Ready, by kind and reason. `NautobotopSyncItemFailures` is updated to match.
- The `NautobotStatusReport` blob on the `Nautobot` CR is no longer needed for
  migrated kinds.

### Delivering the objects from git

Kustomize's `configMapGenerator` can't turn one list into many objects, so a small
data chart does the split. It follows the same pattern as the tenant-alerting ADR: a
platform chart, with the data passed in from the deploy repo as value files.

```mermaid
flowchart LR
  file["hardware/vlan-groups/prod/vlan-groups.yaml<br/>vlanGroups: [...]"] -- valueFiles --> chart["data chart<br/>one VlanGroup per item"]
  chart -- "nautobotop app" --> objs["VlanGroup objects (68)"]
  objs --> ctl["VlanGroup controller"] --> nautobot["Nautobot API"]
```

Changes this needs:

| Change | Why |
|---|---|
| Add one top-level key (`vlanGroups:`) to each list file | Helm values must be a map; today the files are bare lists. The items don't change. |
| Clean up `metadata.name` | Lowercase, replace characters that aren't allowed with `-`, and fail the render if two names clash. The real name goes in `spec.name`. |
| Add the chart as a source of the nautobotop ArgoCD app | It renders the objects next to the `Nautobot` CR. |
| Stop including `hardware/vlan-groups/<env>` in `rax-<env>-global/nautobot` | Otherwise the old ConfigMap keeps being created. |
| Remove `vlanGroupRef` from the `Nautobot` CR | Only one path writes VLAN groups. |

The alternative is for people to write one manifest per item in git. That needs no
chart but changes how the data is edited, so it isn't proposed.

## The same failure, before and after

Nautobot rejects a range change on `n11-21-network` with a 400.

| Object | Today | Proposed |
|---|---|---|
| VLAN group `n11-21-network` | rejected | `Ready=False`, `Rejected` |
| VLAN group `n11-22-network` | synced | `Ready=True` |
| VLAN on `n11-21-network` | skipped (whole type) | `Ready=False`, `WaitingForVlanGroup` |
| VLAN on `n11-22-network` | skipped (whole type) | `Ready=True` |
| Prefix on each VLAN | skipped (whole type) | waits only on the VLAN it uses |

## Phasing

**Phase 0: independent fixes, ConfigMaps unchanged**

1. Wire `schema/hardware/*.schema.json` into undercloud-deploy's
   `.pre-commit-config.yaml` for every synced type.
2. Make the lookups in `vlan.go` return infrastructure errors separately, then wrap
   "not found" in `syncerr.NewDataError` so an unknown reference skips one VLAN instead
   of aborting the pass.
3. Find out whether anything reads the `vlan-groups` copy in namespace `openstack` on
   site clusters. If nothing does, remove the include from the three site
   kustomizations.

**Phase 1: VlanGroup and Vlan**

1. Add the `VlanGroup` and `Vlan` kinds, the generic reconciler and the data chart.
2. Migrate VLAN groups in dev, then staging, then prod. In each environment, apply the
   objects and remove `vlanGroupRef` from the `Nautobot` CR in the same change.
3. Check every object is `Ready` before moving to the next environment.
4. Vlan needs no migration because no environment uses it.

**Phase 2: remaining types**

Migrate parents before children so references resolve from the start: location types,
locations, rack groups, racks, device types, namespaces, prefixes, then permission
groups.

**Phase 3: clean-up**

Remove the ConfigMap `*Ref` fields, the ConfigMap watch, the `dependsOn` ordering and
the per-type `SyncAll` code in `internal/nautobot/sync/` from the operator. The
Nautobot service packages (`ipam`, `dcim` and so on) stay.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Keep ConfigMaps, add schema checks only | Fixes validation but not blast radius, per-item status or deletion by absence. Its schema part is phase 0 of this proposal. |
| One list object per type (for example `VlanGroupSet` with `spec.items[]`) | Keeps one controller and the global order, but failures stay per list and deletion stays by absence. |
| Per-item objects written by hand in git | No chart needed, but changes how people edit the data. |

## Open questions

- **Retrying `Rejected` objects:** only when the spec changes, or also on a slow timer,
  since a fix made directly in Nautobot can make the same request succeed.
- **Scope:** the `Nautobot` CR is cluster-scoped. Should item objects be namespaced,
  which allows per-namespace RBAC, or cluster-scoped to match?
- **Concurrency:** the `MaxConcurrentReconciles` value for each kind.
- **Metric shape:** label names and whether the alert fires per kind or per object.
- **Site-cluster copies:** the outcome of phase 0 step 3 decides whether the list file
  format can change freely.
