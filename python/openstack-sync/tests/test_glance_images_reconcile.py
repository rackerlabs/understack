"""Tests for Glance image reconciliation."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
import requests

from openstack_sync.plugins.common import ConfigError
from openstack_sync.plugins.glance.images import client
from openstack_sync.plugins.glance.images import markers
from openstack_sync.plugins.glance.images import reconcile
from openstack_sync.plugins.glance.images.config import MAX_IMPORT_ATTEMPTS

_ID = "6f1c2b7e-0d4a-4b55-9a51-3d2f7c1e8a90"
_URL = "https://images.example.com/ubuntu-24.04.qcow2"
_HASH = "a" * 128
_OTHER_HASH = "b" * 128


# ---------------------------------------------------------------------------
# Fake Glance
# ---------------------------------------------------------------------------


def _response(status_code: int, body: Any = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.reason = "fake"
    if body is not None:
        response.headers["content-type"] = "application/json"
        response._content = json.dumps(body).encode("utf-8")
    else:
        response._content = b""
    return response


class FakeGlance:
    """In-memory stand-in for the Image API v2 endpoints the plugin uses."""

    def __init__(
        self,
        images: list[dict[str, Any]] | None = None,
        *,
        import_methods: list[str] | None = None,
        reserved_ids: set[str] | None = None,
        import_conflict: bool = False,
        tasks: list[dict[str, Any]] | None = None,
    ) -> None:
        self.images = {image["id"]: copy.deepcopy(image) for image in images or []}
        self.import_methods = (
            ["glance-direct", "web-download"]
            if import_methods is None
            else import_methods
        )
        # IDs held by deleted or invisible images: GET 404s, POST 409s.
        self.reserved_ids = reserved_ids or set()
        self.import_conflict = import_conflict
        self.tasks = tasks or []
        self.calls: list[tuple[str, str]] = []
        self.imports: list[dict[str, Any]] = []
        self.patches: list[list[dict[str, Any]]] = []
        self.patch_headers: list[dict[str, Any]] = []

    def image(self, image_id: str = _ID) -> dict[str, Any]:
        return self.images[image_id]

    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.calls if call[0] != "GET"]

    def request(
        self,
        path: str,
        method: str,
        *,
        json: Any = None,
        headers: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> requests.Response:
        self.calls.append((method, path))
        parts = path.strip("/").split("/")

        if path == "/info/import":
            return _response(200, {"import-methods": {"value": self.import_methods}})
        if path == "/images" and method == "GET":
            return _response(200, {"images": list(self.images.values())[:1]})
        if path == "/images" and method == "POST":
            image_id = json["id"]
            if image_id in self.images or image_id in self.reserved_ids:
                return _response(409, {"message": "Image ID already exists!"})
            image = {"status": "queued", "os_hash_algo": None, "os_hash_value": None}
            image.update(copy.deepcopy(json))
            self.images[image_id] = image
            return _response(201, image)

        image_id = parts[1]
        if image_id not in self.images:
            return _response(404, {"message": "not found"})
        image = self.images[image_id]

        if len(parts) == 2 and method == "GET":
            return _response(200, image)
        if len(parts) == 2 and method == "PATCH":
            self.patches.append(copy.deepcopy(json))
            self.patch_headers.append(dict(headers or {}))
            for op in json:
                key = op["path"].lstrip("/")
                if op["op"] == "remove":
                    image.pop(key)
                elif op["op"] == "add" and key in image:
                    return _response(409, {"message": f"{key} already exists"})
                elif op["op"] == "replace" and key not in image:
                    return _response(409, {"message": f"{key} does not exist"})
                else:
                    image[key] = copy.deepcopy(op["value"])
            return _response(200, image)
        if parts[2:] == ["import"]:
            if self.import_conflict:
                return _response(409, {"message": "image is locked"})
            self.imports.append(copy.deepcopy(json))
            image["os_glance_import_task"] = "task-1"
            return _response(202)
        if parts[2:] == ["actions", "deactivate"]:
            image["status"] = "deactivated"
            return _response(204)
        if parts[2:] == ["actions", "reactivate"]:
            image["status"] = "active"
            return _response(204)
        if parts[2:] == ["tasks"]:
            return _response(200, {"tasks": self.tasks})
        raise AssertionError(f"unexpected request {method} {path}")


class FakeConn:
    def __init__(self, glance: FakeGlance) -> None:
        self.image = glance


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _spec(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "id": _ID,
        "name": "Ubuntu 24.04",
        "lifecycle": "active",
        "visibility": "public",
        "protected": False,
        "min_disk": 0,
        "min_ram": 0,
        "tags": ["ubuntu"],
        "properties": {"os_distro": "ubuntu", "os_version": "24.04"},
        "content": {
            "disk_format": "qcow2",
            "container_format": "bare",
            "hash": {"algorithm": "sha512", "value": _HASH},
            "source": {"type": "web-download", "web_download": {"url": _URL}},
        },
    }
    spec.update(overrides)
    return spec


def _stored_image(**overrides: Any) -> dict[str, Any]:
    """An image the operator created whose import finished with matching data."""
    image: dict[str, Any] = {
        "id": _ID,
        "name": "Ubuntu 24.04",
        "status": "active",
        "visibility": "private",
        "os_hidden": True,
        "protected": False,
        "min_disk": 0,
        "min_ram": 0,
        "tags": ["ubuntu"],
        "disk_format": "qcow2",
        "container_format": "bare",
        "os_hash_algo": "sha512",
        "os_hash_value": _HASH,
        "os_distro": "ubuntu",
        "os_version": "24.04",
        **markers.OWNERSHIP_MARKERS,
        markers.ORIGIN_KEY: markers.ORIGIN_CREATED,
        markers.LIFECYCLE_KEY: "active",
        markers.EXPECTED_HASH_KEY: _HASH,
        markers.MANAGED_PROPERTIES_KEY: "os_distro,os_version",
        markers.IMPORT_ATTEMPTS_KEY: "1",
    }
    image.update(overrides)
    return image


def _sync(glance: FakeGlance, spec: dict[str, Any] | None = None):
    return reconcile.sync_image(FakeConn(glance), spec or _spec())


# ---------------------------------------------------------------------------
# Spec validation
# ---------------------------------------------------------------------------


def test_unknown_source_type_is_rejected():
    spec = _spec()
    spec["content"]["source"] = {"type": "job", "job": {}}

    with pytest.raises(ConfigError, match="only 'web-download'"):
        _sync(FakeGlance(), spec)


# ---------------------------------------------------------------------------
# Create and import
# ---------------------------------------------------------------------------


def test_missing_image_is_created_private_and_hidden_then_imported():
    glance = FakeGlance()

    outcome = _sync(glance)

    image = glance.image()
    assert image["visibility"] == "private"
    assert image["os_hidden"] is True
    assert image["os_distro"] == "ubuntu"
    assert image[markers.MANAGED_KEY] == markers.MANAGED_VALUE
    assert image[markers.ORIGIN_KEY] == markers.ORIGIN_CREATED
    assert image[markers.EXPECTED_HASH_KEY] == _HASH
    assert image[markers.MANAGED_PROPERTIES_KEY] == "os_distro,os_version"
    assert image[markers.IMPORT_ATTEMPTS_KEY] == "1"
    assert glance.imports == [{"method": {"name": "web-download", "uri": _URL}}]
    assert outcome.in_progress == (
        f"web-download import started (attempt 1 of {MAX_IMPORT_ATTEMPTS})"
    )
    assert outcome.extra_status["hashVerified"] is False


def test_patches_use_the_glance_json_patch_media_type():
    glance = FakeGlance()

    _sync(glance)

    assert glance.patch_headers
    assert all(
        headers["Content-Type"] == client.JSON_PATCH_MEDIA_TYPE
        for headers in glance.patch_headers
    )


def test_reserved_image_id_fails_with_a_clear_reason():
    glance = FakeGlance(reserved_ids={_ID})

    with pytest.raises(ConfigError, match="never reuses") as exc_info:
        _sync(glance)

    assert exc_info.value.reason == "ImageIdUnavailable"


def test_queued_image_with_an_import_lock_waits():
    glance = FakeGlance([_stored_image(status="queued", os_glance_import_task="t")])

    outcome = _sync(glance)

    assert outcome.in_progress == "Glance has accepted the import"
    assert glance.writes() == []


@pytest.mark.parametrize("status", ["importing", "uploading", "saving"])
def test_importing_image_waits_without_writing(status):
    glance = FakeGlance([_stored_image(status=status)])

    outcome = _sync(glance)

    assert status in str(outcome.in_progress)
    assert glance.writes() == []


def test_failed_import_is_retried_and_counted():
    glance = FakeGlance([_stored_image(status="queued", os_hash_value=None)])

    outcome = _sync(glance)

    assert glance.image()[markers.IMPORT_ATTEMPTS_KEY] == "2"
    assert len(glance.imports) == 1
    assert "attempt 2 of" in str(outcome.in_progress)


def test_import_gives_up_after_the_attempt_cap():
    glance = FakeGlance(
        [
            _stored_image(
                status="queued",
                **{markers.IMPORT_ATTEMPTS_KEY: str(MAX_IMPORT_ATTEMPTS)},
            )
        ],
        tasks=[
            {"created_at": "2026-01-01T00:00:00Z", "message": "old"},
            {"created_at": "2026-01-02T00:00:00Z", "message": "HTTP 404"},
        ],
    )

    with pytest.raises(ConfigError, match="last error: HTTP 404") as exc_info:
        _sync(glance)

    assert exc_info.value.reason == "ImportFailed"
    assert glance.imports == []


def test_import_lock_conflict_is_reported_as_progress():
    glance = FakeGlance(import_conflict=True)

    outcome = _sync(glance)

    assert outcome.in_progress == "Glance has accepted the import"


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def test_verified_image_gets_its_real_visibility_and_lifecycle():
    glance = FakeGlance([_stored_image()])

    outcome = _sync(glance)

    image = glance.image()
    assert image["visibility"] == "public"
    assert image["os_hidden"] is False
    assert image["status"] == "active"
    assert outcome.in_progress is None
    assert outcome.extra_status == {
        "imageID": _ID,
        "glanceStatus": "active",
        "hashVerified": True,
        "importAttempts": 1,
    }


def test_converged_image_is_not_written_again():
    glance = FakeGlance([_stored_image()])
    _sync(glance)
    glance.calls.clear()

    _sync(glance)

    assert glance.writes() == []


def test_hash_mismatch_hides_and_deactivates_a_created_image():
    glance = FakeGlance([_stored_image(visibility="public", os_hidden=False)])
    glance.image()["os_hash_value"] = _OTHER_HASH

    with pytest.raises(ConfigError, match="hidden and deactivated") as exc_info:
        _sync(glance)

    image = glance.image()
    assert exc_info.value.reason == "ImageHashMismatch"
    assert image["visibility"] == "private"
    assert image["os_hidden"] is True
    assert image["status"] == "deactivated"


def test_hash_mismatch_leaves_an_adopted_image_untouched():
    adopted = _stored_image(visibility="public", os_hidden=False)
    for key in (*markers.OWNERSHIP_MARKERS, markers.ORIGIN_KEY):
        adopted.pop(key)
    adopted["os_hash_value"] = _OTHER_HASH
    glance = FakeGlance([adopted])

    with pytest.raises(ConfigError, match="left untouched") as exc_info:
        _sync(glance)

    image = glance.image()
    assert exc_info.value.reason == "ImageHashMismatch"
    assert image[markers.ORIGIN_KEY] == markers.ORIGIN_ADOPTED
    assert image["visibility"] == "public"
    assert image["os_hidden"] is False
    assert image["status"] == "active"


def test_non_sha512_glance_hash_cannot_be_verified():
    glance = FakeGlance([_stored_image(os_hash_algo="sha256")])

    with pytest.raises(ConfigError, match="hashing_algorithm") as exc_info:
        _sync(glance)

    assert exc_info.value.reason == "ImageHashUnverifiable"
    assert glance.image()["os_hidden"] is True


def test_format_mismatch_fails_the_cr():
    glance = FakeGlance([_stored_image(disk_format="raw")])

    with pytest.raises(ConfigError, match="disk_format") as exc_info:
        _sync(glance)

    assert exc_info.value.reason == "ImageContentMismatch"


# ---------------------------------------------------------------------------
# Adoption
# ---------------------------------------------------------------------------


def test_existing_unmanaged_image_is_adopted_and_converged():
    existing = {
        "id": _ID,
        "name": "Ubuntu 24.04",
        "status": "active",
        "visibility": "public",
        "os_hidden": False,
        "protected": False,
        "min_disk": 0,
        "min_ram": 0,
        "tags": [],
        "disk_format": "qcow2",
        "container_format": "bare",
        "os_hash_algo": "sha512",
        "os_hash_value": _HASH,
        "owner_specified.openstack.sha256": "d" * 64,
    }
    glance = FakeGlance([existing])

    outcome = _sync(glance)

    image = glance.image()
    assert image[markers.MANAGED_KEY] == markers.MANAGED_VALUE
    assert image[markers.ORIGIN_KEY] == markers.ORIGIN_ADOPTED
    assert image["os_distro"] == "ubuntu"
    assert image["tags"] == ["ubuntu"]
    assert image["owner_specified.openstack.sha256"] == "d" * 64
    assert glance.imports == []
    assert outcome.extra_status["hashVerified"] is True


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def test_hidden_lifecycle_hides_but_keeps_the_image_active():
    glance = FakeGlance([_stored_image()])

    _sync(glance, _spec(lifecycle="hidden"))

    image = glance.image()
    assert image["os_hidden"] is True
    assert image["status"] == "active"
    assert image[markers.LIFECYCLE_KEY] == "hidden"


def test_deprecated_lifecycle_stays_visible_and_is_marked():
    glance = FakeGlance([_stored_image()])

    _sync(glance, _spec(lifecycle="deprecated"))

    image = glance.image()
    assert image["os_hidden"] is False
    assert image["status"] == "active"
    assert image[markers.LIFECYCLE_KEY] == "deprecated"


def test_retired_lifecycle_hides_and_deactivates():
    glance = FakeGlance([_stored_image()])

    outcome = _sync(glance, _spec(lifecycle="retired"))

    image = glance.image()
    assert image["os_hidden"] is True
    assert image["status"] == "deactivated"
    assert outcome.extra_status["glanceStatus"] == "deactivated"


def test_unretiring_reactivates_and_unhides():
    glance = FakeGlance([_stored_image(status="deactivated")])

    _sync(glance, _spec(lifecycle="active"))

    image = glance.image()
    assert image["status"] == "active"
    assert image["os_hidden"] is False


# ---------------------------------------------------------------------------
# Properties and tags
# ---------------------------------------------------------------------------


def test_property_dropped_from_the_spec_is_removed():
    glance = FakeGlance([_stored_image(hw_qemu_guest_agent="yes")])

    _sync(glance, _spec(properties={"os_distro": "ubuntu"}))

    image = glance.image()
    assert "os_version" not in image
    # Never written by the operator, so not the operator's to remove.
    assert image["hw_qemu_guest_agent"] == "yes"
    assert image[markers.MANAGED_PROPERTIES_KEY] == "os_distro"


def test_changed_property_and_tags_are_updated():
    glance = FakeGlance([_stored_image()])

    _sync(
        glance,
        _spec(
            properties={"os_distro": "ubuntu", "os_version": "24.04.1"},
            tags=["noble", "ubuntu"],
        ),
    )

    image = glance.image()
    assert image["os_version"] == "24.04.1"
    assert image["tags"] == ["noble", "ubuntu"]


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------


def test_wait_for_api_requires_web_download():
    glance = FakeGlance(import_methods=["glance-direct"])

    with pytest.raises(ConfigError, match="enabled_import_methods") as exc_info:
        client.wait_for_image_api(FakeConn(glance), retries=3, delay=0)

    assert exc_info.value.reason == "ImportMethodDisabled"
    # Configuration, not an outage: raised on the first attempt.
    assert glance.calls.count(("GET", "/info/import")) == 1


def test_wait_for_api_passes_with_web_download():
    client.wait_for_image_api(FakeConn(FakeGlance()), retries=1, delay=0)
