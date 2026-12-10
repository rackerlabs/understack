# GlanceImage Examples

Reference CRs for the `glanceImages` openstack-sync hook. **Nothing here is
applied.** The parent `kustomization.yaml` lists no `resources`, so a file here
only takes effect once it is copied into a deploy repo.

`glance_image_v1alpha1.yaml` shows every field, with notes on each. Its URL,
hash and ID are placeholders: replace all three before using it.

Publishing an image, the lifecycle states, and recovering from a failed import
or a hash mismatch are covered in `docs/operator-guide/openstack-glance.md`.

Editors pick up the published spec schema from the `yaml-language-server` line
at the top of the example. Kubernetes validates the full CR against the CRD in
`components/openstack-sync-operator/crds/` when ArgoCD applies it.
