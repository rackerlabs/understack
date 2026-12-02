"""Minimal client for Cisco NX-API (JSON-RPC over HTTPS).

The switch needs ``feature nxapi``.
"""

import base64
import binascii
import hashlib
import re

import requests
from oslo_log import log

LOG = log.getLogger(__name__)

# A switch with NX-API disabled or filtered drops the connection rather than
# refusing it, so fail fast on connect; commands such as ``show interface`` on
# a large chassis can take a while to answer.
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 60

NXAPI_HINT = (
    "check 'show nxapi' on the switch: the feature is enabled, it listens on "
    "this port and in the VRF the conductor reaches (usually management), "
    "and no ACL drops the conductor"
)


# ``show ssh key`` prints each host key between lines of asterisks, as a
# ``<algorithm> Keys generated:<date>`` header, the OpenSSH public key wrapped
# over several lines, then ``bitcount:`` and ``fingerprint:``.
SSH_KEY_SEPARATOR = re.compile(r"^\*+\s*$", re.MULTILINE)
SSH_KEY_HEADER = re.compile(r"^(\w+)\s+Keys generated:\s*(.*?)\s*$", re.IGNORECASE)


class NxosApiError(Exception):
    """NX-API rejected a request or returned an unusable response."""


def describe_error(e: Exception) -> str:
    """Return a short operator-facing reason for a failed NX-API call.

    Takes an :class:`NxosApiError` or a :class:`requests.RequestException`.
    The latter's text is urllib3's retry wrapper, so the useful cause is
    pulled out and a hint added where the cause is usually the switch config.
    """
    if isinstance(e, requests.ConnectTimeout):
        return f"timed out connecting after {CONNECT_TIMEOUT}s; {NXAPI_HINT}"
    if isinstance(e, requests.ReadTimeout):
        return f"the switch did not answer within {READ_TIMEOUT}s"
    if isinstance(e, requests.exceptions.SSLError):
        return f"TLS failed: {_root_cause(e)}"
    if isinstance(e, requests.ConnectionError):
        return f"cannot connect: {_root_cause(e)}; {NXAPI_HINT}"
    return str(e)


def _root_cause(e: Exception) -> str:
    """Return the innermost reason urllib3 wrapped in a requests error."""
    reason = getattr(e.args[0], "reason", None) if e.args else None
    return str(reason or e)


def rows(body: dict, table: str, row: str) -> list[dict]:
    """Return the rows of an NX-OS ``TABLE_x``/``ROW_x`` structure.

    NX-OS returns a lone row as a dict rather than a one-item list.
    """
    found = (body.get(table) or {}).get(row) or []
    return [found] if isinstance(found, dict) else list(found)


def normalize_mac(mac: str) -> str:
    """Turn NX-OS ``00de.fb12.3456`` (or any separator) into ``00:de:fb:12:34:56``."""
    digits = "".join(c for c in mac.lower() if c in "0123456789abcdef")
    if len(digits) != 12:
        raise ValueError(f"not a MAC address: {mac!r}")
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def parse_ethernet_interfaces(body: dict) -> list[dict[str, str]]:
    """Return each physical Ethernet interface's name and burned-in MAC.

    Takes ``show interface`` output. The burned-in (bia) address is used
    because the operational address of a routed port defaults to the shared
    system MAC. Interfaces that report no usable MAC are skipped.
    """
    found = []
    for row in rows(body, "TABLE_interface", "ROW_interface"):
        name = row.get("interface", "")
        if not name.startswith("Ethernet"):
            continue
        raw = row.get("eth_bia_addr") or row.get("eth_hw_addr")
        try:
            mac = normalize_mac(raw if isinstance(raw, str) else "")
        except ValueError:
            LOG.warning("No usable MAC for %s (%r)", name, raw)
            continue
        found.append({"interface": name, "mac": mac})
    return found


def parse_chassis_mac(body: dict) -> str | None:
    """Return the switch MAC from ``show vdc detail`` output, or None.

    LLDP sends it as the chassis ID when ``lldp chassis-id switch`` is
    configured. The default VDC (id 1) is preferred. Cisco does not document
    the field name, so ``vdc_mac`` and ``mac`` are tried before any other
    field ending in ``mac``.
    """
    vdcs = rows(body, "TABLE_vdc", "ROW_vdc")
    vdcs.sort(key=lambda row: str(row.get("vdc_id")) != "1")
    for row in vdcs:
        keys = ["vdc_mac", "mac", *sorted(k for k in row if k.endswith("mac"))]
        for key in keys:
            value = row.get(key)
            if not isinstance(value, str):
                continue
            try:
                return normalize_mac(value)
            except ValueError:
                continue
    return None


def _text(value) -> str | None:
    """Return a reported string with NX-OS quoting and padding removed.

    ``show inventory`` quotes names and descriptions (``"Slot 1"``) and
    reports a missing serial as ``N/A``; those become None, as does a
    non-string or empty value.
    """
    if not isinstance(value, str):
        return None
    value = value.strip().strip('"').strip()
    return None if value in ("", "N/A") else value


