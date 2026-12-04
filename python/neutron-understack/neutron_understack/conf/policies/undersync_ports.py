from neutron.conf.policies import base
from oslo_policy import policy

from neutron_understack.api.definitions import undersync_ports as apidef

rules = [
    policy.DocumentedRuleDefault(
        name=apidef.POLICY_NAME,
        # Every port in every project, binding profiles included: the same data
        # an admin sees from GET /v2.0/ports.
        check_str=base.ADMIN_OR_SERVICE,
        scope_types=["project"],
        description="List all ports with the fields Undersync consumes",
        operations=[{"method": "GET", "path": f"/{apidef.COLLECTION_PATH}"}],
    ),
]


def list_rules():
    return rules
