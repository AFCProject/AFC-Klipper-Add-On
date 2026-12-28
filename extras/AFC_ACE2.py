# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# This file includes an implementation of ACE2 commands adapted from the multiACE project. https://github.com/decay71/multiace
# Originally authored by decay71 and licensed under the GNU General Public License v3.0.
# Full license text available at: https://www.gnu.org/licenses/gpl-3.0.html
#
# AFC unit driver for the Anycubic ACE PRO 2 filament changer.
#
# The Pro 2 speaks a completely different wire protocol from the original ACE
# Pro: a binary, sequence-numbered, Protocol-Buffers-style framing (not the V1
# JSON protocol). That wire protocol, the framing, Kermit-style CRC16, the
# command opcodes, the per-command protobuf field layouts, and the response
# decoders, is adapted from the multiACE project:
#
#     multiACE, https://github.com/decay71/multiace (GPL-3.0)
#
# Everything else (lane load/unload, feed assist, RFID->Spoolman, dryer, the
# diagnostics) is inherited unchanged from the V1 AFC_ACE unit: this class just
# swaps the serial transport. multiACE's protocol maps the same V1 method names
# and returns V1-shaped result dicts, so the V1 unit code runs as-is.

from __future__ import annotations

import logging
import traceback

from configparser import Error as error
from typing import Any, Dict, Optional, Tuple, TYPE_CHECKING

from extras.AFC_ACE import afcACE

if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from reactor import SelectReactor as Reactor

try: from afc_lib.utils import ERROR_STR
except:
    error_str = (f"Error when trying to import afc_lib.utils.ERROR_STR\n"
                 f"{traceback.format_exc()}")
    raise error(error_str)

try: from afc_lib.unit.ace.v2 import ACE2_ENCODER_SCALE, ACE2Connection
except:
    error_str = ERROR_STR.format(import_lib="afc_lib.unit.ace.v2", trace=traceback.format_exc())
    raise error(error_str)


