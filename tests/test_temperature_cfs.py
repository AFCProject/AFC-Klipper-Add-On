"""Unit tests for extras/temperature_cfs.py."""

from __future__ import annotations

import pytest

from extras.temperature_cfs import TemperatureCFS
from tests.cfs_helpers import Recorder, make_printer, make_unit, reset_buses
from tests.conftest import MockConfig


@pytest.fixture(autouse=True)
def _fresh_buses():
    reset_buses()
    yield
    reset_buses()


def build(values=None, debug_output=False):
    """
    Build [temperature_sensor CFS_1] through __init__ on a printer that records add_object.

    :param values: section options
    :param debug_output: start the printer in Klipper's debug-output mode
    :return tuple: the sensor and its printer
    """
    printer = make_printer()
    if debug_output:
        printer.start_args["debugoutput"] = "/dev/null"
    printer.add_object = lambda name, obj: printer._objects.__setitem__(name, obj)
    sensor = TemperatureCFS(MockConfig(name="temperature_sensor CFS_1", printer=printer,
                                       values=values or {}))
    return sensor, printer


def sampling(link_unit=True):
    """
    A sensor with limits of -10 to 80, a recorded callback and shutdown, and mcu print time 42,
    linked to a CFS_1 unit.

    :param link_unit: build the CFS_1 unit before handle_ready
    :return tuple: the sensor, the unit or None, the callback and the mcu
    """
    sensor, printer = build()
    unit = make_unit(printer=printer) if link_unit else None
    sensor.handle_ready()
    sensor.setup_minmax(-10.0, 80.0)
    printer.invoke_shutdown = Recorder()
    cb = Recorder()
    sensor.setup_callback(cb)
    mcu = printer.lookup_object("mcu")
    mcu.estimated_print_time.return_value = 42.0
    return sensor, unit, cb, mcu


class TestTemperatureCFSInit:
    def test_defaults(self):
        sensor, printer = build()
        assert sensor.printer is printer
        assert sensor.reactor is printer.get_reactor()
        assert (sensor.name, sensor.cfs_unit_name) == ("CFS_1", "CFS_1")
        assert (sensor.temp, sensor.humidity) == (0.0, None)
        assert (sensor.min_temp, sensor.max_temp) == (0.0, 0.0)
        assert (sensor._cfs_unit, sensor._callback) == (None, None)
        assert printer._objects["aht10 CFS_1"] is sensor
        assert sensor.sample_timer.callback == sensor._sample_cfs
        assert sensor.sample_timer.waketime == sensor.reactor.NEVER
        assert printer._event_handlers["klippy:ready"] == [sensor.handle_ready]

    def test_cfs_unit_option(self):
        sensor, _ = build(values={"cfs_unit": "CFS_2", "afc_type": "CFS"})
        assert sensor.cfs_unit_name == "CFS_2"

    def test_debug_output_skips_the_timer(self):
        sensor, printer = build(debug_output=True)
        assert printer._objects["aht10 CFS_1"] is sensor
        assert not hasattr(sensor, "sample_timer")
        assert sensor.reactor.timers == []
        assert "klippy:ready" not in printer._event_handlers


class TestTemperatureCFSHandleReady:
    def test_links_the_unit_and_starts_sampling(self):
        sensor, printer = build()
        unit = make_unit(printer=printer)
        printer._afc.logger.messages.clear()
        sensor.handle_ready()
        assert sensor._cfs_unit is unit
        assert printer._afc.logger.messages == [
            ("info", "temperature_cfs: linked to AFC_CFS unit 'CFS_1'")]
        assert sensor.reactor.updated == [(sensor.sample_timer, sensor.reactor.NOW)]

    def test_missing_unit_warns_and_still_samples(self):
        sensor, printer = build()
        sensor.handle_ready()
        assert sensor._cfs_unit is None
        assert printer._afc.logger.messages == [
            ("warning", "temperature_cfs: AFC_CFS unit 'CFS_1' not found; reporting 0C")]
        assert sensor.reactor.updated == [(sensor.sample_timer, sensor.reactor.NOW)]


class TestTemperatureCFSSetupMinmax:
    def test_stores_limits(self):
        sensor, _ = build()
        sensor.setup_minmax(-10.0, 80.0)
        assert (sensor.min_temp, sensor.max_temp) == (-10.0, 80.0)


class TestTemperatureCFSSetupCallback:
    def test_stores_callback(self):
        sensor, _ = build()
        cb = Recorder()
        sensor.setup_callback(cb)
        assert sensor._callback is cb


