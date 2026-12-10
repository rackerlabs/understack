package controller

import (
	"context"
	"errors"
	"slices"
	"sort"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus/testutil"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	syncv1alpha1 "github.com/rackerlabs/understack/go/nautobotop/api/v1alpha1"
	"github.com/rackerlabs/understack/go/nautobotop/internal/nautobot/sync"
)

// orderedTestResources returns the controller's real resource list in its real
// dependency order, so these tests exercise the production dependency graph.
func orderedTestResources(t *testing.T) []resourceConfig {
	t.Helper()
	ordered, err := orderResources((&NautobotReconciler{}).resourceConfigs(&syncv1alpha1.Nautobot{}))
	if err != nil {
		t.Fatal(err)
	}
	return ordered
}

// dataFor returns a toSync map containing every named resource.
func dataFor(names ...string) map[string]map[string]string {
	toSync := make(map[string]map[string]string, len(names))
	for _, n := range names {
		toSync[n] = map[string]string{"data": n}
	}
	return toSync
}

func allNames(resources []resourceConfig) []string {
	names := make([]string, 0, len(resources))
	for _, r := range resources {
		names = append(names, r.name)
	}
	return names
}

func partialErr(resource string, items ...string) error {
	pe := &sync.PartialSyncError{Resource: resource}
	for _, item := range items {
		pe.Failures = append(pe.Failures, sync.ItemFailure{Item: item, Err: errors.New("400 Bad Request")})
	}
	return pe
}

// fakeRun returns a run func that records which resources ran and returns the
// error configured for each one.
func fakeRun(errs map[string]error) (func(resourceConfig, map[string]string) error, *[]string) {
	var ran []string
	return func(res resourceConfig, _ map[string]string) error {
		ran = append(ran, res.name)
		return errs[res.name]
	}, &ran
}

func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

// The case from review: a rejected vlanGroup must not let vlan (which would be
// created without its group) or prefix (which depends on vlan) run, while
// resources that do not depend on vlanGroup still sync.
func TestRunResourceSyncs_PartialFailureSkipsDependents(t *testing.T) {
	ordered := orderedTestResources(t)
	run, ran := fakeRun(map[string]error{"vlanGroup": partialErr("vlanGroup", "n11-21-network")})

	out := runResourceSyncs(context.Background(), ordered, dataFor(allNames(ordered)...), run)

	if out.abortErr != nil {
		t.Fatalf("unexpected abort: %v", out.abortErr)
	}
	if got := sortedKeys(out.skipped); !slices.Equal(got, []string{"prefix", "vlan"}) {
		t.Errorf("skipped = %v, want [prefix vlan]", got)
	}
	if !slices.Equal(out.skipped["vlan"], []string{"vlanGroup"}) || !slices.Equal(out.skipped["prefix"], []string{"vlan"}) {
		t.Errorf("unexpected skip reasons: %v", out.skipped)
	}
	for _, name := range []string{"vlan", "prefix"} {
		if slices.Contains(*ran, name) {
			t.Errorf("%s ran although a dependency failed", name)
		}
	}
	for _, name := range []string{"device", "cluster", "tenant", "rack", "namespace", "permissionGroup"} {
		if !slices.Contains(out.clean, name) {
			t.Errorf("%s does not depend on vlanGroup and should have synced; clean = %v", name, out.clean)
		}
	}
	if out.partial["vlanGroup"] != 1 || out.totalItemFailures() != 1 {
		t.Errorf("partial = %v", out.partial)
	}
}

// A failure high in the graph skips every transitive dependent and nothing else.
func TestRunResourceSyncs_SkipsTransitiveDependents(t *testing.T) {
	ordered := orderedTestResources(t)
	run, _ := fakeRun(map[string]error{"location": partialErr("location", "dc1")})

	out := runResourceSyncs(context.Background(), ordered, dataFor(allNames(ordered)...), run)

	wantSkipped := []string{"cluster", "device", "namespace", "prefix", "rack", "rackGroup", "vlan", "vlanGroup"}
	if got := sortedKeys(out.skipped); !slices.Equal(got, wantSkipped) {
		t.Errorf("skipped = %v, want %v", got, wantSkipped)
	}
	wantClean := []string{"clusterGroup", "clusterType", "deviceType", "locationTypes", "permissionGroup", "rir", "role", "tenant", "tenantGroup"}
	gotClean := slices.Clone(out.clean)
	sort.Strings(gotClean)
	if !slices.Equal(gotClean, wantClean) {
		t.Errorf("clean = %v, want %v", gotClean, wantClean)
	}
}

