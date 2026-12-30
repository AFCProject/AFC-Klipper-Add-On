"""
Unit tests for afc_lib's afc_lib/moonraker/client.py

Covers:
  - AFC_moonraker
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch
import pytest

from urllib.error import HTTPError

from afc_lib.moonraker import AFC_moonraker


# ── AFC_moonraker ─────────────────────────────────────────────────────────────
class TestAFCMoonraker:
    def _make_moonraker(self, host="http://localhost", port="7125"):
        from tests.conftest import MockLogger, MockReactor
        logger = MockLogger()
        reactor = MockReactor()
        # Run register_async_callback callbacks immediately by default so most
        # tests can assert on logger.messages the same way they would if the
        # log call happened inline; tests that care about the deferral itself
        # override this to inspect the raw callback instead.
        reactor.register_async_callback = lambda cb, waketime=None: cb(0.0)
        mr = AFC_moonraker(host, port, logger, reactor)
        # The real background writer thread is already parked on the original
        # queue at this point (blocked in queue.get()); swapping it out here
        # keeps tests deterministic instead of racing the live thread.
        mr._write_queue = MagicMock()
        return mr

    def test_init_sets_host_with_port(self):
        mr = self._make_moonraker("http://localhost", "7125")
        assert "7125" in mr.host

    def test_init_strips_trailing_slash(self):
        mr = self._make_moonraker("http://localhost/", "7125")
        assert not mr.host.endswith("//")

    def test_init_default_stats_none(self):
        mr = self._make_moonraker()
        assert mr.afc_stats is None
        assert mr.last_stats_time is None

    def test_get_results_connection_error_returns_none(self):
        mr = self._make_moonraker()
        with patch("afc_lib.moonraker.client.urlopen",
                  side_effect=Exception("connection refused")):
            result = mr._get_results("http://localhost:7125/server/info", print_error=False)
        assert result is None

    def test_get_results_status_above_300_returns_none(self):
        """Independent coverage of the `resp.status <= 300` operand of
        `resp.status >= 200 and resp.status <= 300`: a status of 500 keeps
        the >=200 operand True while failing <=300."""
        mr = self._make_moonraker()
        mock_resp = MagicMock()
        mock_resp.status = 500
        mock_resp.reason = "Internal Server Error"
        # __enter__ must return mock_resp itself, otherwise `with urlopen(...) as resp`
        # binds resp to an unrelated auto-generated mock whose .status is never really
        # 500, and the code falls into the broad except: branch instead of the
        # intended non-2xx-status else: branch.
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        # __init__ already logged its own "Moonraker url: ..." debug message,
        # so compare only what _get_results appends from here on -- an exact
        # list, in order, not just membership, per the repository test contract.
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen", return_value=mock_resp):
            result = mr._get_results("http://localhost:7125/server/info", print_error=False)
        assert result is None
        assert mr.logger.messages[messages_before:] == [
            ("debug", mr.ERROR_STRING),
            ("debug", "Response: 500 Reason: Internal Server Error"),
        ]

    def test_get_results_status_below_200_returns_none(self):
        """Independent coverage of the `resp.status >= 200` operand: a
        status of 100 keeps the <=300 operand True while failing >=200."""
        mr = self._make_moonraker()
        mock_resp = MagicMock()
        mock_resp.status = 100
        mock_resp.reason = "Continue"
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen", return_value=mock_resp):
            result = mr._get_results("http://localhost:7125/server/info", print_error=False)
        assert result is None
        assert mr.logger.messages[messages_before:] == [
            ("debug", mr.ERROR_STRING),
            ("debug", "Response: 100 Reason: Continue"),
        ]

    def test_get_results_success_returns_data(self):
        mr = self._make_moonraker()
        payload = {"result": {"state": "ready"}}
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        with patch("afc_lib.moonraker.client.urlopen", return_value=mock_resp), \
             patch("afc_lib.moonraker.client.json.load", return_value=payload):
            result = mr._get_results("http://localhost:7125/server/info")
        assert result == {"state": "ready"}

    def test_update_afc_stats_queues_sync_write(self):
        mr = self._make_moonraker()
        mr.update_afc_stats("some.key", 10)
        mr._write_queue.put_nowait.assert_called_once_with(
            (mr._update_afc_stats_sync, ("some.key", 10)))

    def test_update_afc_stats_sync_logs_on_failure(self):
        mr = self._make_moonraker()
        init_messages = list(mr.logger.messages)
        mr._get_results = MagicMock(return_value=None)
        mr._update_afc_stats_sync("some.key", 10)
        assert mr.logger.messages == init_messages + [
            ("error", "Error when trying to update some.key in moonraker, see AFC.log for more info"),
        ]

    def test_update_afc_stats_sync_no_error_on_success(self):
        mr = self._make_moonraker()
        init_messages = list(mr.logger.messages)
        mr._get_results = MagicMock(return_value={"value": "ok"})
        mr._update_afc_stats_sync("some.key", 10)
        assert mr.logger.messages == init_messages

    def test_get_spool_queues_sync_read(self):
        mr = self._make_moonraker()
        callback = MagicMock()
        mr.get_spool(42, callback)
        mr._write_queue.put_nowait.assert_called_once_with(
            (mr._get_spool_sync, (42, callback)))
        callback.assert_not_called()

    def test_get_spool_sync_not_found_logs_info(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        callback = MagicMock()
        mr._get_spool_sync(42, callback)
        callback.assert_called_once_with(None)
        infos = [m for lvl, m in mr.logger.messages if lvl == "info"]
        assert any("42" in m for m in infos)

    def test_get_file_metadata_queues_sync_read(self):
        mr = self._make_moonraker()
        callback = MagicMock()
        mr.get_file_metadata("test.gcode", callback)
        mr._write_queue.put_nowait.assert_called_once_with(
            (mr._get_file_metadata_sync, ("test.gcode", callback)))
        callback.assert_not_called()

    def test_get_file_metadata_sync_returns_resp_when_found(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"filament_change_count": 3})
        callback = MagicMock()
        mr._get_file_metadata_sync("test.gcode", callback)
        callback.assert_called_once_with({"filament_change_count": 3})

    def test_get_file_metadata_sync_returns_none_on_failure(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        callback = MagicMock()
        mr._get_file_metadata_sync("test.gcode", callback)
        callback.assert_called_once_with(None)

    def test_get_file_metadata_sync_queries_correct_url(self):
        from urllib.parse import urljoin, quote
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        mr._get_file_metadata_sync("sub dir/test file.gcode", MagicMock())
        queried_url = mr._get_results.call_args[0][0]
        expected_url = urljoin(
            mr.host, f"{mr.FILENAME_PATH}{quote('sub dir/test file.gcode')}")
        assert queried_url == expected_url

    def test_get_spoolman_server_returns_none_when_missing(self):
        """Independent coverage of the `'spoolman' in resp['orig']` operand:
        resp and 'orig' are both present, only 'spoolman' is absent."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"orig": {}})
        result = mr.get_spoolman_server()
        assert result is None

    def test_get_spoolman_server_returns_none_when_resp_is_none(self):
        """Independent coverage of the `resp is not None` operand: the
        server/config query itself fails, so the other operands are never
        reached at all."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        result = mr.get_spoolman_server()
        assert result is None

    def test_get_spoolman_server_returns_none_when_orig_key_missing(self):
        """Independent coverage of the `'orig' in resp` operand: resp is
        present but has no 'orig' key at all."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"other": {}})
        result = mr.get_spoolman_server()
        assert result is None

    def test_get_spoolman_server_returns_url_when_present(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(
            return_value={"orig": {"spoolman": {"server": "http://spoolman:7912"}}}
        )
        result = mr.get_spoolman_server()
        assert result == "http://spoolman:7912"

    def test_get_afc_stats_returns_none_on_empty_db(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        result = mr.get_afc_stats()
        assert result is None

    def test_get_afc_stats_returns_cached_after_first_call(self):
        mr = self._make_moonraker()
        payload = {"value": {"toolchange_count": {"total": 10}}}
        mr._get_results = MagicMock(return_value=payload)
        first = mr.get_afc_stats()
        # Second call should use cache (but still calls _get_results when
        # afc_stats is populated, unless last_stats_time is very recent)
        assert first is not None

    def test_check_for_td1_no_td1_in_config(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"orig": {}})
        td1_defined, td1, lane_data = mr.check_for_td1()
        assert td1_defined is False
        assert td1 is False
        assert lane_data is False

    # ── wait_for_moonraker ────────────────────────────────────────────────────

    def test_wait_for_moonraker_connects_immediately_returns_true(self):
        mr = self._make_moonraker()
        toolhead = MagicMock()
        mr._get_results = MagicMock(return_value={"klippy": "ready"})
        result = mr.wait_for_moonraker(toolhead, timeout=5)
        assert result is True
        toolhead.dwell.assert_not_called()

    def test_wait_for_moonraker_connects_after_retries(self):
        mr = self._make_moonraker()
        toolhead = MagicMock()
        mr._get_results = MagicMock(side_effect=[None, None, {"klippy": "ready"}])
        result = mr.wait_for_moonraker(toolhead, timeout=5)
        assert result is True
        assert toolhead.dwell.call_count == 2

    def test_wait_for_moonraker_timeout_returns_false(self):
        mr = self._make_moonraker()
        toolhead = MagicMock()
        mr._get_results = MagicMock(return_value=None)
        result = mr.wait_for_moonraker(toolhead, timeout=3)
        assert result is False
        warnings = [m for lvl, m in mr.logger.messages if lvl == "warning"]
        assert len(warnings) == 1

    # ── get_td1_data ──────────────────────────────────────────────────────────

    def test_get_td1_data_returns_devices_on_success(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"devices": {"SN123": {}}})
        result = mr.get_td1_data()
        assert result == {"SN123": {}}

    def test_get_td1_data_returns_none_when_no_devices_key(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"other": "data"})
        result = mr.get_td1_data()
        assert result is None

    def test_get_td1_data_returns_none_when_devices_key_is_null(self):
        """The "devices" key can be present but null (e.g. no TD-1 devices
        configured yet); this must return None gracefully rather than
        raising TypeError from dict(None)."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"devices": None})
        result = mr.get_td1_data()
        assert result is None

    def test_get_td1_data_returns_none_on_failure(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        result = mr.get_td1_data()
        assert result is None

    # ── get_td1_data_async ───────────────────────────────────────────────────

    def test_get_td1_data_async_queues_sync_read(self):
        mr = self._make_moonraker()
        callback = MagicMock()
        mr.get_td1_data_async(callback)
        mr._write_queue.put_nowait.assert_called_once_with(
            (mr._get_td1_data_async_sync, (callback,)))
        callback.assert_not_called()

    def test_get_td1_data_async_sync_returns_devices_on_success(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"devices": {"SN123": {}}})
        callback = MagicMock()
        mr._get_td1_data_async_sync(callback)
        callback.assert_called_once_with({"SN123": {}})

    def test_get_td1_data_async_sync_returns_none_when_no_devices_key(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"other": "data"})
        callback = MagicMock()
        mr._get_td1_data_async_sync(callback)
        callback.assert_called_once_with(None)

    def test_get_td1_data_async_sync_returns_none_on_failure(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        callback = MagicMock()
        mr._get_td1_data_async_sync(callback)
        callback.assert_called_once_with(None)

    # ── reboot_td1 ───────────────────────────────────────────────────────────

    def test_reboot_td1_returns_response(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"status": "ok"})
        result = mr.reboot_td1("SN12345")
        assert result == {"status": "ok"}

    def test_reboot_td1_returns_none_on_failure(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        result = mr.reboot_td1("SN12345")
        assert result is None

    # ── send_lane_data ────────────────────────────────────────────────────────

    def test_send_lane_data_queues_sync_write(self):
        mr = self._make_moonraker()
        data = {"lane1": {"color": "red"}}
        mr.send_lane_data(data)
        mr._write_queue.put_nowait.assert_called_once_with(
            (mr._send_lane_data_sync, (data,)))

    def test_send_lane_data_sync_logs_error_on_failure(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        mr._send_lane_data_sync({"lane1": {"color": "red"}})
        errors = [m for lvl, m in mr.logger.messages if lvl == "error"]
        assert len(errors) == 1

    def test_send_lane_data_sync_success_no_error(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"value": "ok"})
        mr._send_lane_data_sync({"lane1": {"color": "red"}})
        errors = [m for lvl, m in mr.logger.messages if lvl == "error"]
        assert len(errors) == 0

    # ── remove_database_entry ─────────────────────────────────────────────────

    def test_remove_database_entry_queues_sync_write(self):
        mr = self._make_moonraker()
        mr.remove_database_entry("lane_data", "lane1")
        mr._write_queue.put_nowait.assert_called_once_with(
            (mr._remove_database_entry_sync, ("lane_data", "lane1")))

    def test_remove_database_entry_sync_calls_urlopen(self):
        mr = self._make_moonraker()
        with patch("afc_lib.moonraker.client.urlopen") as mock_urlopen:
            mr._remove_database_entry_sync("lane_data", "lane1")
        mock_urlopen.assert_called_once()

    def test_remove_database_entry_sync_logs_debug_on_http_error(self):
        mr = self._make_moonraker()
        with patch("afc_lib.moonraker.client.urlopen",
                   side_effect=HTTPError(None, 404, "Not Found", {}, None)):
            mr._remove_database_entry_sync("lane_data", "missing_key")
        debug_msgs = [m for lvl, m in mr.logger.messages if lvl == "debug"]
        assert len(debug_msgs) > 0

    # ── delete_lane_data ──────────────────────────────────────────────────────

    def test_delete_lane_data_calls_remove_for_each_key(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(
            return_value={"value": {"lane1": {}, "lane2": {}}}
        )
        mr.remove_database_entry = MagicMock()
        mr.delete_lane_data()
        assert mr.remove_database_entry.call_count == 2

    def test_delete_lane_data_no_op_on_none_response(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        mr.remove_database_entry = MagicMock()
        mr.delete_lane_data()
        mr.remove_database_entry.assert_not_called()

    # ── trigger_db_backup ─────────────────────────────────────────────────────

    def test_trigger_db_backup_success_logs_path_and_returns_false(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"backup_path": "/tmp/backup.db"})
        error = mr.trigger_db_backup()
        assert error is False
        infos = [m for lvl, m in mr.logger.messages if lvl == "info"]
        assert any("/tmp/backup.db" in m for m in infos)

    def test_trigger_db_backup_failure_returns_true(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        error = mr.trigger_db_backup()
        assert error is True
        errors = [m for lvl, m in mr.logger.messages if lvl == "error"]
        assert len(errors) == 1

    def test_get_spool_sync_returns_resp_when_found(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"id": 42, "name": "PLA"})
        callback = MagicMock()
        mr._get_spool_sync(42, callback)
        callback.assert_called_once_with({"id": 42, "name": "PLA"})

    def test_get_spool_by_tag_queues_sync_read(self):
        mr = self._make_moonraker()
        callback = MagicMock()
        mr.get_spool_by_tag("04A2B3C4", callback)
        mr._write_queue.put_nowait.assert_called_once_with(
            (mr._get_spool_by_tag_sync, ("04A2B3C4", callback)))
        callback.assert_not_called()

    def test_get_spool_by_tag_sync_sends_tag_query(self):
        from urllib.parse import parse_qs
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=[])
        mr._get_spool_by_tag_sync("04A2B3C4", MagicMock())
        req = mr._get_results.call_args.args[0]
        assert req.full_url == "http://localhost:7125/server/spoolman/proxy"
        assert parse_qs(req.data.decode()) == {
            "request_method": ["GET"],
            "path": ["/v1/spool"],
            "query": ["tag=04A2B3C4"],
        }

    def test_get_spool_by_tag_sync_returns_spools(self):
        mr = self._make_moonraker()
        init_messages = list(mr.logger.messages)
        spools = [{"id": 17, "tags": [{"uid": "04A2B3C4"}]}]
        mr._get_results = MagicMock(return_value=spools)
        callback = MagicMock()
        mr._get_spool_by_tag_sync("04A2B3C4", callback)
        callback.assert_called_once_with(spools)
        assert mr.logger.messages == init_messages

    def test_get_spool_by_tag_sync_passes_none_on_failure(self):
        mr = self._make_moonraker()
        init_messages = list(mr.logger.messages)
        mr._get_results = MagicMock(return_value=None)
        callback = MagicMock()
        mr._get_spool_by_tag_sync("04A2B3C4", callback)
        callback.assert_called_once_with(None)
        assert mr.logger.messages == init_messages

    # ── get_spoolman_version ─────────────────────────────────────────────────

    def test_get_spoolman_version_sends_info_query(self):
        from urllib.parse import parse_qs
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"version": "0.27.0"})
        mr.get_spoolman_version()
        req = mr._get_results.call_args.args[0]
        assert req.full_url == "http://localhost:7125/server/spoolman/proxy"
        assert parse_qs(req.data.decode()) == {
            "request_method": ["GET"],
            "path": ["/v1/info"],
        }

    def test_get_spoolman_version_returns_and_caches_raw_version(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"version": "0.27.0"})
        result = mr.get_spoolman_version()
        assert result == "0.27.0"
        assert mr.spoolman_version == (0, 27, 0)

    def test_get_spoolman_version_returns_none_when_resp_is_none(self):
        """Independent coverage of the `resp is not None` operand."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        result = mr.get_spoolman_version()
        assert result is None
        assert mr.spoolman_version is None

    def test_get_spoolman_version_returns_none_when_version_key_missing(self):
        """Independent coverage of the `'version' in resp` operand."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"other": "data"})
        result = mr.get_spoolman_version()
        assert result is None
        assert mr.spoolman_version is None

    def test_get_spoolman_version_clears_stale_cached_version_on_failure(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"version": "0.27.0"})
        mr.get_spoolman_version()
        mr._get_results = MagicMock(return_value=None)
        mr.get_spoolman_version()
        assert mr.spoolman_version is None

    # ── spoolman_version property ────────────────────────────────────────────

    def test_spoolman_version_is_none_before_any_query(self):
        mr = self._make_moonraker()
        assert mr.spoolman_version is None

    def test_spoolman_version_parses_cached_raw_string(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"version": "0.27.1-dev"})
        mr.get_spoolman_version()
        assert mr.spoolman_version == (0, 27, 1)

    def test_spoolman_version_returns_none_for_malformed_cached_string(self):
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"version": "not.a.version"})
        mr.get_spoolman_version()
        assert mr.spoolman_version is None

    # ── _parse_spoolman_version ──────────────────────────────────────────────

    def test_parse_spoolman_version_parses_standard_version(self):
        assert AFC_moonraker._parse_spoolman_version("0.27.0") == (0, 27, 0)

    def test_parse_spoolman_version_parses_version_with_suffix(self):
        assert AFC_moonraker._parse_spoolman_version("0.27.1-dev") == (0, 27, 1)

    def test_parse_spoolman_version_malformed_returns_none(self):
        assert AFC_moonraker._parse_spoolman_version("not.a.version") is None

    def test_parse_spoolman_version_missing_patch_returns_none(self):
        assert AFC_moonraker._parse_spoolman_version("0.27") is None

    def test_check_for_td1_with_td1_in_config_and_data(self):
        """Covers td1-in-orig-config-and-data-returned."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"orig": {"td1": True, "lane_data": True}})
        mr.get_td1_data = MagicMock(return_value={"SN123": {}})
        td1_defined, td1, lane_data = mr.check_for_td1()
        assert td1_defined is True
        assert td1 is True
        assert lane_data is True

    def test_check_for_td1_with_lane_data_only(self):
        """Covers lane_data in orig config sets _lane_data True."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"orig": {"lane_data": True}})
        _, _, lane_data = mr.check_for_td1()
        assert lane_data is True

    def test_check_for_td1_no_response_returns_all_false(self):
        """When the server/config query itself fails (_get_results returns
        None), both nested checks must be skipped entirely."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)
        td1_defined, td1, lane_data = mr.check_for_td1()
        assert td1_defined is False
        assert td1 is False
        assert lane_data is False

    def test_check_for_td1_defined_but_no_devices_found(self):
        """Independent coverage of the `td1_data is not None` operand of
        `td1_data is not None and len(td1_data) > 0`: get_td1_data() returns
        None outright -- td1_defined must still be True, but td1 (device
        found) must stay False."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"orig": {"td1": True}})
        mr.get_td1_data = MagicMock(return_value=None)
        td1_defined, td1, lane_data = mr.check_for_td1()
        assert td1_defined is True
        assert td1 is False
        assert lane_data is False

    def test_check_for_td1_defined_but_devices_dict_empty(self):
        """Independent coverage of the `len(td1_data) > 0` operand:
        get_td1_data() returns a non-None but empty dict (no devices),
        keeping td1_data is not None True while len(...) > 0 is False."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value={"orig": {"td1": True}})
        mr.get_td1_data = MagicMock(return_value={})
        td1_defined, td1, lane_data = mr.check_for_td1()
        assert td1_defined is True
        assert td1 is False
        assert lane_data is False

    def test_get_afc_stats_second_call_uses_cache_path(self):
        """Independent coverage of both operands of `self.afc_stats is None
        or refetch_data` being False together: once afc_stats is already
        populated and less than 60s have passed, the second call must not
        refetch at all."""
        mr = self._make_moonraker()
        payload = {"value": {"tc": 5}}
        mr._get_results = MagicMock(return_value=payload)
        mr.get_afc_stats()        # first call: populates afc_stats, sets last_stats_time
        mr.get_afc_stats()        # second call: afc_stats set + <60s elapsed -> cached, no refetch
        assert mr._get_results.call_count == 1

    def test_get_afc_stats_none_cached_refetches_even_within_60_seconds(self):
        """Independent coverage of the `self.afc_stats is None` operand:
        even with refetch_data False (well under 60s), a still-empty cache
        from a previously failed fetch must trigger a refetch on its own."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(return_value=None)  # every fetch "fails"
        mr.get_afc_stats()  # first call: fetch fails, afc_stats stays None
        mr.get_afc_stats()  # second call: refetch_data is False, but afc_stats is still None
        assert mr._get_results.call_count == 2

    def test_get_afc_stats_refetches_after_60_seconds(self):
        """delta > 60s -> refetch_data=True, update last_stats_time."""
        from datetime import datetime
        mr = self._make_moonraker()
        payload = {"value": {"tc": 5}}
        mr._get_results = MagicMock(return_value=payload)

        t0 = datetime(2024, 1, 1, 12, 0, 0)
        t1 = datetime(2024, 1, 1, 12, 1, 5)  # 65 seconds later

        with patch("afc_lib.moonraker.client.datetime") as mock_dt:
            mock_dt.now.side_effect = [t0, t0, t1]  # first call: 2x now(), second call: once
            mr.get_afc_stats()  # first call: sets last_stats_time to t0
            mr.get_afc_stats()  # second call: delta = 65s > 60 -> refetch
        # Two _get_results calls: once per call since refetch was triggered
        assert mr._get_results.call_count == 2

    def test_send_lane_data_sync_http_error_logs_error(self):
        """HTTPError propagated from _get_results."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(
            side_effect=HTTPError(None, 500, "Internal Server Error", {}, None)
        )
        mr._send_lane_data_sync({"lane1": {"color": "red"}})
        errors = [m for lvl, m in mr.logger.messages if lvl == "error"]
        assert len(errors) >= 1

    def test_trigger_db_backup_http_error_returns_true(self):
        """HTTPError from _get_results in trigger_db_backup."""
        mr = self._make_moonraker()
        mr._get_results = MagicMock(
            side_effect=HTTPError(None, 503, "Service Unavailable", {}, None)
        )
        error = mr.trigger_db_backup()
        assert error is True
        errors = [m for lvl, m in mr.logger.messages if lvl == "error"]
        assert len(errors) >= 1


