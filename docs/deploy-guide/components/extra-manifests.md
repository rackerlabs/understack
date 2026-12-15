---
source_text: ArgoCD renders only the sources declared directly in the Application
  template.
deploy_overrides:
  helm:
    mode: none
  kustomize:
    mode: only_source
---

# extra-manifests

Site-supplied Kubernetes manifests that have no component of their own, such as a
`ClusterRoleBinding` that only some sites need.

## Deployment Scope

- Cluster scope: site
- Values key: `site.extra_manifests`
- ArgoCD Application template: `charts/argocd-understack/templates/application-extra-manifests.yaml`

## How ArgoCD Builds It

{{ component_argocd_builds() }}

## How to Enable

Enable this component under the scope that matches your deployment model:

```yaml title="$CLUSTER_NAME/deploy.yaml"
site:
  extra_manifests:
    enabled: true
```

## Deployment Repo Content

{{ secrets_disclaimer }}

The Application deploys `$CLUSTER_NAME/extra-manifests/` from the deployment
repository. The directory must contain a `kustomization.yaml`.

Required or commonly required items:

- `kustomization.yaml`: List the manifests to apply, or reference a shared base
  in the deployment repository so several sites can use the same files.

Constraints:

- Cluster-scoped resources are allowed by the `understack` AppProject.
- The Application targets the `kube-system` namespace. Namespaced resources
  that do not set `metadata.namespace` land there. Namespaced resources must
  set `metadata.namespace` to a namespace the `understack` AppProject permits.
- The Application prunes and self-heals. Resources applied by hand with the
  same name are adopted and overwritten to match Git.
