"""Reconcile a GlanceImage CR onto Glance.

Each run moves the image one step: create it and start a web-download import,
wait for Glance to finish, verify ``os_hash_value`` against the spec, then
converge metadata and lifecycle. Until verified the image stays private and
hidden. See ``docs/operator-guide/openstack-glance.md``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from openstack import exceptions as openstack_exceptions

from openstack_sync.hooks.framework import ReconcileResult
from openstack_sync.plugins.common import ConfigError
from openstack_sync.plugins.glance.images import client
from openstack_sync.plugins.glance.images import markers
from openstack_sync.plugins.glance.images.config import HASH_ALGORITHM
from openstack_sync.plugins.glance.images.config import HIDDEN_LIFECYCLES
from openstack_sync.plugins.glance.images.config import MAX_IMPORT_ATTEMPTS
from openstack_sync.plugins.glance.images.config import RETIRED
from openstack_sync.plugins.glance.images.config import UNVERIFIED_VISIBILITY
from openstack_sync.plugins.glance.images.config import WEB_DOWNLOAD

LOG = logging.getLogger(__name__)

#: Glance states in which an import is moving data.
_IMPORTING_STATES = frozenset({"importing", "uploading", "saving"})

#: Glance states whose data can be verified.
_STORED_STATES = frozenset({"active", "deactivated"})


@dataclass(frozen=True)
class DesiredImage:
    """A GlanceImage spec. The CRD has already validated it at admission."""

    id: str
    name: str
    lifecycle: str
    visibility: str
    protected: bool
    min_disk: int
    min_ram: int
    tags: list[str]
    properties: dict[str, str]
    disk_format: str
    container_format: str
    hash_value: str
    url: str


def desired_image(spec: dict[str, Any]) -> DesiredImage:
    """Return *spec* as a :class:`DesiredImage`."""
    content = spec["content"]
    source = content["source"]
    if source["type"] != WEB_DOWNLOAD:
        raise ConfigError(
            f"spec.content.source.type {source['type']!r} is not supported; "
            f"only {WEB_DOWNLOAD!r} is"
        )
    return DesiredImage(
        id=spec["id"],
        name=spec["name"],
        lifecycle=spec.get("lifecycle", "active"),
        visibility=spec["visibility"],
        protected=spec.get("protected", False),
        min_disk=spec.get("min_disk", 0),
        min_ram=spec.get("min_ram", 0),
        tags=sorted(set(spec.get("tags") or [])),
        properties=dict(spec.get("properties") or {}),
        disk_format=content["disk_format"],
        container_format=content.get("container_format", "bare"),
        hash_value=content["hash"]["value"],
        url=source["web_download"]["url"],
    )


def sync_image(conn: Any, spec: dict[str, Any]) -> ReconcileResult:
    """Move the image for *spec* one step toward the desired state."""
    desired = desired_image(spec)
    image = client.get_image(conn, desired.id)

    if image is None:
        image = client.create_image(conn, _create_payload(desired))
        LOG.info("Created Glance image %s (%s)", desired.id, desired.name)
        return _start_import(conn, desired, image)

    if not markers.is_managed(image):
        LOG.info("Adopting existing Glance image %s (%s)", desired.id, desired.name)
        image = client.patch_image(
            conn,
            desired.id,
            _set_ops(
                image,
                {
                    **markers.OWNERSHIP_MARKERS,
                    markers.ORIGIN_KEY: markers.ORIGIN_ADOPTED,
                },
            ),
        )

    _check_content(desired, image)

    status = str(image.get("status") or "")
    if status == "queued":
        if image.get("os_glance_import_task"):
            return _progressing(image, "Glance has accepted the import")
        return _start_import(conn, desired, image)
    if status in _IMPORTING_STATES:
        return _progressing(image, f"Glance is importing the image data ({status})")
    if status not in _STORED_STATES:
        raise ConfigError(
            f"Glance image {desired.id} is {status!r}, which this operator cannot "
            "converge",
            reason="ImageUnusable",
        )

    _verify_hash(conn, desired, image)
    image = _converge_metadata(conn, desired, image)
    image = _converge_activation(conn, desired, image)
    return ReconcileResult(extra_status=_extra_status(image, verified=True))


def _create_payload(desired: DesiredImage) -> dict[str, Any]:
    """Return the POST body for a new image: private and hidden until verified."""
    return {
        "id": desired.id,
        "name": desired.name,
        "disk_format": desired.disk_format,
        "container_format": desired.container_format,
        "visibility": UNVERIFIED_VISIBILITY,
        "os_hidden": True,
        "protected": False,
        "min_disk": desired.min_disk,
        "min_ram": desired.min_ram,
        "tags": desired.tags,
        **desired.properties,
        **_bookkeeping(desired),
        markers.ORIGIN_KEY: markers.ORIGIN_CREATED,
    }


def _bookkeeping(desired: DesiredImage) -> dict[str, str]:
    """Return every operator-written property for *desired*."""
    return {
        **markers.OWNERSHIP_MARKERS,
        markers.LIFECYCLE_KEY: desired.lifecycle,
        markers.EXPECTED_HASH_KEY: desired.hash_value,
        markers.MANAGED_PROPERTIES_KEY: ",".join(sorted(desired.properties)),
    }


def _check_content(desired: DesiredImage, image: dict[str, Any]) -> None:
    """Fail when an existing image's formats differ from the spec."""
    for key, want in (
        ("disk_format", desired.disk_format),
        ("container_format", desired.container_format),
    ):
        have = image.get(key)
        if have != want:
            raise ConfigError(
                f"Glance image {desired.id} has {key} {have!r} but the spec "
                f"says {want!r}; image content cannot change, so this CR "
                "needs a new spec.id",
                reason="ImageContentMismatch",
            )