# ── AFC_moonraker._get_results HTTP errors ──────────────────────────────────

METADATA_URL = "http://localhost:7125/server/files/metadata?filename=PA%20tower"


def _http_error(code: int, reason: str) -> HTTPError:
    return HTTPError(METADATA_URL, code, reason, {}, None)


class TestAFCMoonrakerGetResults:
    def _make_moonraker(self) -> AFC_moonraker:
        return TestAFCMoonraker()._make_moonraker()

    def test_missing_ok_404_logs_debug_only_and_returns_none(self):
        mr = self._make_moonraker()
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen", side_effect=_http_error(404, "Not Found")):
            result = mr._get_results(METADATA_URL, missing_ok=True)
        assert result is None
        assert mr.logger.messages[messages_before:] == [
            ("debug", "Moonraker has no entry for "
                      "http://localhost:7125/server/files/metadata?filename=PA%20tower"),
        ]

    def test_404_without_missing_ok_is_an_error(self):
        mr = self._make_moonraker()
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen", side_effect=_http_error(404, "Not Found")):
            result = mr._get_results(METADATA_URL)
        assert result is None
        assert mr.logger.messages[messages_before:] == [("error", mr.ERROR_STRING)]

    def test_missing_ok_does_not_hide_a_server_error(self):
        mr = self._make_moonraker()
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen",
                   side_effect=_http_error(500, "Internal Server Error")):
            result = mr._get_results(METADATA_URL, missing_ok=True)
        assert result is None
        assert mr.logger.messages[messages_before:] == [("error", mr.ERROR_STRING)]

    def test_http_error_with_print_error_false_logs_debug(self):
        mr = self._make_moonraker()
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen",
                   side_effect=_http_error(500, "Internal Server Error")):
            result = mr._get_results(METADATA_URL, print_error=False)
        assert result is None
        assert mr.logger.messages[messages_before:] == [("debug", mr.ERROR_STRING)]

    def test_missing_ok_does_not_hide_moonraker_unreachable(self):
        from urllib.error import URLError
        mr = self._make_moonraker()
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen", side_effect=URLError("connection refused")):
            result = mr._get_results(METADATA_URL, missing_ok=True)
        assert result is None
        assert mr.logger.messages[messages_before:] == [("error", mr.ERROR_STRING)]

    def test_missing_ok_does_not_hide_bad_json(self):
        mr = self._make_moonraker()
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen", return_value=mock_resp), \
             patch("afc_lib.moonraker.client.json.load", side_effect=ValueError("bad json")):
            result = mr._get_results(METADATA_URL, missing_ok=True)
        assert result is None
        assert mr.logger.messages[messages_before:] == [("error", mr.ERROR_STRING)]


