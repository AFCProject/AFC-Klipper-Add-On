# AFCProject Automated Filament Changer Software
#
# Copyright (C) 2024-2026 Armored Turtle
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import traceback
import logging
import inspect

from configparser import Error as error

from typing import TYPE_CHECKING, Any, NamedTuple, Optional

if TYPE_CHECKING:
    from klippy import Printer
    from configfile import ConfigWrapper
    from gcode import GCodeCommand
    from afc_lib.utils import AFCGcmd
    from extras.AFC import afc
    from extras.AFC_lane import AFCLane
    from extras.pause_resume import PauseResume
    from extras.idle_timeout import IdleTimeout

try: from afc_lib.utils import ERROR_STR
except:
    err_str = (f"Error when trying to import afc_lib.utils.ERROR_STR\n"
               f"{traceback.format_exc()}")
    raise error(err_str)

try: from extras.AFC import State
except:
    err_str = ERROR_STR.format(import_lib="AFC", trace=traceback.format_exc())
    raise error(err_str)

try: from extras.AFC_lane import AFCLaneState, MoveDirection, SpeedMode
except:
    err_str = ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc())
    raise error(err_str)

class MissingTool(NamedTuple):
    """
    Tool change a print needs that failed. `command` is the T(n) command the print uses, empty if
    there is none. `empty_lane` is set when `lane` was to replace a lane that ran out.
    """
    command: str
    lane: AFCLane
    empty_lane: Optional[AFCLane] = None

