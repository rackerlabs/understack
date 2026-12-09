from ironic_understack.conf import CONF


def normalise_switch_name(name: str) -> str:
    """Return a switch name lower-cased and ending in the configured suffix.

    The suffix is ``[ironic_understack] switch_name_suffix`` (empty by
    default), appended only when the name does not already end in it, so
    with ``.example.net`` set, ``leaf-1.dc1`` becomes
    ``leaf-1.dc1.example.net``.
    """
    suffix = (CONF.ironic_understack.switch_name_suffix or "").lower()
    name = str(name).lower()
    if suffix and not name.endswith(suffix):
        name += suffix
    return name
