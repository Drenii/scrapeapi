"""scrapeapi: turn websites that have no API into one."""
from ._version import __version__
from .check import CheckReport, check
from .client import Site
from .fetch import BlockedByRobots, BlockedBySite, Fetcher, RateLimited
from .generate import GenerationError, generate
from .heal import HealReport, heal, save_healed
from .learn import LearnReport, learn
from .spec import EndpointSpec, FieldSpec, ParamSpec, Settings, SiteSpec

__all__ = [
    "Site", "generate", "check", "CheckReport", "learn", "LearnReport", "heal", "HealReport", "save_healed", "GenerationError", "Fetcher", "BlockedByRobots", "BlockedBySite", "RateLimited",
    "SiteSpec", "EndpointSpec", "FieldSpec", "ParamSpec", "Settings",
    "__version__",
]
