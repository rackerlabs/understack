from ironic_understack.conf import CONF


def normalise_switch_name(name: str) -> str:
    """Return a switch's name in lower case, as a fully qualified name.

    Appends ``[ironic_understack] switch_name_suffix`` (e.g. ".example.net")
    unless the name already ends with it, so that names from LLDP and from
    Ironic switch nodes are written the same way.
    """
    suffix = CONF.ironic_understack.switch_name_suffix.lower()
    name = str(name).lower()
    return name if name.endswith(suffix) else name + suffix
