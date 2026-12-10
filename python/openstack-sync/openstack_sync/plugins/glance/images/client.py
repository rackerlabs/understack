"""Glance Image API v2 calls through the image proxy.

Raw requests rather than the SDK ``Image`` resource, which moves custom
properties into a nested ``properties`` dict; Glance keeps them top-level.
"""

from __future__ import annotations

import logging
from typing import Any

from openstack import exceptions as openstack_exceptions

from openstack_sync.plugins.common import ConfigError
from openstack_sync.plugins.common import wait_for_openstack_api
from openstack_sync.plugins.glance.images.config import WEB_DOWNLOAD

LOG = logging.getLogger(__name__)

#: Media type Glance requires on an image PATCH.
JSON_PATCH_MEDIA_TYPE = "application/openstack-images-v2.1-json-patch"


def _request(conn: Any, method: str, path: str, **kwargs: Any) -> Any:
    """Send one image request and raise for any non-2xx response."""
    response = conn.image.request(path, method, **kwargs)
    openstack_exceptions.raise_from_response(response)
    return response


def _json_body(response: Any) -> dict[str, Any]:
    """Return the JSON body of *response*, or an empty dict when it has none."""
    if not response.content:
        return {}
    body = response.json()
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------


def import_methods(conn: Any) -> list[str]:
    """Return the import methods this Glance has enabled."""
    body = _json_body(_request(conn, "GET", "/info/import"))
    methods = body.get("import-methods")
    value = methods.get("value") if isinstance(methods, dict) else None
    return [str(method) for method in value] if isinstance(value, list) else []


def wait_for_image_api(conn: Any, retries: int = 30, delay: float = 10.0) -> None:
    """Poll until Glance answers; fail at once if web-download is disabled."""

    def probe() -> None:
        _request(conn, "GET", "/images", params={"limit": 1})
        methods = import_methods(conn)
        if WEB_DOWNLOAD not in methods:
            raise ConfigError(
                f"Glance does not enable the {WEB_DOWNLOAD!r} import method "
                f"(enabled: {', '.join(methods) or 'none'}); add it to "
                "[DEFAULT] enabled_import_methods in glance-api.conf",
                reason="ImportMethodDisabled",
            )

    wait_for_openstack_api("Glance", probe, retries=retries, delay=delay)


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


def get_image(conn: Any, image_id: str) -> dict[str, Any] | None:
    """Return the image with *image_id*, or None when these credentials see none."""
    try:
        response = _request(conn, "GET", f"/images/{image_id}")
    except openstack_exceptions.NotFoundException:
        return None
    return _json_body(response)


def create_image(conn: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Create an image record (no data yet) and return it as Glance stored it.

    A 409 means a deleted image, or one these credentials cannot see, holds the
    ID; retrying cannot fix that.
    """
    image_id = payload.get("id")
    try:
        response = _request(conn, "POST", "/images", json=payload)
    except openstack_exceptions.ConflictException as exc:
        raise ConfigError(
            f"Glance refused image ID {image_id}: it is already used by an "
            "image these credentials cannot see, or by a deleted image. Glance "
            "never reuses a deleted image's ID, so give this image a new "
            "spec.id",
            reason="ImageIdUnavailable",
        ) from exc
    return _json_body(response)


def patch_image(
    conn: Any, image_id: str, patch: list[dict[str, Any]]
) -> dict[str, Any]:
    """Apply a JSON patch to the image with *image_id*."""
    response = _request(
        conn,
        "PATCH",
        f"/images/{image_id}",
        json=patch,
        headers={"Content-Type": JSON_PATCH_MEDIA_TYPE},
    )
    return _json_body(response)


def start_web_download(conn: Any, image_id: str, url: str) -> None:
    """Ask Glance to fetch *url* into the queued image with *image_id*."""
    _request(
        conn,
        "POST",
        f"/images/{image_id}/import",
        json={"method": {"name": WEB_DOWNLOAD, "uri": url}},
    )


def deactivate_image(conn: Any, image_id: str) -> None:
    """Deactivate the image: no new boots or downloads, metadata still readable."""
    _request(conn, "POST", f"/images/{image_id}/actions/deactivate")


def reactivate_image(conn: Any, image_id: str) -> None:
    """Reactivate a deactivated image."""
    _request(conn, "POST", f"/images/{image_id}/actions/reactivate")


def latest_task_message(conn: Any, image_id: str) -> str | None:
    """Return the newest import task's message, or None (errors are ignored)."""
    try:
        body = _json_body(_request(conn, "GET", f"/images/{image_id}/tasks"))
    except Exception as exc:  # noqa: BLE001
        LOG.debug("Could not read import tasks for image %s: %s", image_id, exc)
        return None
    tasks = [task for task in body.get("tasks") or [] if isinstance(task, dict)]
    if not tasks:
        return None
    newest = max(tasks, key=lambda task: str(task.get("created_at") or ""))
    message = newest.get("message")
    return str(message) if message else None