// A dependency that is not being synced this pass (its data is unchanged and
// it last synced cleanly) does not block its dependents.
func TestRunResourceSyncs_UnchangedDependencyDoesNotBlock(t *testing.T) {
	ordered := orderedTestResources(t)
	run, ran := fakeRun(nil)

	out := runResourceSyncs(context.Background(), ordered, dataFor("vlan", "prefix"), run)

	if !slices.Equal(*ran, []string{"vlan", "prefix"}) || len(out.skipped) != 0 {
		t.Errorf("ran = %v, skipped = %v; want vlan and prefix to run", *ran, out.skipped)
	}
}

// An infrastructure error stops the pass: nothing after it runs.
func TestRunResourceSyncs_InfraErrorAborts(t *testing.T) {
	ordered := orderedTestResources(t)
	infra := errors.New("401 Unauthorized")
	run, ran := fakeRun(map[string]error{"vlanGroup": infra})

	out := runResourceSyncs(context.Background(), ordered, dataFor(allNames(ordered)...), run)

	if !errors.Is(out.abortErr, infra) || out.abortedOn != "vlanGroup" {
		t.Fatalf("abortedOn = %q, abortErr = %v", out.abortedOn, out.abortErr)
	}
	if last := (*ran)[len(*ran)-1]; last != "vlanGroup" {
		t.Errorf("resources ran after the abort: %v", *ran)
	}
}

// Clean resources advance their hash; partially failed and skipped resources
// have it cleared so the next reconcile retries them even when their data is
// unchanged. Failure counts follow the same outcome.
func TestRecordSyncOutcome(t *testing.T) {
	cr := &syncv1alpha1.Nautobot{ObjectMeta: metav1.ObjectMeta{Name: "cr1"}}
	toSync := dataFor("tenant", "vlanGroup", "vlan")
	for name, data := range toSync {
		// Pretend each resource synced cleanly before with the same data.
		cr.SetSyncHash(name, computeHash(data))
	}
	cr.SetSyncItemFailures("tenant", 4) // tenant was failing and has recovered

	out := resourceSyncOutcome{
		clean:   []string{"tenant"},
		partial: map[string]int{"vlanGroup": 2},
		skipped: map[string][]string{"vlan": {"vlanGroup"}},
	}
	recordSyncOutcome(cr, out, toSync)

	if cr.GetSyncHash("tenant") != computeHash(toSync["tenant"]) {
		t.Error("clean resource should keep the hash of the data it synced")
	}
	for _, name := range []string{"vlanGroup", "vlan"} {
		if h := cr.GetSyncHash(name); h != "" {
			t.Errorf("%s hash = %q, want cleared", name, h)
		}
	}
	if got := cr.Status.SyncItemFailures; len(got) != 1 || got["vlanGroup"] != 2 {
		t.Errorf("SyncItemFailures = %v, want only vlanGroup=2", got)
	}

	// The cleared hashes are what make the next reconcile retry: with the same
	// data and the sync interval not elapsed, only the clean resource is skipped.
	r := &NautobotReconciler{}
	for name, wantSync := range map[string]bool{"tenant": false, "vlanGroup": true, "vlan": true} {
		d := r.shouldSync(metav1.Now(), time.Hour, computeHash(toSync[name]), cr.GetSyncHash(name))
		if d.ShouldSync != wantSync {
			t.Errorf("%s: next reconcile ShouldSync = %v, want %v", name, d.ShouldSync, wantSync)
		}
	}
}

// runPass simulates one reconcile on the real resource graph: the CR starts
// with the given failure counts in Status (already published, as the previous
// reconcile would have left them), every resource is synced with errs, and the
// gauge is published from Status as Reconcile does on exit.
func runPass(t *testing.T, prior map[string]int, errs map[string]error) *syncv1alpha1.Nautobot {
	t.Helper()
	ordered := orderedTestResources(t)
	names := allNames(ordered)
	cr := &syncv1alpha1.Nautobot{ObjectMeta: metav1.ObjectMeta{Name: "cr1"}}
	for name, count := range prior {
		cr.SetSyncItemFailures(name, count)
	}
	publishSyncItemFailures(cr, names)

	toSync := dataFor(names...)
	run, _ := fakeRun(errs)
	recordSyncOutcome(cr, runResourceSyncs(context.Background(), ordered, toSync, run), toSync)
	publishSyncItemFailures(cr, names)
	return cr
}

