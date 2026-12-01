"""What every Cisco NX-OS interface shares."""

import rfc3986
from ironic.common import exception
from oslo_utils import netutils
from oslo_utils import strutils
from rfc3986 import exceptions as uri_exceptions
from rfc3986 import validators as uri_validators

from ironic_understack.conf import CONF
from ironic_understack.utils import nxos_api

REQUIRED_PROPERTIES = {
    "nxos_address": "URL of the switch's NX-API. It must include the host "
    "(the management interface's IP address) and may include a port. If the "
    "scheme is missing, https is assumed; if the path is missing, /ins is "
    "used. For example: https://192.0.2.20:8443. Required.",
}
OPTIONAL_PROPERTIES = {
    "nxos_username": "NX-API username. Defaults to [cisco_nxos] username; "
    "required if that is unset.",
    "nxos_password": "NX-API password. Defaults to [cisco_nxos] password; "
    "required if that is unset.",
    "nxos_verify_ca": "Either a Boolean value, a path to a CA_BUNDLE file or "
    "directory with certificates of trusted CAs. If set to True the driver "
    "will verify the host certificates; if False the driver will ignore "
    "verifying the SSL certificate. Defaults to [cisco_nxos] verify_ca, "
    "which is False. Optional.",
}


class CiscoNxosInterface:
    """Mixin for NX-OS interfaces: each reaches the switch over NX-API.

    Every setting is in driver_info under an ``nxos_`` prefix.
    ``nxos_address`` is the NX-API URL (see :func:`url`). The credentials and
    ``nxos_verify_ca`` fall back to the ``[cisco_nxos]`` config group when
    unset.
    """

    def get_properties(self):
        return {**REQUIRED_PROPERTIES, **OPTIONAL_PROPERTIES}

    def validate(self, task):
        node = task.node
        missing = [k for k in REQUIRED_PROPERTIES if not node.driver_info.get(k)]
        missing += [
            f"nxos_{key}" for key in ("username", "password") if not _setting(node, key)
        ]
        if missing:
            raise exception.MissingParameterValue(
                f"Node {node.uuid} is missing driver_info {', '.join(missing)} "
                "and [cisco_nxos] has no default"
            )
        url(node)
        _verify_ca(node)


def _setting(node, key: str):
    """Return driver_info ``nxos_<key>``, else ``[cisco_nxos] <key>``."""
    value = node.driver_info.get(f"nxos_{key}")
    if value is None or value == "":
        return getattr(CONF.cisco_nxos, key)
    return value


def _verify_ca(node) -> bool | str:
    """Return ``verify_ca`` as a Boolean, or as a path to a CA bundle."""
    value = _setting(node, "verify_ca")
    if isinstance(value, bool):
        return value
    if not isinstance(value, str) or not value:
        raise exception.InvalidParameterValue(
            f"Node {node.uuid}: nxos_verify_ca must be a Boolean or a path, "
            f"not {value!r}"
        )
    try:
        return strutils.bool_from_string(value, strict=True)
    except ValueError:
        return value  # a path to a CA bundle


def url(node) -> str:
    """Return the NX-API endpoint for driver_info ``nxos_address``.

    A bare IPv6 address is bracketed, https is assumed when the scheme is
    missing, and a port may be given. The path is the endpoint; ``/ins``,
    NX-API's default, is used when there is none.
    """
    address = node.driver_info["nxos_address"]
    invalid = exception.InvalidParameterValue(
        f"Node {node.uuid}: invalid driver_info nxos_address {address!r}"
    )
    if not isinstance(address, str):
        raise invalid
    address = netutils.escape_ipv6(address)
    parsed = rfc3986.uri_reference(address)
    if not parsed.scheme or not parsed.authority:
        parsed = rfc3986.uri_reference(f"https://{address}")
    validator = (
        uri_validators.Validator()
        .require_presence_of("scheme", "host")
        .allow_schemes("http", "https")
        .check_validity_of("scheme", "userinfo", "host", "port", "path")
    )
    try:
        validator.validate(parsed)
    except uri_exceptions.RFC3986Exception as e:
        raise invalid from e
    if parsed.userinfo or parsed.query or parsed.fragment:
        raise invalid
    path = parsed.path if parsed.path not in (None, "", "/") else "/ins"
    return f"{parsed.scheme}://{parsed.authority}{path}"


def client(node) -> nxos_api.NxosClient:
    """Return an NX-API client for the switch the node describes."""
    return nxos_api.NxosClient(
        url(node),
        _setting(node, "username"),
        _setting(node, "password"),
        verify=_verify_ca(node),
    )