class afcACE2(afcACE):
    """Anycubic ACE 2 Pro AFC unit. Reuses all of afcACE's AFC integration
    (load/unload, feed assist, RFID->Spoolman, dryer, diagnostics) and only
    swaps the serial transport to the V2 protocol."""

    _LOGO_TITLE = "ACE 2 PRO"
    # Unlike V1, the ACE 2's insert preload only grips the filament at the slot;
    # it does not advance it to the hub. Defer to prep_post_load's dist_hub feed
    # so the lane actually stages to the hub after a fresh insert settles.
    _preloads_to_hub_on_insert = False
    # The ACE 2 reads tags host-side over the MFRC522 passthrough
    # (AFC_ACE2_rfid), not through the firmware's get_filament_info, so it must
    # not do the V1 firmware inventory sweep at startup prep.
    _uses_firmware_rfid = False

    def __init__(self, config: ConfigWrapper) -> None:
        """
        Initialize the ACE 2 Pro unit on top of the V1 ACE unit.

        :param config: ConfigWrapper for this unit; `type` defaults to `ACE2`
                       and the dryer set-point ceiling defaults to 70C.
        """
        super().__init__(config)
        self.type = config.get('type', 'ACE2')
        # Optional per-box pin for serial_port: auto: the STM32 UID from
        # discover_device as "uid1,uid2,uid3" (as in AFC_ACE_serial.log).
        # When omitted, ace_index picks by USB-topology (cable) order.
        self.ace_uid: Optional[Tuple[int, int, int]] = None
        _uid = config.get("ace_uid", None)
        if _uid:
            parts = tuple(p for p in _uid.replace(",", " ").split() if p)
            try:
                nums = tuple(int(p) for p in parts)
            except ValueError:
                nums = ()
            if len(nums) != 3:
                error_str = (f"[{config.get_name()}] ace_uid must be three integers "
                             f"'uid1,uid2,uid3' (copy them from the discover line in "
                             f"AFC_ACE_serial.log); got '{_uid}'")
                raise config.error(error_str)
            uid1, uid2, uid3 = nums
            self.ace_uid = (uid1, uid2, uid3)
        # ACE 2 Pro V2 serial runs at 230400 baud (the V1 ACE default is 115200)
        self.baud_rate = config.getint("baud_rate", 230400)
        self.max_dryer_temperature = config.getfloat("max_dryer_temperature", 70.0, minval=0.0)
        # Encoder feed-check (V2 SET_FEED_CHECK): at feed_error_length mm the
        # encoder must read at least feed_check_length, giving a slip tolerance of
        # ~feed_error_length - feed_check_length / 1.2342 (~23mm at 200/185).
        # Lower feed_check_length to widen it; 3 effectively disables the check.
        self.feed_check_length = config.getint("feed_check_length", 200, minval=3, maxval=254)
        self.feed_error_length = config.getint("feed_error_length", 185, minval=3, maxval=254)
        # The encoder can only reach feed_error_length * 1.2342, so a
        # feed_check_length at or above that would fail every feed.
        _expected = self.feed_error_length * ACE2_ENCODER_SCALE
        if self.feed_check_length >= _expected:
            error_str = (
                f"[{config.get_name()}] feed_check_length ({self.feed_check_length}) must be < "
                f"feed_error_length * {ACE2_ENCODER_SCALE:.4f} = {_expected:.0f}, otherwise "
                f"the encoder can never reach it and every feed raises FEED_ERROR. Lower "
                f"feed_check_length to widen tolerance (tolerance_mm ~= feed_error_length - "
                f"feed_check_length / {ACE2_ENCODER_SCALE:.4f}).")
            raise config.error(error_str)
        self._stuck_detection = config.getboolean("stuck_spool_detection", True)
        # Staging: skip_factory_autostage turns the factory identify off on
        # every slot.  AFC then stages an insert itself, stage_initial_dist mm into the unit
        # plus dist_hub.
        legacy = config.getsection("AFC_ACE2_rfid") if config.has_section("AFC_ACE2_rfid") else None
        skip_factory_stage = True
        legacy_stage_dist = 330.0
        if legacy:
            skip_factory_stage = legacy.getboolean("skip_factory_autostage", True)
            legacy_stage_dist = legacy.getfloat("stage_initial_dist", 330.0, minval=0.0)

        self.skip_factory_autostage = config.getboolean("skip_factory_autostage",
                                                        skip_factory_stage)
        stage_dist = config.getfloat("stage_initial_dist", legacy_stage_dist, minval=0.0)
        self.stage_initial_dist = stage_dist if self.skip_factory_autostage else 0.0
        # Force eject buffer to same as stage_initial_dist - 25, but still allow for users to
        # override.
        if self.stage_initial_dist > 0.0:
            default_eject_buffer = max(25, self.stage_initial_dist - 25)
            self.eject_buffer = config.getfloat("eject_buffer", default_eject_buffer, minval=0.0)
        # The unit turns the identify back on across a reset, so set it on every
        # connect and reconnect.
        self.printer.register_event_handler("afc_ace:connected", self._handle_ace_connected)

    def _apply_feed_check(self) -> None:
        """
        Push the encoder feed-check window to the ACE (V2 only). The unit
        forgets it across a reset, so this is sent on connect and reconnect.
        """
        if self._ace is None:
            return
        try:
            self._ace.send_command_async("set_feed_check", {
                "check_length": self.feed_check_length,
                "error_length": self.feed_error_length,
            })
            self.logger.info(
                f"ACE2 {self.name}: feed check set check_length={self.feed_check_length} "
                f"error_length={self.feed_error_length}")
        except Exception as e:
            self.logger.warning(f"ACE2 {self.name}: set_feed_check failed (non-fatal): {e}")

    def _handle_ace_connected(self, unit: Any, reconnected: bool) -> None:
        """
        `afc_ace:connected` handler: set this unit's factory identify, off for
        skip_factory_autostage, else on.

        :param unit: the ACE unit that connected.
        :param reconnected: True after a reset (unused).
        """
        if unit is not self or self._ace is None:
            return
        state = "off" if self.skip_factory_autostage else "on"
        try:
            self._ace.set_identify(not self.skip_factory_autostage)
            self.logger.info(f"ACE2 {self.name}: factory identify {state} for every slot")
        except Exception as e:
            self.logger.warning(
                f"ACE2 {self.name}: factory identify {state} failed (non-fatal): {e}")

    # ACE2 slot states that mean the encoder/odometer disagrees with the
    # commanded motor move, a real upstream jam, tangle, slip, or motor fault.
    # The unit's OdometerTimer task derives these, so they are hardware-accurate.
    _ENCODER_JAM_STATES = ('stuck_error', 'tangled_error', 'assist_error', 'motor_error')

    def _check_stuck(self, result: Dict[str, Any]) -> None:
        """
        ACE2 stuck/tangle detection from the firmware odometer verdict.

        The ACE2 carries a filament encoder; its OdometerTimer task compares the
        commanded motor steps against the measured encoder movement and reports a
        per-slot error state (stuck/tangled/assist/motor error) when they
        diverge. That is a true mechanical-jam signal, so we react to it directly
        instead of inferring a jam from how long feed-assist has run (the V1
        `_check_stuck` heuristic, which this overrides). Gated to the active
        assist lane's slot, the one being driven during a print, so an idle
        slot's stale error can never pause a healthy print. The caller skips this
        during load/unload (`_operation_active`), where feed/rollback errors
        are part of normal operation.

        :param result: Decoded GET_STATUS dict with a per-slot `slots` list.
        """
        if not self._stuck_detection:
            return
        if (not self.afc.function.in_print()
            or self.afc.function.is_paused()):
            self._stuck_tripped = False
            return
        name = self._active_assist_lane()
        if name is None:
            self._stuck_tripped = False
            return
        slot = self._slot_map.get(name)
        slots = result.get("slots")
        if (slot is None
            or not isinstance(slots, list)
            or slot >= len(slots)
            or not isinstance(slots[slot], dict)):
            return
        state = slots[slot].get("slot_status")
        if state not in self._ENCODER_JAM_STATES:
            self._stuck_tripped = False
            return
        if self._stuck_tripped:
            return
        self._stuck_tripped = True
        self.afc.reactor.register_callback(
            lambda et, n=name, s=slot, st=state: self._handle_encoder_jam(n, s, st))

    def _handle_encoder_jam(self, name: str, slot: int, state: str) -> None:
        """
        Stop assist on the jammed slot and pause the print (deferred from
        `_check_stuck`) for an ACE2 firmware-reported encoder jam.

        :param name: Lane name whose slot reported the jam.
        :param slot: ACE2 slot index for that lane.
        :param state: The firmware slot_status that tripped (e.g. `stuck_error`).
        """
        try:
            self._stop_feed_assist(slot)
        except Exception:
            pass
        pretty = {'stuck_error': 'stuck spool (encoder saw no movement while feeding)',
                  'tangled_error': 'tangled spool',
                  'assist_error': 'feed-assist slip (encoder fell behind the motor)',
                  'motor_error': 'motor error'}.get(state, state)
        msg = (f"ACE2 {self.name} lane {name}: {pretty}. The unit's filament encoder reports "
               "the spool is not moving with the motor, likely a jam or tangle at "
               "the unit. Clear the snag, then resume. Run AFC_ACE_STUCK_SPOOL_DETECTION "
               "ENABLE=0 to disable this check.")
        try:
            self.afc.error.AFC_error(msg, pause=True, gcmd="callback")
        except Exception:
            self.logger.error(msg)
            self.afc.run_script("PAUSE", gcmd="callback")

    def _make_connection(self, reactor: Reactor, serial_port: str, logger: logging.Logger,
                         baud_rate: int) -> ACE2Connection:
        """
        Create the V2 transport used in place of the V1 ACE connection.

        :param reactor: Klipper reactor for scheduling I/O.
        :param serial_port: Serial device path for the ACE 2 Pro.
        :param logger: Logger passed to the connection.
        :param baud_rate: Serial baud rate.
        :return ACE2Connection: A configured :class:`ACE2Connection` instance.
        """
        return ACE2Connection(reactor=reactor, serial_port=serial_port, logger=logger,
                              baud_rate=baud_rate, ace_index=self.ace_index, ace_uid=self.ace_uid,
                              debug=self.debug)

    def _reader_sibling_slot(self, slot: int) -> Optional[int]:
        """
        ACE 2 Pro has 2 MFRC522 readers, each covering a slot pair (0/1 -> r0,
        2/3 -> r1). The paired slot shares the reader, so a static read of one can
        return the other's tag, used to skip ambiguous startup RFID reads.

        :param slot: 0-based slot index
        :return Optional[int]: the slot sharing this slot's reader, or None
        """
        sib = int(slot) ^ 1
        return sib if 0 <= sib < self.SLOTS_PER_UNIT else None


def load_config_prefix(config: ConfigWrapper) -> afcACE2:
    """
    Klipper entry point that instantiates the ACE 2 Pro unit.

    :param config: ConfigWrapper for the unit section.
    :return afcACE2: A new :class:`afcACE2` instance.
    """
    return afcACE2(config)
