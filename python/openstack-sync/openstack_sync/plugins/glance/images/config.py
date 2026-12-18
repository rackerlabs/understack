"""Glance image plugin constants."""

from __future__ import annotations

#: Env prefix the Helm chart uses for this plugin's variables.
ENV_PREFIX = "GLANCE_IMAGE"

#: shell-operator binding label for the CRD watch.
BINDING_NAME = "glance-images"

#: The only supported source type, and the Glance import method it uses.
WEB_DOWNLOAD = "web-download"

#: Glance's default ``hashing_algorithm``, which ``os_hash_value`` is computed
#: with and so the only hash a web-download import can be verified against.
HASH_ALGORITHM = "sha512"

#: Import attempts before a failing web-download stops being retried.
MAX_IMPORT_ATTEMPTS = 5

#: Lifecycles that set ``os_hidden``.
HIDDEN_LIFECYCLES = frozenset({"hidden", "retired"})

#: Lifecycle whose image is deactivated.
RETIRED = "retired"

#: Visibility an image holds until its data is verified.
UNVERIFIED_VISIBILITY = "private"
