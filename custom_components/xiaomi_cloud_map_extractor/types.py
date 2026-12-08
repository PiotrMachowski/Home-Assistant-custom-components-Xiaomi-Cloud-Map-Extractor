from __future__ import annotations

from dataclasses import dataclass, field
from weakref import WeakSet

from aiohttp import ClientSession

from homeassistant.config_entries import ConfigEntry

from .coordinator import XiaomiCloudMapExtractorDataUpdateCoordinator


@dataclass
class XiaomiCloudMapExtractorRuntimeData:
    coordinator: XiaomiCloudMapExtractorDataUpdateCoordinator
    owned_sessions: WeakSet[ClientSession] = field(default_factory=WeakSet)

    @property
    def quota_guard_sessions(self):
        """Offer only sessions created by this entry's session factory."""
        return tuple(session for session in self.owned_sessions if not session.closed)


type XiaomiCloudMapExtractorConfigEntry = ConfigEntry[XiaomiCloudMapExtractorRuntimeData]
