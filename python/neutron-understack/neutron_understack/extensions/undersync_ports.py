from neutron.api import extensions as neutron_extensions
from neutron.api.v2 import resource
from neutron_lib.api import extensions
from neutron_lib.api import faults

from neutron_understack import undersync_ports
from neutron_understack.api.definitions import undersync_ports as apidef


# The loader expects the class to be named after the module, first letter
# upper-cased. Active only when the undersync_ports service plugin is loaded,
# because that plugin is what advertises the alias.
#
# The controller is not a neutron.api.v2.base.Controller, so pecan serves it
# through ShimCollectionsController with no resource name: the policy hook
# skips it entirely, and the controller enforces its single policy rule itself.
class Undersync_ports(extensions.ExtensionDescriptor):
    @classmethod
    def get_name(cls):
        return apidef.NAME

    @classmethod
    def get_alias(cls):
        return apidef.ALIAS

    @classmethod
    def get_description(cls):
        return apidef.DESCRIPTION

    @classmethod
    def get_updated(cls):
        return apidef.UPDATED_TIMESTAMP

    @classmethod
    def get_resources(cls):
        controller = resource.Resource(
            undersync_ports.UndersyncPortsController(), faults=faults.FAULT_MAP
        )
        return [
            neutron_extensions.ResourceExtension(apidef.COLLECTION_PATH, controller)
        ]

    def get_extended_resources(self, version):
        # pecan's query-parameter hook needs an attribute map for every
        # collection it routes. It is empty because the controller ignores query
        # parameters and builds its response directly.
        if version == "2.0":
            return {apidef.COLLECTION_NAME: {}}
        return {}
