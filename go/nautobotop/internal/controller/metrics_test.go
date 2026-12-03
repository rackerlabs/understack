package controller

import (
	"testing"

	"github.com/prometheus/client_golang/prometheus/testutil"
)

func TestSetSyncItemFailuresGauge(t *testing.T) {
	syncItemFailuresGauge.Reset()

	setSyncItemFailuresGauge("cr1", "vlan", 3)
	if got := testutil.ToFloat64(syncItemFailuresGauge.WithLabelValues("cr1", "vlan")); got != 3 {
		t.Fatalf("want 3, got %v", got)
	}

	// zero removes the series entirely
	setSyncItemFailuresGauge("cr1", "vlan", 0)
	if n := testutil.CollectAndCount(syncItemFailuresGauge); n != 0 {
		t.Fatalf("want 0 series after zero, got %d", n)
	}
}

func TestDeleteSyncItemFailureGauge(t *testing.T) {
	syncItemFailuresGauge.Reset()

	setSyncItemFailuresGauge("cr1", "vlan", 1)
	setSyncItemFailuresGauge("cr1", "device", 2)
	setSyncItemFailuresGauge("cr2", "vlan", 4)

	deleteSyncItemFailureGauge("cr1")

	if n := testutil.CollectAndCount(syncItemFailuresGauge); n != 1 {
		t.Fatalf("want 1 series left (cr2), got %d", n)
	}
	if got := testutil.ToFloat64(syncItemFailuresGauge.WithLabelValues("cr2", "vlan")); got != 4 {
		t.Fatalf("cr2 series should be untouched, got %v", got)
	}
}
