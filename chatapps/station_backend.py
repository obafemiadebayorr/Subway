"""Local-only station backend for the in-app chat MCP contract."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import threads
from chatapps.backend_read import ReadOps
from chatapps.backend_write import WriteOps


@dataclass(frozen=True)
class Principal:
    provider: str
    subject: str


LOCAL_PRINCIPAL = Principal("local", "owner")


class LocalStationBackend(ReadOps, WriteOps):
    """ChatAppBackend implementation restricted to this station and LOCAL_PRINCIPAL."""

    def __init__(self, station_id: Optional[str] = None) -> None:
        self.station_id: str = station_id or threads._caller_station_id()

    def authorize(
        self,
        principal: Any,
        operation: str,
        station_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> None:
        _ = (operation, thread_id, task_id)
        if principal != LOCAL_PRINCIPAL:
            raise PermissionError("Local chat-app backend only permits LOCAL_PRINCIPAL")
        if station_id is not None and station_id != self.station_id:
            raise PermissionError("Requested station_id does not match local station")
