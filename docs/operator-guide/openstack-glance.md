# Glance

Glance images can be managed declaratively with `GlanceImage` custom
resources, reconciled by the `glanceImages` hook of the
[openstack-sync operator](../deploy-guide/components/openstack-sync-operator.md).
A `GlanceImage` CR says which image ID to use, where Glance should fetch the
data from, the sha512 the data must have, and the image's metadata and
lifecycle.

The same CR can be applied at every site. Each site's operator creates the
image in its own Glance, under the same ID, and only makes it usable once the
data Glance stored is verified against the hash.

## Enabling image management

The `glanceImages` hook is off by default. To turn it on for a site:

1. **Pin an operator image that has the hook.** The site's
   `openstack-sync-operator` image must include `/hooks/glance_images.py`. If
   it doesn't, the operator pod fails at startup in its `verify-hooks` check.
2. **Enable the hook** in the deploy repo:

    ```yaml title="$CLUSTER_NAME/openstack-sync-operator/values.yaml"
    plugins:
      glanceImages: true
    ```

    See [Hook Enablement](../deploy-guide/components/openstack-sync-operator.md#hook-enablement)
    for what the chart renders when a hook is enabled.

3. **Check Glance can do web-download imports.** The chart in
   `components/glance/` leaves Glance's import settings at their upstream
   defaults, which is what the hook needs. Check them if a site overrides
   `conf.glance`:
    - `[DEFAULT] enabled_import_methods` must include `web-download`
      (default: `glance-direct`, `web-download`, `copy-image`). The hook
      checks this before every sync and fails with `ImportMethodDisabled`
      if it is missing.
    - `[DEFAULT] hashing_algorithm` must be `sha512` (the default), or
      no image can be verified.
    - The Glance API pods need outbound access to the image URLs, within
      Glance's [import filtering options][web-download-config] (by default
      `http` and `https` on ports 80 and 443 only).
    - web-download writes the whole image to Glance's staging store before
      importing it. In this chart that is the `volume_staging` volume (20Gi
      by default), so an image larger than it cannot be imported.
4. **Give the CRs credentials.** `spec.cloudCredentialsRef` names a Secret
   with a `clouds.yaml`, as for the other openstack-sync CRs. Images are
   owned by that cloud's project. Glance's default policy only allows an
   admin to make an image `public`, so CRs with `visibility: public` need
   admin credentials.

