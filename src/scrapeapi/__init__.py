"""scrapeapi: turn websites that have no API into one."""
from .client import Site
from .fetch import BlockedByRobots, BlockedBySite, Fetcher, RateLimited
from .generate import GenerationError, generate
from .spec import EndpointSpec, FieldSpec, ParamSpec, Settings, SiteSpec

__all__ = [
    "Site", "generate", "GenerationError", "Fetcher", "BlockedByRobots", "BlockedBySite", "RateLimited",
    "SiteSpec", "EndpointSpec", "FieldSpec", "ParamSpec", "Settings",
]
__version__ = "0.1.0"
