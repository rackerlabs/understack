import pytest

from ironic_understack.conf import CONF
from ironic_understack.utils.switch_name import normalise_switch_name


@pytest.fixture
def suffix():
    def set_suffix(value):
        CONF.set_override("switch_name_suffix", value, group="ironic_understack")

    yield set_suffix
    CONF.clear_override("switch_name_suffix", group="ironic_understack")


def test_default_is_no_suffix():
    assert normalise_switch_name("Leaf-1.DC1") == "leaf-1.dc1"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("leaf-1.dc1", "leaf-1.dc1.example.net"),
        ("LEAF-1.DC1", "leaf-1.dc1.example.net"),
        ("leaf-1.dc1.example.net", "leaf-1.dc1.example.net"),
        ("Leaf-1.dc1.Example.NET", "leaf-1.dc1.example.net"),
    ],
)
def test_configured_suffix(suffix, name, expected):
    suffix(".Example.Net")
    assert normalise_switch_name(name) == expected


def test_empty_suffix(suffix):
    suffix("")
    assert normalise_switch_name("Leaf-1.dc1") == "leaf-1.dc1"