// assertFailures checks that Status.SyncItemFailures and the gauge for cr1 both
// hold exactly want.
func assertFailures(t *testing.T, cr *syncv1alpha1.Nautobot, want map[string]int) {
	t.Helper()
	if len(cr.Status.SyncItemFailures) != len(want) {
		t.Errorf("Status.SyncItemFailures = %v, want %v", cr.Status.SyncItemFailures, want)
	}
	// Count first: ToFloat64 on a missing series would create it.
	if n := testutil.CollectAndCount(syncItemFailuresGauge); n != len(want) {
		t.Errorf("gauge has %d series, want %d (%v)", n, len(want), want)
	}
	for name, count := range want {
		if cr.Status.SyncItemFailures[name] != count {
			t.Errorf("Status.SyncItemFailures[%s] = %d, want %d", name, cr.Status.SyncItemFailures[name], count)
		}
		if got := testutil.ToFloat64(syncItemFailuresGauge.WithLabelValues("cr1", name)); got != float64(count) {
			t.Errorf("gauge[%s] = %v, want %d", name, got, count)
		}
	}
}

// The gauge and Status.SyncItemFailures agree after every kind of pass, and a
// resource that was not attempted keeps its last known count.
func TestSyncItemFailuresLifecycle(t *testing.T) {
	cases := []struct {
		name  string
		prior map[string]int
		errs  map[string]error
		want  map[string]int
	}{
		{
			name:  "recovery clears the count",
			prior: map[string]int{"vlanGroup": 2},
			want:  map[string]int{},
		},
		{
			name: "partial failure records the count",
			errs: map[string]error{"vlanGroup": partialErr("vlanGroup", "a", "b")},
			want: map[string]int{"vlanGroup": 2},
		},
		{
			name:  "skipped resource keeps its last known count",
			prior: map[string]int{"vlan": 3},
			errs:  map[string]error{"vlanGroup": partialErr("vlanGroup", "n11-21-network")},
			want:  map[string]int{"vlanGroup": 1, "vlan": 3},
		},
		{
			// location runs before vlanGroup (a dependency) and recovers; vlan
			// and prefix depend on vlanGroup so they are never reached.
			name:  "infra abort keeps counts of resources it did not reach",
			prior: map[string]int{"location": 5, "vlan": 3, "prefix": 2},
			errs:  map[string]error{"vlanGroup": errors.New("503 Service Unavailable")},
			want:  map[string]int{"vlan": 3, "prefix": 2},
		},
		{
			name:  "resource type the operator no longer syncs is dropped",
			prior: map[string]int{"retiredType": 4},
			want:  map[string]int{},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			syncItemFailuresGauge.Reset()
			t.Cleanup(syncItemFailuresGauge.Reset)
			assertFailures(t, runPass(t, tc.prior, tc.errs), tc.want)
		})
	}
}

// After an operator restart the in-memory gauge is empty; publishing from the
// persisted Status restores it.
func TestPublishSyncItemFailures_RestoresGaugeAfterRestart(t *testing.T) {
	syncItemFailuresGauge.Reset()
	t.Cleanup(syncItemFailuresGauge.Reset)
	cr := &syncv1alpha1.Nautobot{ObjectMeta: metav1.ObjectMeta{Name: "cr1"}}
	cr.SetSyncItemFailures("vlan", 3)

	publishSyncItemFailures(cr, allNames(orderedTestResources(t)))

	assertFailures(t, cr, map[string]int{"vlan": 3})
}

func TestSyncStatusMessage(t *testing.T) {
	cases := []struct {
		name    string
		out     resourceSyncOutcome
		reports int
		want    string
	}{
		{"clean", resourceSyncOutcome{clean: []string{"vlan"}}, 0, "Sync Successful"},
		{"clean with report entries", resourceSyncOutcome{clean: []string{"vlan"}}, 1, "sync completed with some errors"},
		{
			"item failures only",
			resourceSyncOutcome{partial: map[string]int{"vlanGroup": 2, "tenant": 1}},
			3,
			"sync completed with 3 item failure(s) across 2 resource(s)",
		},
		{
			"item failures and skipped dependents",
			resourceSyncOutcome{
				partial: map[string]int{"vlanGroup": 1},
				skipped: map[string][]string{"vlan": {"vlanGroup"}, "prefix": {"vlan"}},
			},
			1,
			"sync completed with 1 item failure(s) across 1 resource(s); skipped prefix, vlan because a dependency failed",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := syncStatusMessage(tc.out, tc.reports); got != tc.want {
				t.Errorf("got %q, want %q", got, tc.want)
			}
		})
	}
}
