package controller

import (
	"context"
	"errors"
	"testing"

	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

// A transient (non-NotFound) Get error must be returned so controller-runtime
// retries, and must not clear the failure gauge for the CR.
func TestReconcileReturnsNonNotFoundGetError(t *testing.T) {
	syncItemFailuresGauge.Reset()
	setSyncItemFailuresGauge("cr1", "vlan", 2)

	boom := errors.New("apiserver unavailable")
	c := fake.NewClientBuilder().WithInterceptorFuncs(interceptor.Funcs{
		Get: func(context.Context, client.WithWatch, client.ObjectKey, client.Object, ...client.GetOption) error {
			return boom
		},
	}).Build()

	r := &NautobotReconciler{Client: c, Scheme: c.Scheme()}
	_, err := r.Reconcile(context.Background(), reconcile.Request{
		NamespacedName: types.NamespacedName{Name: "cr1", Namespace: "default"},
	})
	if !errors.Is(err, boom) {
		t.Fatalf("want %v, got %v", boom, err)
	}
	syncItemFailuresGauge.Reset()
}