def _start_import(
    conn: Any, desired: DesiredImage, image: dict[str, Any]
) -> ReconcileResult:
    """Start a web-download import, counting the attempt before requesting it."""
    attempts = markers.import_attempts(image)
    if attempts >= MAX_IMPORT_ATTEMPTS:
        detail = client.latest_task_message(conn, desired.id)
        raise ConfigError(
            f"web-download of {desired.url} failed {attempts} time(s)"
            + (f"; last error: {detail}" if detail else "")
            + f". Fix the source, then run `openstack image unset --property "
            f"{markers.IMPORT_ATTEMPTS_KEY} {desired.id}` to retry",
            reason="ImportFailed",
        )

    image = client.patch_image(
        conn,
        desired.id,
        _set_ops(image, {markers.IMPORT_ATTEMPTS_KEY: str(attempts + 1)})
        + _unverified_guard_ops(image),
    )
    try:
        client.start_web_download(conn, desired.id, desired.url)
    except openstack_exceptions.ConflictException:
        # Another run's import holds the lock; it is that import we wait on.
        return _progressing(image, "Glance has accepted the import")
    return _progressing(
        image,
        f"web-download import started (attempt {attempts + 1} of "
        f"{MAX_IMPORT_ATTEMPTS})",
    )


def _verify_hash(conn: Any, desired: DesiredImage, image: dict[str, Any]) -> None:
    """Raise unless Glance's hash of the stored data matches the spec.

    An image the operator created is hidden and deactivated on a mismatch. An
    adopted one is left untouched: it may be in use, and the likelier mistake
    is the hash in the new CR.
    """
    algo = image.get("os_hash_algo")
    value = image.get("os_hash_value")
    created = markers.operator_created(image)
    if algo != HASH_ALGORITHM:
        if created:
            _hide_unverified(conn, desired, image)
        raise ConfigError(
            f"Glance hashed image {desired.id} with {algo!r}, not "
            f"{HASH_ALGORITHM!r}, so its data cannot be verified; set "
            f"[DEFAULT] hashing_algorithm = {HASH_ALGORITHM} in glance-api.conf",
            reason="ImageHashUnverifiable",
        )
    if value == desired.hash_value:
        return

    if not created:
        raise ConfigError(
            f"Glance image {desired.id} was adopted but its data does not match "
            f"spec.content.hash: Glance stored sha512 {value}, the spec expects "
            f"{desired.hash_value}. The image was left untouched. Correct the "
            "hash if the spec is wrong; otherwise this ID holds other data, so "
            "publish the image under a new spec.id",
            reason="ImageHashMismatch",
        )

    _hide_unverified(conn, desired, image)
    if image.get("status") == "active":
        client.deactivate_image(conn, desired.id)
    raise ConfigError(
        f"Glance image {desired.id} data does not match spec.content.hash: "
        f"Glance stored sha512 {value}, the spec expects {desired.hash_value}. "
        "The image has been hidden and deactivated. Its data cannot be "
        "replaced and its ID cannot be reused, so publish the correct image "
        "under a new spec.id",
        reason="ImageHashMismatch",
    )