def _compact(found: dict) -> dict:
    """Drop the keys whose value was not reported."""
    return {k: v for k, v in found.items() if v is not None}


def parse_inventory(body: dict) -> list[dict[str, str]]:
    """Return the chassis, slots, power supplies and fans from ``show inventory``.

    Each has ``name`` (e.g. ``Slot 1``) and, when reported, ``description``,
    ``product_id``, ``version_id`` and ``serial_number``. Entries without a
    name are skipped.
    """
    found = []
    for row in rows(body, "TABLE_inv", "ROW_inv"):
        item = _compact(
            {
                "name": _text(row.get("name")),
                "description": _text(row.get("desc")),
                "product_id": _text(row.get("productid")),
                "version_id": _text(row.get("vendorid")),
                "serial_number": _text(row.get("serialnum")),
            }
        )
        if "name" in item:
            found.append(item)
    return found


def parse_transceivers(body: dict) -> dict[str, dict[str, str]]:
    """Return the present transceivers from ``show interface transceiver``.

    Keyed by interface; each has, when reported, ``type`` (e.g.
    ``SFP-H25GB-CU3M``), ``vendor``, ``part_number``, ``revision``,
    ``serial_number`` and, for Cisco-coded optics, ``cisco_product_id``.
    Empty ports are left out.
    """
    found = {}
    for row in rows(body, "TABLE_interface", "ROW_interface"):
        name = _text(row.get("interface"))
        if not name or row.get("sfp") != "present":
            continue
        found[name] = _compact(
            {
                "type": _text(row.get("type")),
                "vendor": _text(row.get("name")),
                "part_number": _text(row.get("partnum")),
                "revision": _text(row.get("rev")),
                "serial_number": _text(row.get("serialnum")),
                "cisco_product_id": _text(row.get("cisco_product_id")),
            }
        )
    return found


def parse_cpu_count(body: dict) -> int | None:
    """Return the number of logical CPUs ``show system resources`` reports."""
    return len(rows(body, "TABLE_cpu_usage", "ROW_cpu_usage")) or None


def parse_ssh_host_keys(text: str) -> dict[str, dict]:
    """Return the SSH server host keys from ``show ssh key`` text output.

    Keyed by NX-OS algorithm (``rsa``, ``ecdsa``, ``dsa``), each has
    ``public_key`` (OpenSSH format, ``ssh-rsa AAAA...``), ``fingerprint``
    (``SHA256:...``, computed from the key rather than taken from the
    output, which older releases print in MD5) and, when reported, ``bits``
    and ``generated``. A key whose text is not a valid OpenSSH key is
    skipped, as are the ``could not retrieve <algorithm> key`` lines printed
    for algorithms that have no key.
    """
    found = {}
    for block in SSH_KEY_SEPARATOR.split(text):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        header = SSH_KEY_HEADER.match(lines[0]) if lines else None
        if not header:
            continue
        key_lines, bits = [], None
        for line in lines[1:]:
            if line.lower().startswith("bitcount:"):
                bits = _to_int(line.split(":", 1)[1])
                break
            key_lines.append(line)
        public_key = _openssh_key(" ".join(key_lines))
        if not public_key:
            LOG.warning("Unusable %s key in show ssh key output", header[1])
            continue
        found[header[1].lower()] = _compact(
            {
                "public_key": public_key,
                "fingerprint": _fingerprint(public_key),
                "bits": bits,
                "generated": header[2] or None,
            }
        )
    return found


def _openssh_key(text: str) -> str | None:
    """Return ``<type> <base64>`` from an OpenSSH key wrapped over lines."""
    key_type, _, rest = text.partition(" ")
    blob = "".join(rest.split())
    if not key_type or not blob:
        return None
    try:
        base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        return None
    return f"{key_type} {blob}"