class TestAFCMoonrakerGetFileMetadataSync:
    def _make_moonraker(self) -> AFC_moonraker:
        return TestAFCMoonraker()._make_moonraker()

    def test_file_moonraker_does_not_know_is_not_an_error(self):
        mr = self._make_moonraker()
        callback = MagicMock()
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen", side_effect=_http_error(404, "Not Found")):
            mr._get_file_metadata_sync("PA tower", callback)
        callback.assert_called_once_with(None)
        assert mr.logger.messages[messages_before:] == [
            ("debug", "Moonraker has no entry for "
                      "http://localhost:7125/server/files/metadata?filename=PA%20tower"),
        ]

    def test_moonraker_failure_is_still_an_error(self):
        mr = self._make_moonraker()
        callback = MagicMock()
        messages_before = len(mr.logger.messages)
        with patch("afc_lib.moonraker.client.urlopen",
                   side_effect=_http_error(503, "Service Unavailable")):
            mr._get_file_metadata_sync("PA tower", callback)
        callback.assert_called_once_with(None)
        assert mr.logger.messages[messages_before:] == [("error", mr.ERROR_STRING)]


# ── AFC_moonraker background writer ─────────────────────────────────────────

class TestAFCMoonrakerBackgroundWriter:
    def _make_moonraker_with_real_reactor_hook(self):
        """Build an AFC_moonraker but capture the register_async_callback
        call instead of running it immediately, so tests can drive it by hand."""
        from tests.conftest import MockLogger, MockReactor
        logger = MockLogger()
        reactor = MockReactor()
        reactor.register_async_callback = MagicMock()
        mr = AFC_moonraker("http://localhost", "7125", logger, reactor)
        # The constructor already started a real worker parked on the real
        # queue; stop and join it before swapping the queue for a MagicMock,
        # otherwise it stays blocked on the orphaned real queue forever and
        # leaks a daemon thread per test.
        mr._write_queue.put_nowait((mr.sentinel, ()))
        mr._write_thread.join(timeout=5)
        mr._write_queue = MagicMock()
        return mr

    def test_init_starts_background_writer_thread(self):
        from tests.conftest import MockLogger, MockReactor
        mr = AFC_moonraker("http://localhost", "7125", MockLogger(), MockReactor())
        assert mr._write_thread.is_alive()
        assert mr._write_thread.daemon is True
        assert mr._write_thread.name == "afc_moonraker"

    def test_log_async_schedules_callback_on_reactor(self):
        mr = self._make_moonraker_with_real_reactor_hook()
        log_fn = MagicMock()
        mr._log_async(log_fn, "hello", traceback="tb")
        mr.reactor.register_async_callback.assert_called_once()
        scheduled_cb = mr.reactor.register_async_callback.call_args[0][0]
        log_fn.assert_not_called()
        scheduled_cb(0.0)
        log_fn.assert_called_once_with("hello", traceback="tb")

    def test_write_worker_processes_queued_call_then_loops(self):
        """Drives exactly one loop iteration: the second queue.get() raises
        to break out of the otherwise-infinite loop deterministically."""
        mr = self._make_moonraker_with_real_reactor_hook()
        called = []
        mr._write_queue.get.side_effect = [
            (lambda a, b: called.append((a, b)), (1, 2)),
            RuntimeError("stop test loop"),
        ]

        with pytest.raises(RuntimeError, match="stop test loop"):
            mr._write_worker()

        assert called == [(1, 2)]

    def test_write_worker_survives_exception_and_logs_it(self):
        """A queued call that raises must not kill the worker loop -- it
        should be caught, logged, and the loop must continue to the next item."""
        mr = self._make_moonraker_with_real_reactor_hook()

        def boom():
            raise ValueError("kaboom")

        mr._write_queue.get.side_effect = [
            (boom, ()),
            RuntimeError("stop test loop"),
        ]

        with pytest.raises(RuntimeError, match="stop test loop"):
            mr._write_worker()

        scheduled_calls = mr.reactor.register_async_callback.call_args_list
        assert len(scheduled_calls) == 2
        scheduled_calls[0][0][0](0.0)
        scheduled_calls[1][0][0](0.0)
        errors = [m for lvl, m in mr.logger.messages if lvl == "error"]
        debug_msgs = [m for lvl, m in mr.logger.messages if lvl == "debug"]
        assert errors == ["Unexpected error in moonraker background writer"]
        assert any("kaboom" in m for m in debug_msgs)

    def test_write_worker_sets_os_thread_name(self):
        mr = self._make_moonraker_with_real_reactor_hook()
        mr._write_queue.get.side_effect = [RuntimeError("stop test loop")]
        fake_ffi_lib = MagicMock()

        with patch("chelper.get_ffi", return_value=(MagicMock(), fake_ffi_lib)):
            with pytest.raises(RuntimeError, match="stop test loop"):
                mr._write_worker()

        fake_ffi_lib.set_thread_name.assert_called_once_with(
            threading.current_thread().name.encode("utf-8"))

    def test_write_worker_survives_exception_setting_thread_name(self):
        """A failure naming the OS thread (e.g. chelper unavailable) must not
        stop the worker from processing queued calls."""
        mr = self._make_moonraker_with_real_reactor_hook()
        called = []
        mr._write_queue.get.side_effect = [
            (lambda a, b: called.append((a, b)), (1, 2)),
            RuntimeError("stop test loop"),
        ]

        with patch("chelper.get_ffi", side_effect=Exception("boom")):
            with pytest.raises(RuntimeError, match="stop test loop"):
                mr._write_worker()

        assert called == [(1, 2)]

    def test_join_thread_clears_write_thread_wait_flag(self):
        mr = self._make_moonraker_with_real_reactor_hook()
        mr._write_thread_wait = True
        mr.join_thread()
        assert mr._write_thread_wait is False

    def test_join_thread_puts_sentinel_on_write_queue(self):
        mr = self._make_moonraker_with_real_reactor_hook()
        mr.join_thread()
        mr._write_queue.put_nowait.assert_called_once_with((mr.sentinel, ""))

    def test_write_worker_returns_on_sentinel_without_calling_it(self):
        """join_thread queues (sentinel, ""); the worker must return instead
        of trying to call the sentinel class as a function."""
        mr = self._make_moonraker_with_real_reactor_hook()
        mr._write_queue.get.side_effect = [(mr.sentinel, "")]

        result = mr._write_worker()

        assert result is None

    def test_write_worker_stops_looping_once_join_thread_clears_wait_flag(self):
        """Simulates a real klippy:disconnect: join_thread flips the wait
        flag and queues the sentinel, and the worker must exit its loop."""
        mr = self._make_moonraker_with_real_reactor_hook()
        called = []

        def stop_after_call(a, b):
            called.append((a, b))
            mr.join_thread()

        mr._write_queue.get.side_effect = [(stop_after_call, (1, 2))]

        mr._write_worker()

        assert called == [(1, 2)]
        assert mr._write_thread_wait is False
