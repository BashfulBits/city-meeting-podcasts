"""Provider registry.

A new platform is added by implementing :class:`MeetingProvider` and registering
an instance here. Lookup is by the ``provider:`` key in a city's YAML.
"""

from __future__ import annotations

from citypods.providers.ballotpedia import BallotpediaProvider
from citypods.providers.base import AgendaSource, MeetingProvider, ProviderError
from citypods.providers.citycouncil import CityCouncilProvider
from citypods.providers.civicclerk import CivicClerkProvider
from citypods.providers.civicengage import CivicEngageProvider
from citypods.providers.civicplus import CivicPlusProvider
from citypods.providers.clerkbase import ClerkBaseProvider
from citypods.providers.granicus import GranicusProvider
from citypods.providers.iqm2 import IQM2Provider
from citypods.providers.legistar import LegistarProvider
from citypods.providers.onemeeting import OneMeetingProvider
from citypods.providers.swagit import SwagitProvider

_REGISTRY: dict[str, MeetingProvider] = {}


def register(provider: MeetingProvider) -> None:
    # CR2-CP-29: a copy-paste/typo registering the same name twice used to silently overwrite
    # the earlier entry instead of surfacing the collision.
    if provider.name in _REGISTRY and _REGISTRY[provider.name] is not provider:
        raise ProviderError(f"provider {provider.name!r} is already registered")
    _REGISTRY[provider.name] = provider


def get_provider(name: str) -> MeetingProvider:
    try:
        return _REGISTRY[name]
    except KeyError:
        known = ", ".join(sorted(_REGISTRY)) or "(none)"
        raise ProviderError(f"Unknown provider {name!r}. Registered: {known}") from None


def provider_names() -> list[str]:
    return sorted(_REGISTRY)


# Built-in providers.
register(GranicusProvider())
register(LegistarProvider())
register(CivicPlusProvider())
register(CityCouncilProvider())
register(CivicClerkProvider())
register(CivicEngageProvider())
register(SwagitProvider())
register(OneMeetingProvider())
register(ClerkBaseProvider())
register(IQM2Provider())
register(BallotpediaProvider())

__all__ = [
    "AgendaSource",
    "MeetingProvider",
    "ProviderError",
    "get_provider",
    "provider_names",
    "register",
]