def _fingerprint(public_key: str) -> str:
    """Return the key's OpenSSH SHA256 fingerprint, as ``ssh-keygen -l``."""
    digest = hashlib.sha256(base64.b64decode(public_key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def _to_int(value: str) -> int | None:
    """Return a reported number as an int, or None if it is not one."""
    try:
        return int(value.strip())
    except ValueError:
        return None


def _batch_error(by_id: dict[str, dict], count: int) -> dict | None:
    """Return the error NX-API sent for a whole batch, or None.

    A batch NX-API rejects outright (for example as too large) gets one
    error answer that matches none of the commands' ids, often with a null
    id. That error then applies to every command.
    """
    if len(by_id) != 1 or any(str(n) in by_id for n in range(1, count + 1)):
        return None
    (entry,) = by_id.values()
    return entry if entry.get("error") else None


class NxosClient:
    """Run commands on a switch over NX-API.

    The ``show`` methods only accept ``show`` commands, so they cannot change
    the switch; :meth:`configure` is the only way to change it. Use the
    client as a context manager so its HTTP session is closed.

    Anything the switch answered with, including an HTTP error page, is
    raised (or returned) as :class:`NxosApiError`; a
    :class:`requests.RequestException` means the switch was not reached.
    """

    def __init__(
        self,
        url: str,
        username: str,
        password: str,
        verify: bool | str = False,
        session: requests.Session | None = None,
    ):
        """Create a client for one switch.

        :param url: the NX-API endpoint, e.g. ``https://192.0.2.20/ins``.
        :param verify: as for requests: a bool or a path to a CA bundle.
        """
        self.url = url
        self.session = session or requests.Session()
        self.session.verify = verify
        self.session.auth = (username, password)

    def __enter__(self):
        """Use the client for a block; its session is closed on exit."""
        return self

    def __exit__(self, *exc):
        """Close the HTTP session."""
        self.close()

    def close(self) -> None:
        """Close the HTTP session."""
        self.session.close()

    def _run(self, commands: list[str], method: str) -> list[dict | NxosApiError]:
        """Send ``show`` commands in one JSON-RPC batch, as :meth:`_send`.

        :raises ValueError: if any command is not a ``show`` command.
        """
        for command in commands:
            if not command.startswith("show "):
                raise ValueError(f"only show commands are allowed: {command!r}")
        return self._send(commands, method)

    def _send(self, commands: list[str], method: str) -> list[dict | NxosApiError]:
        """Send commands in one JSON-RPC batch, whatever they are.

        :returns: each command's ``result``, or the :class:`NxosApiError` it
            failed with, in the order given.
        :raises NxosApiError: if the whole request was refused or unusable.
        :raises requests.RequestException: if the switch cannot be reached.
        """
        payload = [
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": {"cmd": command, "version": 1},
                "id": n,
            }
            for n, command in enumerate(commands, start=1)
        ]
        resp = self.session.post(
            self.url,
            json=payload,
            headers={"Content-Type": "application/json-rpc"},
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
        )
        status = resp.status_code
        if status in (401, 403):
            raise NxosApiError(f"NX-API refused the credentials ({status})")
        try:
            data = resp.json()
        except ValueError as e:
            raise NxosApiError(f"HTTP {status}: response is not JSON") from e
        entries = data if isinstance(data, list) else [data]
        by_id = {str(e.get("id")): e for e in entries if isinstance(e, dict)}
        if len(commands) == 1 and len(by_id) == 1:
            # A lone answer belongs to the lone command, whatever its id says.
            by_id = {"1": next(iter(by_id.values()))}
        batch_error = _batch_error(by_id, len(commands))

        results: list[dict | NxosApiError] = []
        for n, command in enumerate(commands, start=1):
            entry = by_id.get(str(n), batch_error)
            if entry is None:
                results.append(NxosApiError(f"{command!r}: no response"))
            elif error := entry.get("error"):
                detail = (error.get("data") or {}).get("msg") or error.get("message")
                results.append(NxosApiError(f"{command!r}: {detail}"))
            elif status >= 400:
                results.append(NxosApiError(f"{command!r}: HTTP {status}"))
            else:
                # Commands with no output (e.g. an empty table) return null.
                results.append(entry.get("result") or {})
        return results

    def show_many(self, commands: list[str]) -> list[dict | NxosApiError]:
        """Run ``show`` commands in one request; return each one's JSON output.

        A command that failed is returned as its :class:`NxosApiError` so the
        others are still usable.
        """
        return [
            r if isinstance(r, NxosApiError) else (r.get("body") or {})
            for r in self._run(commands, "cli")
        ]

    def show(self, command: str) -> dict:
        """Run one ``show`` command and return its structured (JSON) output."""
        (body,) = self.show_many([command])
        if isinstance(body, NxosApiError):
            raise body
        return body

    def show_version(self) -> dict:
        return self.show("show version")

    def show_text(self, command: str) -> str:
        """Run one ``show`` command and return its plain-text output.

        For commands with no structured (JSON) output.
        """
        (result,) = self._run([command], "cli_ascii")
        if isinstance(result, NxosApiError):
            raise result
        text = result.get("msg") or result.get("body") or ""
        return text if isinstance(text, str) else ""

    def show_ssh_host_keys(self) -> dict[str, dict]:
        """Return the switch's SSH host keys, as :func:`parse_ssh_host_keys`."""
        return parse_ssh_host_keys(self.show_text("show ssh key"))

    def configure(self, commands: list[str]) -> None:
        """Apply configuration commands, in order, in one request.

        NX-API enters configuration mode before running them, so they are
        given without ``configure terminal``, one command per entry.

        :raises NxosApiError: the first command the switch rejected.
        :raises requests.RequestException: if the switch cannot be reached.
        """
        for result in self._send(commands, "cli"):
            if isinstance(result, NxosApiError):
                raise result
