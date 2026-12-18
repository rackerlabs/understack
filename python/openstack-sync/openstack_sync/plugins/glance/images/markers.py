"""Properties the operator writes on the Glance images it manages.

All start with ``understack_``, which the CRD reserves, so a spec property can
never overwrite one.
"""

from __future__ import annotations

from typing import Any

MANAGED_KEY = "understack_managed"
MANAGED_VALUE = "openstack-sync"

#: Stamped on every managed image.
OWNERSHIP_MARKERS = {
    MANAGED_KEY: MANAGED_VALUE,
    "understack_marker_version": "v1",
    "understack_source": "GlanceImage",
}

#: The CR's ``spec.lifecycle``, so images can be listed by lifecycle.
LIFECYCLE_KEY = "understack_lifecycle"

#: The sha512 the CR expects; Glance's own is ``os_hash_value``.
EXPECTED_HASH_KEY = "understack_expected_sha512"

#: Comma-separated spec property keys the operator last wrote. Only these are
#: removed when they leave the spec, so properties added elsewhere survive.
MANAGED_PROPERTIES_KEY = "understack_managed_properties"

#: How many web-download imports the operator has started.
IMPORT_ATTEMPTS_KEY = "understack_import_attempts"

#: ``created`` or ``adopted``. Only created images are deactivated on a hash
#: mismatch, so a wrong hash in a new CR cannot break an image already in use.
ORIGIN_KEY = "understack_origin"
ORIGIN_CREATED = "created"
ORIGIN_ADOPTED = "adopted"


def is_managed(image: dict[str, Any]) -> bool:
    return image.get(MANAGED_KEY) == MANAGED_VALUE


def operator_created(image: dict[str, Any]) -> bool:
    return image.get(ORIGIN_KEY) == ORIGIN_CREATED


def managed_property_keys(image: dict[str, Any]) -> set[str]:
    return {
        key for key in str(image.get(MANAGED_PROPERTIES_KEY) or "").split(",") if key
    }


def import_attempts(image: dict[str, Any]) -> int:
    try:
        return max(int(image.get(IMPORT_ATTEMPTS_KEY) or 0), 0)
    except ValueError:
        return 0
