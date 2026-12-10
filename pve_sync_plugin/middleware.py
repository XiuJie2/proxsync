"""Request middleware for the PVE Sync plugin."""

from .utils import pbs_config_scope


class PbsConfigScopeMiddleware:
    """Read the PBS servers' backup tag/cluster selections at most once per
    request, however many VMs a page checks for overdue backups."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with pbs_config_scope():
            return self.get_response(request)
