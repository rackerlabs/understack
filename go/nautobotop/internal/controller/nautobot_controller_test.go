/*
Copyright 2025.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"github.com/prometheus/client_golang/prometheus/testutil"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	syncv1alpha1 "github.com/rackerlabs/understack/go/nautobotop/api/v1alpha1"
)

var _ = Describe("Nautobot Controller", func() {
	Context("When reconciling a resource", func() {
		const resourceName = "test-resource"
		const secretName = "nautobot-secret"
		const secretNamespace = "default"

		ctx := context.Background()

		typeNamespacedName := types.NamespacedName{
			Name:      resourceName,
			Namespace: "default", // TODO(user):Modify as needed
		}
		nautobot := &syncv1alpha1.Nautobot{}

		BeforeEach(func() {
			By("creating the referenced auth Secret")
			secret := &corev1.Secret{}
			secretKey := types.NamespacedName{Name: secretName, Namespace: secretNamespace}
			if err := k8sClient.Get(ctx, secretKey, secret); err != nil && errors.IsNotFound(err) {
				secret = &corev1.Secret{
					ObjectMeta: metav1.ObjectMeta{
						Name:      secretName,
						Namespace: secretNamespace,
					},
					Data: map[string][]byte{
						"username": []byte("admin"),
						"token":    []byte("test-token"),
					},
				}
				Expect(k8sClient.Create(ctx, secret)).To(Succeed())
			}

			By("creating the custom resource for the Kind Nautobot")
			err := k8sClient.Get(ctx, typeNamespacedName, nautobot)
			if err != nil && errors.IsNotFound(err) {
				secretNs := secretNamespace
				resource := &syncv1alpha1.Nautobot{
					ObjectMeta: metav1.ObjectMeta{
						Name:      resourceName,
						Namespace: "default",
					},
					Spec: syncv1alpha1.NautobotSpec{
						// nautobotSecretRef.Name is required by the CRD schema.
						NautobotSecretRef: syncv1alpha1.SecretKeySelector{
							Name:        secretName,
							Namespace:   &secretNs,
							UsernameKey: "username",
							TokenKey:    "token",
						},
					},
				}
				Expect(k8sClient.Create(ctx, resource)).To(Succeed())
			}
		})

		AfterEach(func() {
			// TODO(user): Cleanup logic after each test, like removing the resource instance.
			resource := &syncv1alpha1.Nautobot{}
			err := k8sClient.Get(ctx, typeNamespacedName, resource)
			Expect(err).NotTo(HaveOccurred())

			By("Cleanup the specific resource instance Nautobot")
			Expect(k8sClient.Delete(ctx, resource)).To(Succeed())

			By("Cleanup the referenced auth Secret")
			secret := &corev1.Secret{}
			secretKey := types.NamespacedName{Name: secretName, Namespace: secretNamespace}
			if err := k8sClient.Get(ctx, secretKey, secret); err == nil {
				Expect(k8sClient.Delete(ctx, secret)).To(Succeed())
			}
		})
		It("should successfully reconcile the resource", func() {
			By("Reconciling the created resource")
			controllerReconciler := &NautobotReconciler{
				Client: k8sClient,
				Scheme: k8sClient.Scheme(),
			}

			_, err := controllerReconciler.Reconcile(ctx, reconcile.Request{
				NamespacedName: typeNamespacedName,
			})
			Expect(err).NotTo(HaveOccurred())
			// TODO(user): Add more specific assertions depending on your controller's reconciliation logic.
			// Example: If you expect a certain status condition after reconciliation, verify it here.
		})

		It("should clear failure gauge series when the CR is disabled", func() {
			syncItemFailuresGauge.Reset()
			cr := &syncv1alpha1.Nautobot{}
			Expect(k8sClient.Get(ctx, typeNamespacedName, cr)).To(Succeed())
			cr.Spec.IsEnabled = false
			Expect(k8sClient.Update(ctx, cr)).To(Succeed())

			setSyncItemFailuresGauge(resourceName, "vlan", 2)
			setSyncItemFailuresGauge("other-cr", "vlan", 5)

			r := &NautobotReconciler{Client: k8sClient, Scheme: k8sClient.Scheme()}
			_, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: typeNamespacedName})
			Expect(err).NotTo(HaveOccurred())

			Expect(testutil.ToFloat64(syncItemFailuresGauge.WithLabelValues("other-cr", "vlan"))).To(Equal(5.0))
			Expect(testutil.CollectAndCount(syncItemFailuresGauge)).To(Equal(1))
			syncItemFailuresGauge.Reset()
		})

		It("should clear the failure count of a resource that is no longer configured", func() {
			syncItemFailuresGauge.Reset()
			DeferCleanup(syncItemFailuresGauge.Reset)

			// vlan had failing items while it was configured. The CR no longer
			// references any vlan ConfigMap, and every resource is up to date
			// (hash matches, interval not elapsed), so vlan is never synced
			// again to clear its own count.
			cr := &syncv1alpha1.Nautobot{}
			Expect(k8sClient.Get(ctx, typeNamespacedName, cr)).To(Succeed())
			for _, res := range (&NautobotReconciler{}).resourceConfigs(cr) {
				cr.SetSyncHash(res.name, computeHash(map[string]string{}))
			}
			cr.Status.LastSyncedAt = metav1.Now()
			cr.SetSyncItemFailures("vlan", 3)
			Expect(k8sClient.Status().Update(ctx, cr)).To(Succeed())
			setSyncItemFailuresGauge(resourceName, "vlan", 3)

			r := &NautobotReconciler{Client: k8sClient, Scheme: k8sClient.Scheme()}
			_, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: typeNamespacedName})
			Expect(err).NotTo(HaveOccurred())

			Expect(k8sClient.Get(ctx, typeNamespacedName, cr)).To(Succeed())
			Expect(cr.Status.Message).To(Equal("No changes detected"))
			Expect(cr.Status.SyncItemFailures).NotTo(HaveKey("vlan"))
			Expect(testutil.CollectAndCount(syncItemFailuresGauge)).To(Equal(0))
		})

		It("should clear failure gauge series when the CR no longer exists", func() {
			syncItemFailuresGauge.Reset()
			setSyncItemFailuresGauge("gone-cr", "device", 3)

			r := &NautobotReconciler{Client: k8sClient, Scheme: k8sClient.Scheme()}
			_, err := r.Reconcile(ctx, reconcile.Request{
				NamespacedName: types.NamespacedName{Name: "gone-cr", Namespace: "default"},
			})
			Expect(err).NotTo(HaveOccurred())
			Expect(testutil.CollectAndCount(syncItemFailuresGauge)).To(Equal(0))
		})
	})
})
