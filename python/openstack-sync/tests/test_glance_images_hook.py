"""Tests for the Glance image hook: how the plugin wires into the framework.

The generic driver is covered in ``test_framework.py`` and the reconcile
logic in ``test_glance_images_reconcile.py``; these tests cover only the
wiring specific to this plugin.
"""

from __future__ import annotations

from unittest import mock

from openstack_sync.hooks import glance_images as hook
from openstack_sync.hooks.framework import CleanupPolicy
from openstack_sync.hooks.framework import HookConfig
from openstack_sync.plugins.glance.images.config import BINDING_NAME
from openstack_sync.plugins.glance.images.config import ENV_PREFIX


def _config(**overrides) -> HookConfig:
    defaults = {
        "prefix": ENV_PREFIX,
        "crd_api_version": "glance.understack.rackspace.net/v1alpha1",
        "crd_kind": "GlanceImage",
        "crd_resource": "glanceimages.glance.understack.rackspace.net",
        "binding_name": BINDING_NAME,
        "namespace": "openstack",
        "status_enabled": False,
        "prune": False,
        "sync_crontab": "",
        "ready_retries": 30,
        "ready_delay": 10.0,
    }
    return HookConfig(**{**defaults, **overrides})


def test_plugin_never_prunes_or_holds_finalizers_even_with_prune_on():
    """Deleting an image burns its ID, so there is no cleanup to opt in to."""
    plugin = hook.GlanceImagePlugin(_config(prune=True))

    assert plugin.cleanup_policy() is CleanupPolicy.NONE


def test_wait_for_api_uses_the_configured_retries():
    plugin = hook.GlanceImagePlugin(_config(ready_retries=3, ready_delay=1.5))

    with mock.patch.object(hook.client, "wait_for_image_api") as wait:
        plugin.wait_for_api(mock.sentinel.conn)

    wait.assert_called_once_with(mock.sentinel.conn, retries=3, delay=1.5)
