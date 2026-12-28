# Unit tests for afc_lib's afc_lib/toolchanger/z_probe.py

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from afc_lib.toolchanger.z_probe import (AfcZProbe, BeaconZProbe, CartographerZProbe, TapZProbe,
                                         Z_PROBES)


class CommandError(Exception):
    pass


def _status_flat(result):
    return {"last_z_result": result}


def _status_touch(result):
    return {"touch": {"last_z_result": result}}


# class, home script, probe script, klipper object, status builder, error when no result
PROBES = {
    "beacon": (BeaconZProbe, "G28 Z METHOD=contact CALIBRATE=1", "PROBE PROBE_METHOD=contact",
               "beacon", _status_flat, "beacon contact probe returned no result"),
    "cartographer": (CartographerZProbe, "CARTOGRAPHER_TOUCH_HOME", "CARTOGRAPHER_TOUCH_PROBE",
                     "cartographer", _status_touch,
                     "cartographer touch probe returned no result"),
    "tap": (TapZProbe, None, "PROBE", "probe", _status_flat, None),
}
ALL = list(PROBES)
WITH_NO_RESULT_ERROR = [name for name in ALL if PROBES[name][5]]


def _make(name, result=0.1234):
    cls, _, _, obj_name, status, _ = PROBES[name]
    printer = MagicMock()
    printer.command_error = CommandError
    klipper_obj = MagicMock()
    klipper_obj.get_status.return_value = status(result)
    printer.lookup_object.return_value = klipper_obj
    afc = MagicMock()
    afc.reactor.monotonic.return_value = 42.0
    return cls(printer, afc), printer, afc, klipper_obj


class TestZProbesRegistry:
    def test_probes_are_listed_by_name(self):
        assert Z_PROBES == {name: PROBES[name][0] for name in ALL}


class TestAfcZProbeInit:
    def test_keeps_the_printer_and_afc(self):
        printer, afc = MagicMock(), MagicMock()
        probe = AfcZProbe(printer, afc)
        assert probe.printer is printer
        assert probe.afc is afc


class TestAfcZProbeHome:
    def test_the_base_class_has_no_home(self):
        with pytest.raises(NotImplementedError):
            AfcZProbe(MagicMock(), MagicMock()).home("gcmd")


class TestAfcZProbeProbe:
    def test_the_base_class_has_no_probe(self):
        with pytest.raises(NotImplementedError):
            AfcZProbe(MagicMock(), MagicMock()).probe("gcmd")


class TestZProbeHome:
    @pytest.mark.parametrize("name", ALL)
    def test_runs_the_home_script_if_the_probe_has_one(self, name):
        probe, _, afc, _ = _make(name)
        gcmd = MagicMock()
        probe.home(gcmd)
        script = PROBES[name][1]
        if script is None:
            afc.run_script.assert_not_called()
        else:
            afc.run_script.assert_called_once_with(script, gcmd)


class TestZProbeProbe:
    @pytest.mark.parametrize("name", ALL)
    def test_runs_the_probe_script_and_returns_the_result(self, name):
        probe, printer, afc, klipper_obj = _make(name, result=0.0321)
        gcmd = MagicMock()
        assert probe.probe(gcmd) == pytest.approx(0.0321)
        afc.run_script.assert_called_once_with(PROBES[name][2], gcmd)
        printer.lookup_object.assert_called_once_with(PROBES[name][3])
        klipper_obj.get_status.assert_called_once_with(42.0)

    @pytest.mark.parametrize("name", ALL)
    def test_the_result_is_read_after_the_touch(self, name):
        probe, _, afc, klipper_obj = _make(name)
        order = []
        afc.run_script.side_effect = lambda *a: order.append("touch")
        klipper_obj.get_status.side_effect = (
            lambda t: order.append("read") or PROBES[name][4](1))
        probe.probe(MagicMock())
        assert order == ["touch", "read"]

    @pytest.mark.parametrize("name", ALL)
    @pytest.mark.parametrize("result", [0.0, -0.5])
    def test_zero_and_negative_results_are_returned_as_is(self, name, result):
        probe, _, _, _ = _make(name, result=result)
        assert probe.probe(MagicMock()) == result

    @pytest.mark.parametrize("name", WITH_NO_RESULT_ERROR)
    def test_no_result_raises(self, name):
        probe, _, _, _ = _make(name, result=None)
        with pytest.raises(CommandError, match=PROBES[name][5]):
            probe.probe(MagicMock())