def _hide_unverified(conn: Any, desired: DesiredImage, image: dict[str, Any]) -> None:
    ops = _unverified_guard_ops(image)
    if ops:
        client.patch_image(conn, desired.id, ops)


def _unverified_guard_ops(image: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the ops making *image* private and hidden."""
    return _set_ops(image, {"visibility": UNVERIFIED_VISIBILITY, "os_hidden": True})


def _converge_metadata(
    conn: Any, desired: DesiredImage, image: dict[str, Any]
) -> dict[str, Any]:
    """Bring the verified image's metadata in line with the spec."""
    wanted: dict[str, Any] = {
        "name": desired.name,
        "visibility": desired.visibility,
        "os_hidden": desired.lifecycle in HIDDEN_LIFECYCLES,
        "protected": desired.protected,
        "min_disk": desired.min_disk,
        "min_ram": desired.min_ram,
        **desired.properties,
        **_bookkeeping(desired),
    }
    ops = _set_ops(image, wanted)
    if sorted(image.get("tags") or []) != desired.tags:
        ops.append({"op": "replace", "path": "/tags", "value": desired.tags})
    for key in sorted(markers.managed_property_keys(image) - set(desired.properties)):
        if key in image:
            ops.append({"op": "remove", "path": f"/{key}"})
    if not ops:
        return image
    LOG.info(
        "Updating Glance image %s: %s",
        desired.id,
        ", ".join(op["path"].lstrip("/") for op in ops),
    )
    return client.patch_image(conn, desired.id, ops)


def _converge_activation(
    conn: Any, desired: DesiredImage, image: dict[str, Any]
) -> dict[str, Any]:
    """Deactivate a retired image, and reactivate one that is no longer retired."""
    retired = desired.lifecycle == RETIRED
    status = image.get("status")
    if retired and status == "active":
        LOG.info("Deactivating retired Glance image %s", desired.id)
        client.deactivate_image(conn, desired.id)
        return {**image, "status": "deactivated"}
    if not retired and status == "deactivated":
        LOG.info("Reactivating Glance image %s", desired.id)
        client.reactivate_image(conn, desired.id)
        return {**image, "status": "active"}
    return image


def _set_ops(image: dict[str, Any], wanted: dict[str, Any]) -> list[dict[str, Any]]:
    """Return add-or-replace ops for each key of *wanted* that *image* differs on."""
    return [
        {"op": "replace" if key in image else "add", "path": f"/{key}", "value": value}
        for key, value in wanted.items()
        if image.get(key) != value
    ]


def _progressing(image: dict[str, Any], detail: str) -> ReconcileResult:
    return ReconcileResult(
        in_progress=detail, extra_status=_extra_status(image, verified=False)
    )


def _extra_status(image: dict[str, Any], *, verified: bool) -> dict[str, Any]:
    return {
        "imageID": image.get("id"),
        "glanceStatus": image.get("status"),
        "hashVerified": verified,
        "importAttempts": markers.import_attempts(image),
    }
