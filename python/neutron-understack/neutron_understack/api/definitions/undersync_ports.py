"""API definition for the read-only bulk port listing Undersync downloads.

``GET /v2.0/undersync-ports`` answers ``{"undersync_ports": [...]}`` where each
entry has the same shape as the matching ``/v2.0/ports`` entry, restricted to
the fields Undersync consumes. See ``neutron_understack.undersync_ports``.
"""

ALIAS = "undersync-ports"
NAME = "Undersync bulk port listing"
DESCRIPTION = (
    "Admin-only bulk listing of ports with the fields Undersync needs to "
    "generate switch configuration, served without per-port extension and "
    "policy processing"
)
UPDATED_TIMESTAMP = "2026-12-03T00:00:00-00:00"

# The URL path segment, and the key of the list in the response body. Undersync
# derives the key from the path by replacing "-" with "_", as it does for
# neutron's own hyphenated collections such as /v2.0/address-scopes.
COLLECTION_PATH = "undersync-ports"
COLLECTION_NAME = "undersync_ports"

POLICY_NAME = "get_undersync_ports"