class afcError:
    def __init__(self, config: ConfigWrapper) -> None:
        """
        Register for the klippy:connect event; real setup happens in handle_connect
        since AFC and other printer objects aren't available yet at this point.

        :param config: Klipper config wrapper for the AFC_error section
        """
        self.printer: Printer = config.get_printer()
        self.printer.register_event_handler("klippy:connect", self.handle_connect)
        self.errorLog: dict[str, Any] = {}
        self.pause= False
        # RESUME is refused until this tool is ready
        self.missing_tool: Optional[MissingTool] = None
        # Also set outside of a print, where a failed tool change does not set error_state
        self.tool_change_failed = False

    def handle_connect(self) -> None:
        """
        Handle the connection event.
        This function is called when the printer connects. It looks up AFC info
        and assigns it to the instance variable `self.AFC`.
        """
        self.afc: afc       = self.printer.lookup_object('AFC')
        self.pause_resume: PauseResume = self.printer.lookup_object("pause_resume")
        self.logger         = self.afc.logger
        self.error_timeout  = self.afc.error_timeout
        self.idle_timeout_obj: IdleTimeout = self.printer.lookup_object("idle_timeout")
        self.idle_timeout_val = self.idle_timeout_obj.idle_timeout

        # Constant variable for renaming RESUME macro
        self.BASE_RESUME_NAME       = 'RESUME'
        self.AFC_RENAME_RESUME_NAME = f'_AFC_RENAMED_{self.BASE_RESUME_NAME}_'
        self.BASE_PAUSE_NAME        = 'PAUSE'
        self.AFC_RENAME_PAUSE_NAME  = f'_AFC_RENAMED_{self.BASE_PAUSE_NAME}_'

        self.afc.gcode.register_command('RESET_FAILURE', self.cmd_RESET_FAILURE, desc=self.cmd_RESET_FAILURE_help)
        self.afc.gcode.register_command('AFC_RESUME', self.cmd_AFC_RESUME, desc=self.cmd_AFC_RESUME_help)

    def fix(self, problem: Optional[str], lane: Optional[str|AFCLane], gcmd: AFCGcmd) -> bool:
        """
        Attempt to resolve a reported lane/toolhead problem automatically,
        falling back to pausing for user intervention when it can't be handled.

        :param problem: identifier for the problem to resolve, or None for an unknown error
        :param lane: lane object, or the name of a lane to look up, that the problem applies to
        :param gcmd: command context the pause is run through, if any
        :return type: True if the problem was resolved automatically, False otherwise
        """
        self.pause= True
        error_handled = False
        lane_name = lane if isinstance(lane, str) else None
        if isinstance(lane, str):
            lane = self.afc.lanes.get(lane, None)
            if lane is None:
                self.PauseUserIntervention(
                    f"Unknown lane '{lane_name}' reported for problem: {problem}", gcmd=gcmd
                )
                return error_handled

        if problem is None:
            self.PauseUserIntervention('Paused for unknown error', gcmd=gcmd)
        elif(problem=='toolhead'
            and lane is not None):
            error_handled = self.ToolHeadFix(lane, gcmd=gcmd)
        else:
            self.PauseUserIntervention(problem, gcmd=gcmd)
        if (not error_handled
            and lane is not None):
            lane.unit_obj.lane_fault(lane, gcmd=gcmd)

        return error_handled

    def ToolHeadFix(self, cur_lane: AFCLane, gcmd: AFCGcmd) -> bool:
        """
        Attempt to automatically resolve a toolhead-related lane fault by
        retracting or reloading filament to the lane's load sensor.

        :param cur_lane: lane object to attempt to fix
        :param gcmd: command context the pause is run through, if any
        :return type: True if the lane was successfully reset, False otherwise
        """
        if cur_lane.get_toolhead_pre_sensor_state():   #toolhead has filament
            if cur_lane.extruder_obj.lane_loaded == cur_lane.name:   #var has right lane loaded
                if not cur_lane.raw_load_state: #Lane has filament
                    self.PauseUserIntervention('Filament not loaded in Lane', gcmd=gcmd)
                else:
                    self.PauseUserIntervention('no error detected', gcmd=gcmd)
            else:
                self.PauseUserIntervention('laneloaded does not match extruder', gcmd=gcmd)

        else: #toolhead empty
            failed_to_retract_msg = f"Failed to retract {cur_lane.name} to load sensor"
            if (cur_lane.raw_load_state
                and not cur_lane.is_direct_hub()
                and cur_lane.extruder_obj.tool_start != "buffer"):
                self.logger.info(f"Retracting {cur_lane.name} back to load switch")
                if self.afc.homing_enabled:
                    num_tries = 0
                    while (cur_lane.raw_load_state):
                        total_move_dist = cur_lane.dist_hub + 500
                        if cur_lane.hub_obj is not None:
                            total_move_dist += cur_lane.hub_obj.afc_bowden_length
                        cur_lane.unit_obj.move_to_load(cur_lane, total_move_dist,
                                                       MoveDirection.NEG, True,
                                                       SpeedMode.SHORT, gcmd=gcmd)
                        num_tries += 1
                        if num_tries >= 5:
                            self.PauseUserIntervention(failed_to_retract_msg, gcmd=gcmd)
                            return False
                else:
                    max_length = 5000
                    while cur_lane.raw_load_state:  # slowly back filament up to lane extruder
                        cur_lane.move(-5, self.afc.short_moves_speed, self.afc.short_moves_accel,
                                      True, gcmd=gcmd)
                        if max_length > 0:
                            max_length -= 5
                        else:
                            self.PauseUserIntervention(failed_to_retract_msg, gcmd=gcmd)
                            return False
                    max_length = 1000
                    while not cur_lane.raw_load_state:  # reload lane extruder
                        cur_lane.move(5, self.afc.short_moves_speed, self.afc.short_moves_accel,
                                      True, gcmd=gcmd)
                        if max_length > 0:
                            max_length -= 5
                        else:
                            self.PauseUserIntervention(
                                f"Failed to move back {cur_lane.name} to load sensor", gcmd=gcmd
                            )
                            return False

                cur_lane.set_tool_unloaded(gcmd=gcmd)
                cur_lane.loaded_to_hub = False
                cur_lane.unit_obj.prep_load(cur_lane, gcmd=gcmd)
                cur_lane.unit_obj.prep_post_load(cur_lane, gcmd=gcmd)
                self.afc.save_vars()
                self.pause = False
                self.logger.info(f"Done resetting {cur_lane.name}")
                return True
        return False

    def PauseUserIntervention(self, message: str, gcmd: AFCGcmd) -> None:
        """
        Log an error message and pause the print for user intervention if the
        printer is homed, not already paused, and a pause has been requested.

        :param message: error message to log
        :param gcmd: command context the pause is run through, if any
        """
        self.logger.error(message)
        if (self.afc.function.is_homed(for_move=True)
            and not self.afc.function.is_paused()):
            self.afc.save_pos()
            if self.pause:
                self.pause_print(gcmd=gcmd)

    def pause_print(self, gcmd: AFCGcmd) -> None:
        """
        pause_print function verifies that the printer is homed and not currently paused before calling
        the base pause command

        :param gcmd: command context the pause is run through, if any
        """
        self.set_error_state( True )
        self.logger.info('PAUSING')
        self.afc.run_script('PAUSE', gcmd=gcmd)
        self.logger.debug("After User Pause")
        self.afc.function.log_toolhead_pos()

    def set_error_state(self, state: bool=False) -> None:
        """
        Set the AFC error state, saving the toolhead position on the first
        transition into an error state.

        :param state: True to enter the error state, False to clear it
        """
        logging.warning(f"AFC debug: setting error state {state}")
        # Only save position on first error state call
        if (state
            and not self.afc.error_state):
            self.afc.save_pos()
        self.afc.error_state = state
        self.afc.current_state = State.ERROR if state else State.IDLE

    def AFC_error(self, msg: str, pause: bool=True, stack_name: Optional[str]=None, *,
                  gcmd: AFCGcmd) -> None:
        """
        Log an AFC error and optionally pause the print.

        :param msg: error message to log
        :param pause: True to pause the print after logging
        :param stack_name: name to attribute the error to, defaults to the caller's function name
        :param gcmd: command context the pause is run through, if any
        """
        # Print to logger since respond_raw does not write to logger
        logging.warning(msg)
        if stack_name is None:
            frame=inspect.currentframe()
            caller_frame = frame.f_back if frame else None
            stack_name = caller_frame.f_code.co_name if caller_frame else ""
        # Handle AFC errors
        self.logger.error(message=msg, stack_name=stack_name)
        if pause: self.pause_print(gcmd=gcmd)

    cmd_RESET_FAILURE_help = "CLEAR STATUS ERROR"
    def cmd_RESET_FAILURE(self, gcmd: GCodeCommand) -> None:
        """
        This function clears the error state of the AFC system by setting the error state to False.

        Usage
        -----
        `RESET_FAILURE`

        Example
        -----
        `RESET_FAILURE`
        """
        self.reset_failure()

    def reset_failure(self) -> None:
        """
        Common function to reset error_state, pause, failed tool change, and
        position_saved variables
        """
        self.logger.debug("Resetting failures")
        self.set_error_state(False)
        self.pause                        = False
        self.missing_tool                 = None
        self.tool_change_failed           = False
        self.afc.position_saved           = False
        self.afc.position_saved_for_pause = False
        self.afc.in_toolchange            = False

    def _missing_tool_ready(self, gcmd: AFCGcmd) -> bool:
        """
        Checks that the tool of a failed tool change is mounted and active with its lane loaded,
        since the print continues after the tool change and would run without them. Follows the
        T(n) command if it was remapped since, but never to a lane that ran out. Reports an error
        with the steps left if the tool is not ready.

        :param gcmd: command context the error is reported through
        :return bool: True if the print can resume
        """
        if self.missing_tool is None:
            return True
        command, lane, empty_lane = self.missing_tool
        mapped_lane = self.afc.lanes.get(self.afc.tool_cmds.get(command, ""))
        if (mapped_lane is not None
            and mapped_lane is not empty_lane):
            lane = mapped_lane
        tool = lane.extruder_obj
        name = tool.th_extruder_name
        problems = []
        steps = []
        if not tool.on_shuttle():
            problems.append(f"{name} is not mounted")
            steps.append(f"mount {name}, run AFC_SET_ACTIVE_TOOL EXTRUDER={name}")
        elif self.afc.function.get_current_extruder() != name:
            # A detection pin sees a tool that is mounted by hand, but does not activate it
            problems.append(f"{name} is not the active extruder")
            steps.append(f"run AFC_SET_ACTIVE_TOOL EXTRUDER={name}")
        steps.append("heat it with M109")
        # A failed tool change stops before its lane is loaded. The own lane of a tool that other
        # lanes feed is not in AFC's lanes, it never holds filament.
        if (lane.name in self.afc.lanes
            and not tool.is_standalone()
            and tool.lane_loaded != lane.name):
            problems.append(f"{lane.name} is not loaded in {name}")
            load_command = command if lane is mapped_lane else f"CHANGE_TOOL LANE={lane.name}"
            steps.append(f"run {load_command} to load {lane.name}")
        # The next use of the command would change back to the lane that ran out
        if (empty_lane is not None
            and mapped_lane is empty_lane):
            problems.append(f"{command} still uses {empty_lane.name}, which ran out")
            steps.append(f"run AFC_SWAP_MAPPING FROM={empty_lane.name} TO={lane.name}")
        if not problems:
            return True
        error_str = (f"Not resuming after a failed tool change, {' and '.join(problems)}. "
                     f"To continue: {', '.join(steps)}, then resume.")
        if command:
            error_str += f" To continue with another tool, remap {command} with SET_MAP first."
        self.AFC_error(error_str, pause=False, gcmd=gcmd)
        return False

    cmd_AFC_RESUME_help = "Clear error state and restores position before resuming the print"
    def cmd_AFC_RESUME(self, gcmd: GCodeCommand) -> None:
        """
        During the PREP phase of startup, the user's RESUME macro is renamed and replaced with AFC_RESUME.
        This function clears the error state of the AFC system, sets the in_toolchange flag to False,
        runs the resume script, and restores the toolhead position to the last saved position.
        Stays paused if a tool change failed and its tool is still not mounted or loaded.

        This is not a macro that should normally need to be called by the user.

        Usage
        -----
        `AFC_RESUME`

        Example
        -----
        ```
        AFC_RESUME
        ```
        """
        self.afc.in_toolchange = False
        if not self.afc.function.is_paused():
            self.logger.debug("AFC_RESUME: Printer not paused, not executing resume code")
            return

        if not self._missing_tool_ready(gcmd):
            return

        # Save current pause state
        temp_is_paused = self.afc.function.is_paused()

        # Verify that printer is in absolute mode
        self.afc.function.check_absolute_mode("AFC_RESUME")

        # Limited before the check below, so the lift never lowers the toolhead near max z
        move_z_pos = self.afc.limit_z_height(self.afc.last_gcode_position[2] + self.afc.z_hop)
        # Check if current position is below saved gcode position, if its lower first raise z above last saved
        #   position so that toolhead does not crash into part
        if (self.afc.function.is_homed(for_move=True)
            and self.afc.gcode_move.last_position[2] <= move_z_pos):
            self.afc.move_z_pos(move_z_pos, "AFC_RESUME")
        else:
            self.logger.debug(f"AFC_RESUME: not moving in z cur_pos:{self.afc.gcode_move.last_position} move_z_pos:{move_z_pos}")

        self.logger.debug("AFC_RESUME: Before User Restore")
        self.afc.function.log_toolhead_pos()
        swap_failed = self.missing_tool is not None
        if (swap_failed
            and self.afc.position_saved):
            # The pause was saved at the dock, klipper's resume would move the tool back there
            self.afc.run_script("SAVE_GCODE_STATE NAME=PAUSE_STATE", gcmd=gcmd)
        resume_script = f"{self.AFC_RENAME_RESUME_NAME} {gcmd.get_raw_command_parameters()}"
        self.afc.run_script(resume_script, gcmd=gcmd)
        if (swap_failed
            and self.afc.function.is_paused()):
            # Keeps the saved position for the next RESUME
            self.logger.info("Still paused, the RESUME macro did not resume the print")
            return
        self.missing_tool = None
        self.tool_change_failed = False

        # The only time our resume should restore position is if there was an error that caused the pause
        if (self.afc.error_state
            or temp_is_paused
            or self.afc.position_saved):
            self.set_error_state(False)
            # Restore position if the printer is homed, otherwise leave it where it is
            if self.afc.function.is_homed(for_move=True):
                self.afc.restore_pos(False)
            self.pause = False

        self.logger.debug(
            f"RESUME-Error State: {self.afc.error_state}, "
            f"Is Paused {self.afc.function.is_paused()}, "
            f"Position_saved {self.afc.position_saved}, "
            f"in toolchange: {self.afc.in_toolchange}"
        )

    cmd_AFC_PAUSE_help = "Pauses print, raises z by z-hop amount, and then calls users pause macro"
    def cmd_AFC_PAUSE(self, gcmd: GCodeCommand) -> None:
        """
        During the PREP phase of startup, the user's PAUSE macro is renamed and replaced with AFC_PAUSE.
        This function pauses the print, raises the Z axis by the z-hop amount, and then calls the user's pause macro.

        This is not a macro that should normally need to be called by the user.

        Usage
        -----
        `AFC_PAUSE`

        Example
        -----
        ```
        AFC_PAUSE
        ```
        """
        # Check to make sure printer is not already paused
        if not self.afc.function.is_paused():
            self.logger.debug("AFC_PAUSE: Pausing")
            # Save position
            self.afc.save_pos()
            # Need to pause as soon as possible to stop more gcode from executing, this needs to be done before movement in Z
            self.pause_resume.send_pause_command()
            # Only tag it as this pause's if save_pos() actually saved it, e.g. not when
            # unhomed, so an unrelated later snapshot is never mistaken for this pause's.
            self.afc.position_saved_for_pause = self.afc.position_saved
            # Verify that printer is in absolute mode
            self.afc.function.check_absolute_mode("AFC_PAUSE")
            # Limited before the check below, so the lift never lowers the toolhead near max z
            move_z_pos = self.afc.limit_z_height(self.afc.last_gcode_position[2] + self.afc.z_hop)
            # Check to see if current position is less than saved position plus z-hop
            if (self.afc.function.is_homed(for_move=True)
                and self.afc.gcode_move.last_position[2] <= move_z_pos):
                # Move Z up by z-hop value
                self.afc.move_z_pos(move_z_pos, "AFC_PAUSE")
            else:
                self.logger.debug(f"AFC_PAUSE: not moving in z cur_pos:{self.afc.gcode_move.last_position} move_z_pos:{move_z_pos}")
            # Call users PAUSE
            renamed_pause_script = f"{self.AFC_RENAME_PAUSE_NAME} {gcmd.get_raw_command_parameters()}"
            self.afc.run_script(renamed_pause_script, gcmd=gcmd)

            timeout_to_use = max(self.error_timeout, self.idle_timeout_val)
            self.afc.run_script(f"SET_IDLE_TIMEOUT TIMEOUT={timeout_to_use}", gcmd=gcmd)

        else:
            self.logger.debug("AFC_PAUSE: Not Pausing")

        self.logger.debug(f"PAUSE-Error State: {self.afc.error_state}, "
                          f"Is Paused {self.afc.function.is_paused()}, "
                          f"Position_saved {self.afc.position_saved}, "
                          f"in toolchange: {self.afc.in_toolchange}")


    handle_lane_failure_help = "Get load errors, stop stepper and respond error"
    def handle_lane_failure(self, cur_lane: AFCLane, message: str, pause: bool=True, *,
                            gcmd: AFCGcmd) -> None:
        """
        Disable a lane's stepper, mark it as errored, and report the failure.

        :param cur_lane: lane object that failed
        :param message: description of the failure
        :param pause: True to pause the print after reporting the failure
        :param gcmd: command context the pause is run through, if any
        """
        # Disable the stepper for this lane
        cur_lane.do_enable(False)
        cur_lane.status = AFCLaneState.ERROR
        msg = f"{cur_lane.name} {message}"
        frame=inspect.currentframe()
        caller_frame = frame.f_back if frame else None
        stack_name = caller_frame.f_code.co_name if caller_frame else ""

        self.AFC_error(msg, pause, stack_name=stack_name, gcmd=gcmd)
        cur_lane.unit_obj.lane_fault(cur_lane, gcmd=gcmd)

def load_config(config: ConfigWrapper) -> afcError:
    """
    Klipper config entry point for the AFC_error module.

    :param config: Klipper config wrapper for the AFC_error section
    :return type: afcError instance to register with the printer
    """
    return afcError(config)