class TestTemperatureCFSGetReportTimeDelta:
    def test_one_second(self):
        sensor, _ = build()
        assert sensor.get_report_time_delta() == 1.0


class TestTemperatureCFSSampleCfs:
    def test_reads_the_box_and_reports(self):
        sensor, unit, cb, mcu = sampling()
        unit.temperature, unit.humidity = 27, 43
        assert sensor._sample_cfs(1000.0) == 1001.0
        assert (sensor.temp, sensor.humidity) == (27.0, 43.0)
        assert cb.calls == [((42.0, 27.0), {})]
        mcu.estimated_print_time.assert_called_once_with(1000.0)

    def test_no_box_reading_drops_the_last_one(self):
        sensor, unit, cb, _ = sampling()
        sensor.temp, sensor.humidity = 20.0, 50.0
        assert (unit.temperature, unit.humidity) == (None, None)
        assert sensor._sample_cfs(1000.0) == 1001.0
        assert (sensor.temp, sensor.humidity) == (0.0, None)
        assert cb.calls == [((42.0, 0.0), {})]

    def test_new_reading_after_offline_is_reported(self):
        sensor, unit, cb, _ = sampling()
        unit.temperature, unit.humidity = 27, 43
        sensor._sample_cfs(1000.0)
        unit._set_offline("no reply")
        sensor._sample_cfs(1001.0)
        assert (sensor.temp, sensor.humidity) == (0.0, None)
        unit.temperature, unit.humidity = 28, 44
        sensor._sample_cfs(1002.0)
        assert (sensor.temp, sensor.humidity) == (28.0, 44.0)
        assert [args[1] for args, _ in cb.calls] == [27.0, 0.0, 28.0]

    def test_no_unit_reports_zero(self):
        sensor, _, cb, _ = sampling(link_unit=False)
        assert sensor._sample_cfs(1000.0) == 1001.0
        assert (sensor.temp, sensor.humidity) == (0.0, None)
        assert cb.calls == [((42.0, 0.0), {})]

    def test_no_callback_still_reads_the_box(self):
        sensor, unit, _, mcu = sampling()
        sensor._callback = None
        unit.temperature, unit.humidity = 27, 43
        assert sensor._sample_cfs(1000.0) == 1001.0
        assert (sensor.temp, sensor.humidity) == (27.0, 43.0)
        mcu.estimated_print_time.assert_not_called()

    def test_above_maximum_shuts_down(self):
        sensor, unit, _, _ = sampling()
        unit.temperature = 81
        sensor._sample_cfs(1000.0)
        assert sensor.printer.invoke_shutdown.calls == [
            (("CFS temperature 81.0 above maximum of 80.0",), {})]

    def test_below_minimum_shuts_down(self):
        sensor, unit, _, _ = sampling()
        unit.temperature = -11
        sensor._sample_cfs(1000.0)
        assert sensor.printer.invoke_shutdown.calls == [
            (("CFS temperature -11.0 below minimum of -10.0",), {})]

    @pytest.mark.parametrize("reading", [-10, 80])
    def test_reading_at_a_limit_is_allowed(self, reading):
        sensor, unit, _, _ = sampling()
        unit.temperature = reading
        sensor._sample_cfs(1000.0)
        assert sensor.temp == float(reading)
        assert sensor.printer.invoke_shutdown.calls == []

    def test_no_box_reading_skips_the_limits(self):
        sensor, _, _, _ = sampling()
        sensor.setup_minmax(10.0, 80.0)
        sensor._sample_cfs(1000.0)
        assert sensor.temp == 0.0
        assert sensor.printer.invoke_shutdown.calls == []


class TestTemperatureCFSGetTemp:
    def test_returns_temperature(self):
        sensor, _ = build()
        sensor.temp = 27.0
        assert sensor.get_temp(1.0) == (27.0, 0.0)


class TestTemperatureCFSStats:
    def test_stats_line(self):
        sensor, _ = build()
        sensor.temp = 27.0
        assert sensor.stats(1.0) == (False, "temperature_cfs CFS_1: temp=27.0")


class TestTemperatureCFSGetStatus:
    def test_temperature_only_before_humidity_is_read(self):
        sensor, _ = build()
        sensor.temp = 27.126
        assert sensor.get_status(1.0) == {"temperature": 27.13}

    def test_temperature_and_humidity(self):
        sensor, _ = build()
        sensor.temp, sensor.humidity = 27.126, 43.456
        assert sensor.get_status(1.0) == {"temperature": 27.13, "humidity": 43.46}
