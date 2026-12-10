#!/usr/bin/env python3
"""Shell-operator hook for Glance image reconciliation."""

from __future__ import annotations

import sys
from typing import Any

from openstack_sync.hooks.framework import HookConfig
from openstack_sync.hooks.framework import ReconcileResult
from openstack_sync.hooks.framework import SyncPlugin
from openstack_sync.hooks.framework import build_crd_hook_config
from openstack_sync.hooks.framework import hook_enabled
from openstack_sync.hooks.framework import hook_inputs
from openstack_sync.hooks.framework import run_hook
from openstack_sync.hooks.framework import run_sync
from openstack_sync.plugins.glance.images import client
from openstack_sync.plugins.glance.images import reconcile as reconcile_module
from openstack_sync.plugins.glance.images.config import BINDING_NAME
from openstack_sync.plugins.glance.images.config import ENV_PREFIX


class GlanceImagePlugin(SyncPlugin):
    """Sync GlanceImage CRs into Glance images.

    No prune step: Glance never reuses a deleted image's ID, so images are
    retired, not deleted.
    """

    noun = "glance image"

    def wait_for_api(self, conn: Any) -> None:
        client.wait_for_image_api(
            conn,
            retries=self.config.ready_retries,
            delay=self.config.ready_delay,
        )

    def reconcile(self, conn: Any, spec: dict[str, Any], cache: Any) -> ReconcileResult:
        return reconcile_module.sync_image(conn, spec)


def main() -> int:
    def run(contexts: list[dict[str, Any]]) -> int:
        if not hook_enabled(ENV_PREFIX):
            return 0
        config = HookConfig.from_env(ENV_PREFIX, binding_name=BINDING_NAME)
        return run_sync(GlanceImagePlugin(config), hook_inputs(contexts, config))

    return run_hook(lambda: build_crd_hook_config(ENV_PREFIX, BINDING_NAME), run)


if __name__ == "__main__":
    sys.exit(main())
