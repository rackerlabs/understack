package nautobot_test

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	nb "github.com/nautobot/go-nautobot/v3"

	"github.com/rackerlabs/understack/go/nautobotop/internal/nautobot/client"
	"github.com/rackerlabs/understack/go/nautobotop/internal/nautobot/ipam"
	"github.com/rackerlabs/understack/go/nautobotop/internal/nautobot/syncerr"
)

// classifyCase is one service Create/Update call to drive through a fake
// Nautobot. Each resource adds its own cases in classification_<resource>_test.go.
type classifyCase struct {
	name string
	call func(c *client.NautobotClient) error
}

// assertServiceClassification drives each case through a real HTTP round trip
// (httptest) and checks the error type the sync layer will see: a Nautobot 4xx
// rejection must surface as a *DataError, while an auth failure must stay an
// infrastructure error. This guards the service boundary, which tests that
// build a DataError by hand cannot.
func assertServiceClassification(t *testing.T, cases []classifyCase) {
	t.Helper()

	statuses := []struct {
		code     int
		wantData bool
	}{
		{http.StatusBadRequest, true},
		{http.StatusUnprocessableEntity, true},
		{http.StatusForbidden, false}, // infra; 5xx is retried with backoff so 403 keeps the test fast
	}

	for _, st := range statuses {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(st.code)
			_, _ = w.Write([]byte(`{"detail":"rejected"}`))
		}))
		c, err := client.NewNautobotClient(srv.URL, "user", "token", 0)
		if err != nil {
			srv.Close()
			t.Fatal(err)
		}
		for _, tc := range cases {
			t.Run(tc.name+"/"+http.StatusText(st.code), func(t *testing.T) {
				err := tc.call(c)
				if err == nil {
					t.Fatal("expected an error, got nil")
				}
				if got := syncerr.IsDataError(err); got != st.wantData {
					t.Fatalf("status %d: IsDataError = %v, want %v (err: %v)", st.code, got, st.wantData, err)
				}
			})
		}
		srv.Close()
	}
}

func TestVlanServicesClassifyRealHTTPResponses(t *testing.T) {
	ctx := context.Background()
	assertServiceClassification(t, []classifyCase{
		{"vlangroup create", func(c *client.NautobotClient) error {
			_, err := ipam.NewVlanGroupService(c).Create(ctx, nb.VLANGroupRequest{Name: "x"})
			return err
		}},
		{"vlangroup update", func(c *client.NautobotClient) error {
			_, err := ipam.NewVlanGroupService(c).Update(ctx, "id", nb.VLANGroupRequest{Name: "x"})
			return err
		}},
		{"vlan create", func(c *client.NautobotClient) error {
			_, err := ipam.NewVlanService(c).Create(ctx, nb.VLANRequest{Name: "x"})
			return err
		}},
		{"vlan update", func(c *client.NautobotClient) error {
			_, err := ipam.NewVlanService(c).Update(ctx, "id", nb.VLANRequest{Name: "x"})
			return err
		}},
	})
}
