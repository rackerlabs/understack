# Infrastructure Inventory

UnderStack keeps an inventory of its physical infrastructure in [Nautobot](../deploy-guide/components/nautobot.md): sites, racks, devices, interfaces, cables, IP space, VLANs and VNIs, and how they connect. This page describes how that inventory is built and kept current. It covers where each kind of data is authored, how it reaches Nautobot, and how site clusters consume it. It is written for engineers working on the platform.

Other data in the system, such as images, flavors, tenant workloads, secrets and telemetry, is out of scope.

## Principles

- **One Nautobot for every site.** The Global cluster runs a single Nautobot that holds every site, rack, IP range, VLAN group and VNI range, plus every device and interface discovered in any site.
- **Every object has exactly one authoritative writer.** Intent is authored in Git. Observed state is written by the OpenStack service that owns it. Nautobot is the place where both meet, not a place where people edit data by hand. (UCVNI groups don't follow this path yet. See [Not yet implemented](#not-yet-implemented).)
- **Sites consume, they do not invent.** A site cluster reads the parts of Nautobot that apply to it (its racks, its prefixes) and turns them into OpenStack resources.
- **Converge, don't assume delivery.** Every path is event driven for speed and has a periodic reconcile behind it, so a component that was down catches up when it returns.

## Overview

![Infrastructure inventory overview](../assets/diagrams/infrastructure-inventory-overview.svg)

Solid arrows are in place today. Dashed arrows are the target design and are described under [Not yet implemented](#not-yet-implemented).

There are three paths:

1. **GitOps to Nautobot.** Intent goes from the deploy repository into Nautobot.
2. **OpenStack to Nautobot.** Observed state from each site goes into Nautobot.
3. **Nautobot to the site.** Each site reads its slice of Nautobot and creates the matching Neutron resources.

## Who owns what

| Data | Authoritative source | Path into Nautobot |
|------|----------------------|--------------------|
| Locations (sites), rack groups, racks | Deploy repository | Nautobot Operator |
| Device types | Deploy repository | Nautobot Operator |
| VLAN groups, VLANs | Deploy repository | Nautobot Operator |
| Namespaces, RIRs, prefixes | Deploy repository | Nautobot Operator |
| UCVNI groups (VNI ranges) | Deployment-specific tooling | Not the Nautobot Operator yet. The operator only links each VLAN group to an existing UCVNI group by name. |
| Roles, cluster types and groups, tenant groups | Deploy repository | Nautobot Operator |
| Tenants | Keystone projects | Oslo events |
| Devices (servers) | Ironic nodes | Oslo events |
| Interfaces and cables | Ironic ports and port groups, LLDP from inspection | Oslo events |
| UCVNIs | Neutron networks | Oslo events |
| Tenant IPAM namespaces and prefixes | Neutron subnets | Oslo events |

If a value in Nautobot disagrees with its authoritative source, the source wins and the next reconcile overwrites Nautobot. To change a value, change it at the source. Deletions are the exception for data that comes from OpenStack. See [Missed deletions](#missed-deletions).

## GitOps to Nautobot

The deploy repository holds intent as YAML in ConfigMaps. ArgoCD on the Management cluster applies them to the Global cluster. There the [Nautobot Operator](../operator-guide/nautobotop.md) syncs them into Nautobot through its API.

The operator hashes each ConfigMap and syncs immediately when the content changes. It also re-runs a full sync every `syncIntervalSeconds`, which corrects drift from edits made directly in Nautobot.

## OpenStack to Nautobot

Ironic, Neutron and Keystone publish Oslo notifications to RabbitMQ when their resources change. Argo Events consumes them, and the `openstack-oslo-event` workflow writes the change into Nautobot. The complete list of events is in [OpenStack to Nautobot Synchronization](../operator-guide/openstack-nautobot-sync.md).

### Node enrollment

Enrollment is the main way devices get into Nautobot. Nobody creates server devices by hand. They appear because Ironic knows about them.

![Bare metal node enrollment sequence](../assets/diagrams/node-enrollment-flow.svg)

1. The `enroll-server` workflow is submitted with a BMC IP address.
2. The workflow sets the standard BMC credentials and reads chassis information (manufacturer, model, serial).
3. It finds or creates the Ironic node and runs inspection. Inspection records LLDP neighbours for each port.
4. Ironic emits `baremetal.node.*` and `baremetal.port.*` events. The event workflow creates or updates the Nautobot device, with its location, rack, serial, status and tenant. It also creates the interfaces and the cables to the switch ports learned from LLDP.
5. The workflow runs the post-inspection runbooks and provides the node. `baremetal.node.provision_set.end` updates the device status and inspection data in Nautobot.

## Nautobot to the site

A site cluster reads the parts of Nautobot that apply to it and creates Neutron resources. Two components do this:

- [openstack-sync](../deploy-guide/components/openstack-sync-operator.md) is a set of shell-operator hooks. Each hook reconciles one CRD into one kind of OpenStack resource. A hook runs whenever its CR changes, and also on a schedule (hourly by default).
- The `neutron-post-deploy` Job is an Ansible playbook that ArgoCD runs as a PostSync hook every time it syncs Neutron.

![Site network reconcile](../assets/diagrams/site-network-reconcile.svg)

### Address scopes and subnet pools

A `NeutronSubnetPool` CR in the deploy repository holds the pool's **policy**: its name, address scope, prefix-length bounds and sharing. It refers to the Nautobot prefixes that supply the pool's **CIDRs** by UUID.

When the hook runs, it:

1. loads each referenced prefix from Nautobot
2. checks it against the CR's guardrails (namespace, location, status, type and tags), with the location defaulting to the cluster's own site
3. creates or adopts the address scope
4. creates or updates the subnet pool with the resolved CIDRs

Nautobot owns only the CIDRs, because IP allocation is Nautobot's job. To grow a pool, allocate a new prefix in Nautobot (through the deploy repository) and add its UUID to the CR.

### Network segment ranges

A site has two kinds of segment range.

**The VXLAN range.** Each site's location has one UCVNI group in Nautobot that holds its VNI range. The `neutron-post-deploy` Job looks up the UCVNI group for the site's region and creates a shared Neutron `vxlan` segment range with the same name and bounds. If a range with that name already exists, the Job checks that it still matches and fails if it doesn't.

**VLAN ranges.** Each rack's VLAN group maps to one physical network (physnet) and one Neutron VLAN segment range. A `NeutronSegmentRange` CR declares the physnet and the minimum and maximum VLAN IDs. The openstack-sync hook finds, adopts or creates the matching Neutron range. It never deletes a range, because ranges are shared infrastructure that an operator has to drain first.

## Consistency and recovery

The design aims for continuous convergence, not reliable delivery of every single event. Each path has a periodic reconcile behind it:

| Path | Fast path | Backstop |
|------|-----------|----------|
| GitOps → Nautobot | Nautobot Operator on ConfigMap hash change | Full sync every `syncIntervalSeconds` |
| OpenStack → Nautobot | Oslo event → `openstack-oslo-event` | `resync-nautobot` CronWorkflow, daily at 02:00 UTC (Keystone, Neutron, Ironic) |
| Nautobot → Neutron subnet pools, VLAN ranges | openstack-sync hook on CR change | openstack-sync hook schedule (`SYNC_CRONTAB`, hourly by default) |
| Nautobot → Neutron VXLAN range | `neutron-post-deploy` Job on ArgoCD sync | None. It runs again on the next ArgoCD sync of Neutron. |

In practice:

- **Nautobot or the Global cluster is down.** Sites keep running with the Neutron resources they already have. Oslo events processed during the outage fail. The nightly resync repairs Nautobot afterwards, and openstack-sync retries on its next scheduled run. A `neutron-post-deploy` run that fails during the outage isn't retried until the next ArgoCD sync of Neutron.
- **A site is down.** Nautobot keeps the last state that site reported. When the site returns, its openstack-sync hooks reconcile from the current CRs and Nautobot data.
- **An event was lost or failed.** If it was a create or update, the next resync corrects Nautobot. You can also run the resync on demand. See [OpenStack to Nautobot Synchronization](../operator-guide/openstack-nautobot-sync.md). If it was a deletion, the resync doesn't help. See below.

### Missed deletions

The resync is not a full reconcile. The Keystone, Neutron and Ironic resyncs walk the resources that still exist in OpenStack and create or update their Nautobot records. They never remove a Nautobot record whose OpenStack resource is gone. Only the delete notification does that.

If a delete notification is lost, for example because Nautobot was down when the project, network, subnet, node or port was deleted, the stale record stays in Nautobot indefinitely. Clean it up separately:

- For tenants and networks, `python/diff-nautobot-understack` compares Keystone projects with Nautobot tenants, and Neutron networks with UCVNIs and namespaces, so you can find the stale records.
- For devices and interfaces there is no comparison tool yet. Compare Ironic nodes and ports with Nautobot devices and interfaces at that location.

Then delete the stale records in Nautobot.

The GitOps path doesn't have this gap. The Nautobot Operator removes objects that are no longer in its ConfigMaps.

## Not yet implemented

These are part of the target design but are not in place today:

- **UCVNI groups in GitOps.** The Nautobot Operator doesn't manage UCVNI groups and their VNI ranges, so each deployment creates them with its own tooling. The target is to author them in the deploy repository and sync them with the Nautobot Operator, like VLAN groups.
- **VLAN segment ranges from Nautobot.** `NeutronSegmentRange` CRs currently carry literal physnet and VLAN bounds. The target is for the site to derive them from each rack's VLAN group in Nautobot, the way subnet pools derive their CIDRs from prefixes.
- **A periodic backstop for the VXLAN range.** The `neutron-post-deploy` Job runs only when ArgoCD syncs Neutron.
- **Pruning in the OpenStack resync.** The resync should also remove Nautobot records whose OpenStack resource no longer exists, so a missed deletion converges like everything else.
- **undersync reading from Nautobot.** The target is for switch configuration to be rendered from Nautobot's intended state, which closes the loop from Git through Nautobot to the network fabric.

## Editing the diagrams

The diagrams are written in [D2](https://d2lang.com). The `.d2` source is next to each `.svg` in `docs/assets/diagrams/`. After editing a `.d2` file, regenerate the SVGs and commit both:

```bash
make docs-diagrams
```
