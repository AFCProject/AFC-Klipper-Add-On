# AFCProject Automated Filament Changer Software
#
# Copyright (C) 2024-2026 Armored Turtle
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, List, Optional

if TYPE_CHECKING:
    from afc_lib.utils.logger import AFC_logger
    from afc_lib.moonraker import AFC_moonraker

class AFC_PrintFileMetaData:
    """
    Wraps moonraker's file metadata lookup for the file currently being printed,
    caching the result so tool change count/temperatures can be read repeatedly
    without re-querying moonraker.
    """
    def __init__(self, moonraker: AFC_moonraker, logger: AFC_logger):
        """
        :param moonraker: Moonraker object to query file metadata from
        :param logger: Logger object to print debug/info messages to
        """
        self._moonraker = moonraker
        self.logger = logger
        self._filename: str = ""
        self._metadata: dict[str, Any] = {}

    @property
    def filename(self) -> str:
        """
        :return str: Filename that metadata is currently cached for
        """
        return self._filename

    def query_filename(self, value: str, on_fetched: Optional[Callable[[], None]] = None) -> None:
        """
        Sets current filename and queues a moonraker query for its metadata,
        caching the result for the `tool_change_count`/`tool_temperatures`
        properties once it arrives. Runs asynchronously since the only caller
        of this runs from a reactor timer during printing and can't block on
        the HTTP round trip.

        :param value: Filename to query moonraker and pull metadata for
        :param on_fetched: Called (on the reactor thread) once metadata has been
                           fetched and cached, or immediately if there's nothing
                           to fetch
        """
        self._filename = value
        if (self._moonraker
            and value):
            self._moonraker.get_file_metadata(
                value, lambda resp: self._apply_metadata(value, resp, on_fetched))
        elif on_fetched is not None:
            on_fetched()

    def _apply_metadata(self, filename: str, resp: Optional[dict[str, Any]],
                        on_fetched: Optional[Callable[[], None]]) -> None:
        """
        Caches a metadata query result, guarding against a stale response
        landing after filename has since changed again (e.g. the print ended
        and reset() ran, or a new print started, before this query returned).

        :param filename: Filename this response was fetched for
        :param resp: Metadata dict returned by moonraker, or None on failure
        :param on_fetched: Called once cached, if provided
        """
        if filename == self._filename:
            self._metadata = resp or {}
        if on_fetched is not None:
            on_fetched()

    @property
    def tool_change_count(self) -> int:
        """
        :return int: Number of filament change counts if `filament_change_count` is in
                     cached metadata, zero if not found
        """
        change_count = 0
        if (self._metadata
            and "filament_change_count" in self._metadata):
            change_count = self._metadata.get("filament_change_count", 0)
        else:
            self.logger.debug(f"Filament change count metadata not found for file:{self._filename}")
        return change_count

    @property
    def tool_temperatures(self) -> List[int]:
        """
        :return List[int]: Per-tool temperatures from cached metadata, empty list if not found
        """
        temperature_list = []
        if self._metadata:
            temperature_list = self._metadata.get("filament_temps", [])
            if not temperature_list:
                # Try and get variable thats used for snapmaker U1
                temperature_list = self._metadata.get("nozzle_temp", [])
        return temperature_list

    def reset(self) -> None:
        """
        Clears cached filename and metadata, used when a print ends/is reset so
        stale tool change/temperature data isn't reused for the next print.
        """
        self._filename = ""
        self._metadata = {}
