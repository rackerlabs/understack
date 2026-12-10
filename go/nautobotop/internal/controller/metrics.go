package controller

import (
	"slices"

	"github.com/prometheus/client_golang/prometheus"
	crmetrics "sigs.k8s.io/controller-runtime/pkg/metrics"

	syncv1alpha1 "github.com/rackerlabs/understack/go/nautobotop/api/v1alpha1"
)

// syncItemFailuresGauge tracks the number of individual items that failed to
// sync per resource type, labelled by Nautobot CR name and resource type. A
// non-zero value means some items were rejected by Nautobot (usually a data
// problem that a human must fix) while the rest still synced.
//
// The gauge mirrors Status.SyncItemFailures (see publishSyncItemFailures):
//   - a resource that syncs cleanly, or is no longer configured, has no series;
//   - a resource that was not attempted this pass (skipped because a dependency
//     failed, or not reached because the pass aborted on an infrastructure
//     error) keeps its last known count, since clearing it would look like a
//     recovery;
//   - all of a CR's series are removed when the CR is deleted or disabled.
//
// Metric: nautobotop_sync_item_failures{nautobot="<cr-name>",resource="<type>"}
var syncItemFailuresGauge = prometheus.NewGaugeVec(
	prometheus.GaugeOpts{
		Name: "nautobotop_sync_item_failures",
		Help: "Number of individual items that failed to sync per resource type " +
			"on the last attempt. Non-zero means some items were rejected by " +
			"Nautobot (typically a data problem requiring manual intervention). " +
			"Labelled by Nautobot CR name and resource type.",
	},
	[]string{"nautobot", "resource"},
)

func init() {
	// Register with the controller-runtime metrics registry so the metric is
	// exposed on the standard /metrics endpoint served by the operator manager.
	crmetrics.Registry.MustRegister(syncItemFailuresGauge)
}

// setSyncItemFailuresGauge sets the per-resource failure count gauge for the
// given Nautobot CR. A count of zero removes the series so recovered resource
// types no longer show (and any alert on them resolves).
func setSyncItemFailuresGauge(crName, resource string, count int) {
	if count <= 0 {
		syncItemFailuresGauge.DeleteLabelValues(crName, resource)
		return
	}
	syncItemFailuresGauge.WithLabelValues(crName, resource).Set(float64(count))
}

// publishSyncItemFailures makes the gauge match cr.Status.SyncItemFailures for
// every resource type the operator syncs. Deriving the gauge from Status, rather
// than setting both separately, keeps them in agreement and restores the gauge
// after an operator restart. Status entries for resource types the operator no
// longer syncs are dropped.
func publishSyncItemFailures(cr *syncv1alpha1.Nautobot, resources []string) {
	for name := range cr.Status.SyncItemFailures {
		if !slices.Contains(resources, name) {
			cr.SetSyncItemFailures(name, 0)
			setSyncItemFailuresGauge(cr.Name, name, 0)
		}
	}
	for _, name := range resources {
		setSyncItemFailuresGauge(cr.Name, name, cr.Status.SyncItemFailures[name])
	}
}

// deleteSyncItemFailureGauge removes every series for the given CR.
func deleteSyncItemFailureGauge(crName string) {
	syncItemFailuresGauge.DeletePartialMatch(prometheus.Labels{"nautobot": crName})
}
