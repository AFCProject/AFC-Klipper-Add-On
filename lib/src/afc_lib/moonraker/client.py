# AFCProject Automated Filament Changer Software
#
# Copyright (C) 2024-2026 Armored Turtle
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import re
import traceback
import json
import threading
import chelper

from datetime import datetime
from queue import Queue
from urllib.request import (
    Request,
    urlopen
)
from urllib.parse import (
    urlencode,
    urljoin,
    quote
)

from urllib.error import (
    HTTPError
)

from typing import TYPE_CHECKING, Optional, Callable, Any, Union

if TYPE_CHECKING:
    from afc_lib.utils.logger import AFC_logger
    from reactor import SelectReactor as Reactor

class AFC_moonraker:
    """
    This class is used to communicate with moonraker to look up information and post
    data into moonrakers database

    Parameters
    ----------------
    port: String
        Port to connect to moonrakers localhost
    logger: AFC_logger
        AFC logger object to log and print to console
    """
    ERROR_STRING = "Error getting data from moonraker, check AFC.log for more information"
    REQUEST_TIMEOUT = 10
    # Unique marker queued to signal the write thread to shut down, compared
    # only by identity. A plain object() (rather than a nested class) avoids
    # coverage.py treating the class statement's own tiny code object as an
    # uncoverable extra branch.
    sentinel: object = object()
    def __init__(self, host: str, port: str, logger: AFC_logger, reactor: Reactor) -> None:
        """
        :param host: Moonraker host address, e.g. http://localhost
        :param port: Port to connect to moonrakers localhost
        :param logger: AFC logger object to log and print to console
        :param reactor: Klipper reactor object, used to schedule callbacks back
                        onto the reactor thread from the background writer thread
        """
        self.port           = port
        self.logger         = logger
        self.reactor        = reactor
        self.host           = f'{host.rstrip("/")}:{port}'
        self.database_url   = urljoin(self.host, "server/database/item")
        self.afc_stats_key  = "afc_stats"
        self.afc_stats: Optional[dict[str, Any]] = None
        self.last_stats_time: Optional[datetime] = None
        self._spoolman_version_str: Optional[str] = None
        self._lane_data     = False
        self.logger.debug(f"Moonraker url: {self.host}")
        self.FILENAME_PATH: str = "server/files/metadata?filename="

        # Fire-and-forget writes (stat updates, lane_data pushes, database
        # deletes) run on this background thread so a slow/hung moonraker
        # can't stall the reactor. A single worker keeps them ordered.
        self._write_thread_wait = True
        self._write_queue: Queue[tuple[Any, Any]] = Queue()
        self._write_thread = threading.Thread(target=self._write_worker, daemon=True,
                                              name="afc_moonraker")
        self._write_thread.start()

    def _log_async(self, log_fn: Callable[..., Any], message: str, **kwargs: Any) -> None:
        """
        Schedules a logger call to run on the reactor thread via
        register_async_callback. AFC_logger touches gcode/webhooks state that
        isn't safe to call from the background writer thread, and this is also
        safe to call from the main/reactor thread, so _get_results uses it
        for every log call regardless of which thread it's running on.

        :param log_fn: Bound AFC_logger method to call (e.g. self.logger.error)
        :param message: Message to log
        """
        self.reactor.register_async_callback(
            lambda et, log_fn=log_fn, message=message, kwargs=kwargs: log_fn(message, **kwargs))

    def join_thread(self) -> None:
        """
        Stops worker thread when klipper:disconnect happens
        """
        self._write_queue.put_nowait((self.sentinel, ""))
        self._write_thread_wait = False
        self._write_thread.join()

    def _write_worker(self) -> None:
        """
        Background thread loop that drains queued fire-and-forget moonraker
        requests (stat updates, lane_data pushes, database deletes) in the
        order they were queued. Runs for the life of the process (daemon
        thread) so it needs no explicit shutdown.
        """
        try:
            thread_name = threading.current_thread().name
            chelper.get_ffi()[1].set_thread_name(thread_name.encode("utf-8"))
        except:
            pass
        while self._write_thread_wait:
            func, args = self._write_queue.get()
            if func is self.sentinel:
                return
            try:
                func(*args)
            except Exception:
                self._log_async(self.logger.error, "Unexpected error in moonraker background writer")
                self._log_async(self.logger.debug, traceback.format_exc())

    def _get_results(self, url_string: Union[str, Request], print_error: bool=True,
                     missing_ok: bool=False) -> Optional[Any]:
        """
        Helper function to get results, check for errors and return data if successful

        :param url_string: URL encoded string or Request to fetch/post data to moonraker
        :param print_error: Set to True for error to be displayed in console/mainsail panel, setting
                            to False will still write error to log via debug message
        :param missing_ok: Set to True when a 404 is an expected "nothing there" answer, it is then
                           logged as a debug message instead of an error

        :returns: Returns result dictionary if data is valid, returns None if and error occurred
        """
        data = None
        # Only print error to console when set, else still print errors bug with debug
        # logger so that messages are still written to log for debugging purposes
        logger: Callable[..., None]
        if print_error:
            logger = self.logger.error
        else:
            logger = self.logger.debug

        try:
            with urlopen(url_string, timeout=self.REQUEST_TIMEOUT) as resp:
                if (resp.status >= 200
                    and resp.status <= 300):
                    data = json.load(resp)
                else:
                    self._log_async(logger, self.ERROR_STRING)
                    self._log_async(logger, f"Response: {resp.status} Reason: {resp.reason}")
        except HTTPError as e:
            if (missing_ok
                and e.code == 404):
                self._log_async(self.logger.debug, f"Moonraker has no entry for {e.filename}")
            else:
                self._log_async(logger, self.ERROR_STRING, traceback=traceback.format_exc())
        except:
            self._log_async(logger, self.ERROR_STRING, traceback=traceback.format_exc())
            data = None
        return data['result'] if data is not None else data

    def wait_for_moonraker(self, toolhead: Any, timeout: int=30) -> bool:
        """
        Function to wait for moonraker to start, times out after passed in timeout value

        :param toolhead: Toolhead object so that non blocking waits can happen
        :param timeout: Timeout out trying after this many seconds

        :return: Returns True if connected to moonraker and a timeout did no occur, returns False if
                 not connected after waiting max timeout value
        """
        self.logger.info(f"Waiting max {timeout}s for moonraker to connect")
        for i in range(0,timeout):
            resp = self._get_results(urljoin(self.host, 'server/info'), print_error=False)
            if resp is not None:
                self.logger.debug(f"Connected to moonraker after {i} tries")
                return True
            else:
                toolhead.dwell(1)
        self.logger.warning(f"Failed to connect to moonraker after {timeout} seconds, check AFC.log for more information")
        return False

    def get_spoolman_server(self) -> Optional[str]:
        """
        Queries moonraker to see if spoolman is configured, returns True when
        spoolman is configured

        :returns: Returns string for Spoolman IP, returns None if it is not configured
        """
        resp = self._get_results(urljoin(self.host, 'server/config'))
        # Check to make sure response is valid and spoolman exists in dictionary
        if (resp is not None
            and 'orig' in resp
            and 'spoolman' in resp['orig']):
            return str(resp['orig']['spoolman']['server'])     # check for spoolman and grab url
        else:
            self.logger.debug("Spoolman server is not defined")
            return None

    def get_file_metadata(self, filename: str, callback: Callable[[Optional[dict[str, Any]]], None]) -> None:
        """
        Queues a query for a print file's metadata to run on the background
        writer thread. Runs asynchronously because the only caller of this
        (print-start bookkeeping) runs from a reactor timer while printing
        and can't block on the HTTP round trip to moonraker.

        :param filename: Filename to query moonraker and pull metadata for
        :param callback: Called with the metadata dict (or None on failure)
                         once the query completes. Runs on the reactor thread.
        """
        self._write_queue.put_nowait((self._get_file_metadata_sync, (filename, callback)))

    def _get_file_metadata_sync(self, filename: str, callback: Callable[[Optional[dict[str, Any]]], None]) -> None:
        """
        Does the actual GET for a print file's metadata. Called from the
        background writer thread; schedules callback on the reactor thread.

        A file moonraker doesn't know (e.g. a firmware-generated virtual print such as Kalico's
        `PRINT_PA_TOWER`) has no metadata, which is not an error.

        :param filename: Filename to query moonraker and pull metadata for
        :param callback: Called with the metadata dict (or None on failure)
        """
        url = urljoin(self.host, f"{self.FILENAME_PATH}{quote(filename)}")
        resp: Optional[dict[str, Any]] = self._get_results(url, missing_ok=True)
        self.reactor.register_async_callback(lambda et, resp=resp: callback(resp))

    def get_afc_stats(self) -> Optional[dict[str, Any]]:
        """
        Queries moonraker database for all `afc_stats` entries and returns results if afc_stats exist.
        Function also caches results and refetches data if cache is older than 60s. This is done to help
        cut down on how much data is fetched from moonraker.

        :return: Dictionary of afc_stats entries, None if afc_stats entry does not exist
        """
        resp = None
        # Initially set to True since first time data always needs to be fetched
        refetch_data = True
        current_time = datetime.now()

        # Check to see if data is older than 60 seconds and refreshes
        if self.last_stats_time is not None:
            refetch_data = False
            delta = current_time - self.last_stats_time
            if delta.seconds > 60:
                refetch_data = True
                self.last_stats_time = current_time
        else:
            self.last_stats_time = datetime.now()

        # Cache results to keep queries to moonraker down
        if (self.afc_stats is None
            or refetch_data):
            resp = self._get_results(urljoin(self.database_url, f"?namespace={self.afc_stats_key}"))
            if resp is not None:
                self.afc_stats = resp
            else:
                self.logger.debug("AFC_stats not in database")
        values = None
        if self.afc_stats is not None:
            values = self.afc_stats['value']

        return values

    def update_afc_stats(self, key: str, value: Any) -> None:
        """
        Queues an update to afc_stats in moonrakers database with key, value pair.
        Runs on the background writer thread so the caller isn't blocked.

        :param key: The key indicating the field where the value should be inserted
        :param value: The value to insert into the database
        """
        self._write_queue.put_nowait((self._update_afc_stats_sync, (key, value)))

    def _update_afc_stats_sync(self, key: str, value: Any) -> None:
        """
        Does the actual POST to update afc_stats in moonrakers database.
        Called from the background writer thread.

        :param key: The key indicating the field where the value should be inserted
        :param value: The value to insert into the database
        """
        resp = None
        post_payload = {
            "request_method": "POST",
            "namespace": self.afc_stats_key,
            "key": key,
            "value": value
        }
        req = Request(self.database_url, urlencode(post_payload).encode())

        resp = self._get_results(req)
        if resp is None:
            self._log_async(self.logger.error,
                            f"Error when trying to update {key} in moonraker, see AFC.log for more info")

    def get_spool(self, id: int, callback: Callable[[Optional[dict[str, Any]]], None]) -> None:
        """
        Queues a query for a spool's data from spoolman (via moonrakers proxy)
        to run on the background writer thread. Runs asynchronously because
        this can be called from a load sequence and can't block on the HTTP
        round trip.

        :param id: SpoolID to lookup and fetch data from spoolman
        :param callback: Called with the spool data dict (or None if error
                         occurred or ID does not exist) once the query completes.
                         Runs on the reactor thread.
        """
        self._write_queue.put_nowait((self._get_spool_sync, (id, callback)))

    def _get_spool_sync(self, id: int, callback: Callable[[Optional[dict[str, Any]]], None]) -> None:
        """
        Does the actual GET for a spool's data from spoolman. Called from the
        background writer thread; schedules callback on the reactor thread.

        :param id: SpoolID to lookup and fetch data from spoolman
        :param callback: Called with the spool data dict (or None on failure)
        """
        request_payload = {
            "request_method": "GET",
            "path": f"/v1/spool/{id}"
        }
        spool_url = urljoin(self.host, 'server/spoolman/proxy')
        req = Request( spool_url, urlencode(request_payload).encode() )

        resp = self._get_results(req)
        if resp is None:
            self._log_async(self.logger.info, f"SpoolID: {id} not found")
        self.reactor.register_async_callback(lambda et, resp=resp: callback(resp))

    def get_spool_by_tag(self, tag_uid: str,
                         callback: Callable[[Optional[list[dict[str, Any]]]], None]) -> None:
        """
        Queues a query for a spool by its physical tag UID.
        Runs asynchronously on the background writer thread.

        :param tag_uid: Physical RFID tag UID to lookup in Spoolman
        :param callback: Called with the list of matching spools (or None on error)
        """
        self._write_queue.put_nowait((self._get_spool_by_tag_sync, (tag_uid, callback)))

    def _get_spool_by_tag_sync(self, tag_uid: str,
                               callback: Callable[[Optional[list[dict[str, Any]]]], None]) -> None:
        """
        Does the actual GET for a spool by its physical tag UID.
        Schedules the callback on the reactor thread.

        :param tag_uid: Physical RFID tag UID to lookup in Spoolman
        :param callback: Called with the response data (or None on failure)
        """
        request_payload = {
            "request_method": "GET",
            "path": "/v1/spool",
            "query": urlencode({"tag": tag_uid})
        }
        spool_url = urljoin(self.host, 'server/spoolman/proxy')
        req = Request(spool_url, urlencode(request_payload).encode())

        resp = self._get_results(req)
        self.reactor.register_async_callback(lambda et, resp=resp: callback(resp))

    def get_spoolman_version(self) -> Optional[str]:
        """
        Queries spoolman's own version via moonrakers proxy and caches it for
        `self.spoolman_version`. Called synchronously at moonraker connect time.

        :returns: Spoolman version string, e.g. `0.27.0`, or None if the query failed
        """
        request_payload = {
            "request_method": "GET",
            "path": "/v1/info"
        }
        info_url = urljoin(self.host, 'server/spoolman/proxy')
        req = Request(info_url, urlencode(request_payload).encode())

        resp = self._get_results(req)
        if (resp is not None
            and 'version' in resp):
            self._spoolman_version_str = str(resp['version'])
        else:
            self._spoolman_version_str = None
        return self._spoolman_version_str

    @property
    def spoolman_version(self) -> Optional[tuple[int, int, int]]:
        """
        Parsed `(major, minor, patch)` version of the cached Spoolman version, or None
        if `get_spoolman_version` hasn't been called yet or the cached string isn't in
        `major.minor.patch` form.
        """
        if self._spoolman_version_str is None:
            return None
        return self._parse_spoolman_version(self._spoolman_version_str)

    @staticmethod
    def _parse_spoolman_version(version: str) -> Optional[tuple[int, int, int]]:
        """
        Parses a Spoolman version string into a `(major, minor, patch)` tuple.

        :param version: Spoolman version string, e.g. `0.27.0`
        :return: Parsed version tuple, or None if `version` isn't in `major.minor.patch` form
        """
        match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+).*", version)
        if match is None:
            return None
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)))

    def check_for_td1(self) -> tuple[bool, bool, bool]:
        """
        Checks moonrakers server/config endpoint to see if user has `[td1]` and `[lane_data]`
        specified in their moonraker.conf file.

        :returns bool,bool,bool: True if `[td1] is defined,
                                 True if a TD-1 device is connected and found,
                                 True if `[lane_data]` is defined
        """
        td1 = False
        td1_defined = False
        resp = self._get_results(urljoin(self.host, 'server/config'))
        if resp is not None:
            if "td1" in resp['orig']:
                td1_defined = True
                td1_data = self.get_td1_data()
                if td1_data is not None and len(td1_data) > 0:
                    td1 = True

            if "lane_data" in resp['orig']:
                self._lane_data = True
        return td1_defined, td1, self._lane_data

    def get_td1_data(self) -> Optional[dict[str, Any]]:
        """
        Synchronous fetch for TD-1 data from moonrakers `machine/td1/data` endpoint.

        See get_td1_data_async() for the non-blocking version.

        :returns dict: Returns dictionary of TD-1 devices by serial numbers with their data,
                       returns None if no TD-1 devices are found
        """
        url = urljoin(self.host, "machine/td1/data")
        req = Request(url=url)
        resp = self._get_results(req)
        if (resp is not None
            and resp.get("devices")):
            return dict(resp["devices"])
        else:
            return None

    def get_td1_data_async(self, callback: Callable[[Optional[dict[str, Any]]], None]) -> None:
        """
        Queues a query for TD-1 device data to run on the background writer
        thread. Runs asynchronously because for situations where a fetch cannot
        block on the HTTP round trip during a print (eg. during a toolchange when printing).

        See get_td1_data() for the synchronous version.

        :param callback: Called with the TD-1 devices dict (or None on failure)
                         once the query completes. Runs on the reactor thread.
        """
        self._write_queue.put_nowait((self._get_td1_data_async_sync, (callback,)))

    def _get_td1_data_async_sync(self, callback: Callable[[Optional[dict[str, Any]]], None]) -> None:
        """
        Does the actual GET for TD-1 device data. Called from the background
        writer thread; schedules callback on the reactor thread.

        :param callback: Called with the TD-1 devices dict (or None on failure)
        """
        url = urljoin(self.host, "machine/td1/data")
        req = Request(url=url)
        resp = self._get_results(req)
        devices = resp["devices"] if resp is not None and "devices" in resp else None
        self.reactor.register_async_callback(lambda et, devices=devices: callback(devices))

    def reboot_td1(self, serial_number: str) -> Optional[dict[str, Any]]:
        """
        Send's TD-1 serial to moonrakers `machine/td1/reboot` endpoint to force restart TD-1
        device

        :param serial_number: Serial number of TD-1 device to reboot
        :return dict: Status of reboot,
                      "ok"-reboot happened successfully
                      "serial_error"-serial number was not supplied
                      "key_error"-serial number supplied is not correct
        """
        url = urljoin(self.host, "machine/td1/reboot")
        td1_reboot_payload = {
            "request_method": "POST",
            "serial": serial_number
        }
        req = Request( url, urlencode(td1_reboot_payload).encode())
        resp = self._get_results(req)
        return resp

    def send_lane_data(self, data: Any) -> None:
        """
        Queues lane data to be sent to moonrakers `machine/set_lane_data` endpoint so that
        other programs can query moonrakers `machine/lane_data` endpoint to see what lanes
        are loaded and what their colors are. Runs on the background writer thread so the
        caller isn't blocked.

        :params data: Data to send to endpoint
        """
        self._write_queue.put_nowait((self._send_lane_data_sync, (data,)))

    def _send_lane_data_sync(self, data: Any) -> None:
        """
        Does the actual POST of lane data to moonraker. Called from the
        background writer thread.

        :params data: Data to send to endpoint
        """
        # TODO: keeping lane data commented out just incase moonraker wants to add
        # back lane_data module
        # if self._lane_data:
        # url = urljoin( self.host, 'machine/set_lane_data')
        try:
            req = Request( url=self.database_url, data=json.dumps(data).encode(),
                        method="POST", headers={"Content-Type": "application/json"})
            if self._get_results(req) is None:
                self._log_async(self.logger.error, "Error sending lane data, check AFC.log for more information")
        except HTTPError as e:
            self._log_async(self.logger.error, "Error occurred when trying to send lane data to moonraker database,"+
                            "\nplease check AFC.log for more information.")
            self._log_async(self.logger.debug, f"{e}")

    def remove_database_entry(self, namespace: str, key: str) -> None:
        """
        Queues removal of an entry in moonrakers database. Runs on the
        background writer thread so the caller isn't blocked.

        :param namespace: Namespace for moonrakers database
        :param key: Key to delete from namespace
        """
        self._write_queue.put_nowait((self._remove_database_entry_sync, (namespace, key)))

    def _remove_database_entry_sync(self, namespace: str, key: str) -> None:
        """
        Does the actual DELETE of an entry from moonrakers database. Called
        from the background writer thread.

        :param namespace: Namespace for moonrakers database
        :param key: Key to delete from namespace
        """
        try:
            payload = {
                "request_method": "DELETE",
                "namespace": namespace,
                "key": key
            }
            req = Request( self.database_url, urlencode(payload).encode(), method="DELETE")
            with urlopen(req):
                pass
            self._log_async(self.logger.debug, f"Removing {key} from {namespace}")
        except HTTPError as e:
            self._log_async(self.logger.debug,
                            f"Error occurred when trying to delete {key} from {namespace} namespace")
            self._log_async(self.logger.debug, f"{e}")

    def delete_lane_data(self) -> None:
        """
        Function recursively delete's lane_data namespace from moonrakers database.
        Queries the current keys synchronously (only run once at boot), then queues
        each removal on the background writer thread via remove_database_entry.

        Purpose would be to remove data upon boot just incase someone when from a 8 lane
        system to a 4 lane system, removing and then readding will make sure database has
        current up to date data.
        """
        resp = self._get_results(urljoin(self.database_url, "?namespace=lane_data"), print_error=False)
        if resp is not None:
            value = resp.get("value")
            for key in value.keys():
                self.remove_database_entry("lane_data", key)

    def trigger_db_backup(self) -> bool:
        """
        Triggers moonrakers database backup with moonrakers default naming scheme
        """
        error = False
        try:
            req = Request( urljoin(self.host, 'server/database/backup'), method="POST",
                          headers={"Content-Type": "application/json"})
            resp = self._get_results(req)
            if resp is None:
                self.logger.error("Error trying to backup moonraker database, check AFC.log for more information")
                error = True
            else:
                self.logger.info(f"Moonrakers database backed up to {resp['backup_path']}")
        except HTTPError as e:
            self.logger.error("Error occurred when trying to backup moonraker database,"+
                              "\nplease check AFC.log for more information.")
            self.logger.debug(f"{e}")
            error = True
        return error