Applying `GlanceImage` CRs does nothing until the hook is enabled. The CRs
themselves are deployed by the
[openstack-sync-plugins](../deploy-guide/components/openstack-sync-plugins.md)
Application; see [Publishing an image](#publishing-an-image).

## How a sync works

The hook never moves image data itself. It asks Glance to fetch the URL with
Glance's [web-download import method][import], then checks back on later runs:

1. **No image with `spec.id` yet.** The hook creates the image record as
   `private` and hidden (`os_hidden`), then starts the web-download import. The
   CR reports `Progressing`.
2. **Import running.** The CR stays `Progressing`. The hook checks again on the
   next resync (every five minutes by default).
3. **Import finished.** Glance computes a sha512 of the data as it stores it
   (`os_hash_value`). The hook compares that to `spec.content.hash`:
    - **Match:** the image gets its real `visibility`, `lifecycle`, name,
      tags and properties, and the CR reports `Synced` with
      `status.hashVerified: true`.
    - **Mismatch:** the image is hidden and deactivated so nothing boots it,
      and the CR fails with reason `ImageHashMismatch`. See
      [When the hash does not match](#when-the-hash-does-not-match).
4. **Later edits.** Changes to metadata, properties, tags, visibility or
   lifecycle are applied on the next sync. The ID and `spec.content` cannot be
   changed; the API server rejects the edit.

The image stays private until it is verified because image IDs are the same at
every site. A public image would be bootable by a known ID the moment its
import finished, before anyone had checked its data.

```bash
kubectl -n openstack get glanceimages
kubectl -n openstack get glanceimage ubuntu-2404-20260101 -o yaml
```

## Image lifecycle

`spec.lifecycle` takes an image out of use in steps, without deleting it. Every
state can be changed back; leaving `retired` [reactivates][reactivate] the image.

| Lifecycle | Listed | Bootable | In Glance | Use it when |
|-----------|--------|----------|-----------|-------------|
| `active` (default) | Yes | Yes | `os_hidden=false` | Normal use |
| `deprecated` | Yes | Yes | plus `understack_lifecycle=deprecated` | A replacement exists, but the old image should keep showing up |
| `hidden` | No | Yes, by ID | [`os_hidden=true`][create-image] | A newer build replaced it; rebuilds, Ironic `driver_info` and pinned IDs keep working |
| `retired` | No | No | `os_hidden=true`, [deactivated][deactivate] | It must not be used again. Running servers are unaffected; new boots and rebuilds fail |

Every managed image carries `understack_lifecycle`, so each state can be listed:

```bash
openstack image list --property understack_lifecycle=deprecated
openstack image list --hidden
```

### Replacing an image with a newer build

Image data never changes under an ID, so a new build is a new CR:

1. Add a CR for the new build with a new `spec.id`. Give it the same
   `spec.name` if users should keep finding "the" image by that name; Glance
   allows duplicate names.
2. Once the new CR is `Synced`, set the old CR to `deprecated` or `hidden`.
3. Later, when nothing should use it, set it to `retired`.

## Deleting images

The operator never deletes an image. Deleting a `GlanceImage` CR leaves its
image in Glance, unmanaged, and the `PRUNE` setting has no effect for this hook.
Use `retired` instead.

The reason is that a deleted image's ID is gone for good. Glance soft-deletes
images and keeps the ID reserved, so a new image with that ID is refused. Only
`glance-manage db purge_images_table` frees it. That command affects every
deleted image in the database and cannot target one, and Glance warns against
it because services that cache images by ID can serve the old data under the
reused ID. See Glance's [database maintenance guide][purge-images] before you
consider it. Treat a deleted ID as burned.

## Publishing an image

1. **Pick a pinned URL**, never a `current` or `latest` link: every site
   fetches it, possibly months later.
2. **Check the file and compute its sha512.** Download it, check it against
   the checksum its publisher provides (often sha256), then compute the
   sha512 that goes in the CR:

    ```bash
    sha512sum ubuntu-24.04-server-cloudimg-amd64.img
    ```

    [understack-images](https://github.com/rackerlabs/understack-images)
    releases (the ESP and the IPA kernel and initramfs) publish a `SHA512SUMS`
    asset; verify it with
    `gh attestation verify SHA512SUMS -R rackerlabs/understack-images` and copy
    the hash. The operator never fetches checksum files itself.

3. **Generate the ID once.** `uuidgen | tr A-Z a-z`. Every site uses this
   value.
4. **Write the CR.** Start from
   `components/openstack-sync-plugins/glance-images/examples/glance_image_v1alpha1.yaml`.
   Quote the hash value: unquoted, a digest that happens to be all digits, or
   digits around one `e`, parses as a number.
5. **Add it to the deploy repo.** CRs that every site should have belong in a
   shared kustomize component that each site's
   `<site>/openstack-sync-plugins/kustomization.yaml` includes. Site-only
   images go in that site's directory.

### Adopting an existing image

A CR whose `spec.id` matches an image that already exists, for example one
uploaded before this hook was in use, adopts it. The hook marks the image as
managed, checks its stored sha512 against the CR, and converges its metadata.
No data is downloaded again.

If the formats differ the CR fails with `ImageContentMismatch`. If the hash
differs it fails with `ImageHashMismatch` and, unlike an image the operator
created, the adopted image is left untouched: it may be in use, and the likelier
mistake is the hash in the new CR.

## Troubleshooting

A failed CR names a reason in its `Ready` condition:

```bash
kubectl -n openstack get glanceimage <name> \
  -o jsonpath='{.status.conditions[?(@.type=="Ready")].reason}{"\n"}{.status.message}{"\n"}'
```

| Reason | Meaning | What to do |
|--------|---------|------------|
| `ImportFailed` | The web-download import failed five times. The message includes Glance's last task error. | Fix the URL or the network path from the Glance pods, then run `openstack image unset --property understack_import_attempts <id>` to let the hook retry. |
| `ImageHashMismatch` | The stored data's sha512 is not the CR's hash. | See below. |
| `ImageHashUnverifiable` | Glance hashed the data with something other than sha512. | Set `hashing_algorithm = sha512` (the default) in `glance-api.conf`. |
| `ImageIdUnavailable` | Glance refused the ID: a deleted image, or an image in a project these credentials cannot see, holds it. | Give the CR a new `spec.id`. |
| `ImageContentMismatch` | The existing image's formats differ from `spec.content`. | The ID holds a different image; use a new `spec.id`. |
| `ImportMethodDisabled` | Glance does not enable `web-download`. | Add it to `enabled_import_methods` in `glance-api.conf`. |

### When the hash does not match

For an image the operator created, a mismatch means Glance stored data other
than what the CR describes: the file at the URL changed, or the hash in the CR
is wrong. The image has already been hidden and deactivated. Its data cannot be
replaced and its ID cannot be reused, so:

1. Work out which side is wrong: download the URL and run `sha512sum`.
2. Publish a corrected CR with a **new** `spec.id`.
3. Delete the failed CR. Its image stays deactivated and hidden.

### Glance cannot fetch the URL

Check the network and import-filtering requirements under
[Enabling image management](#enabling-image-management). Glance's error for the
last attempt is in the CR message once the attempts run out; before then, the
import tasks show it:

```bash
openstack image task list --type api_image_import \
  --sort-key created_at --sort-dir desc
openstack image task show <task-id>
```

[import]: https://docs.openstack.org/glance/latest/admin/interoperable-image-import.html
[web-download-config]: https://docs.openstack.org/glance/latest/admin/interoperable-image-import.html#configuring-the-web-download-method
[create-image]: https://docs.openstack.org/api-ref/image/v2/#create-image
[deactivate]: https://docs.openstack.org/api-ref/image/v2/#deactivate-image
[reactivate]: https://docs.openstack.org/api-ref/image/v2/#reactivate-image
[purge-images]: https://docs.openstack.org/glance/latest/admin/db.html#purging-the-images-table
