# Minimal stub for Klipper's klippy/extras/gcode_macro.py -- only the
# members actually used by this project's extras/*.py.
from typing import Any, Dict, Optional

from configfile import ConfigWrapper

class TemplateWrapper:
    def render(self, context: Optional[Dict[str, Any]] = None) -> str: ...

class PrinterGCodeMacro:
    def load_template(self, config: ConfigWrapper, option: str,
                      default: Optional[str] = None) -> TemplateWrapper: ...
    def create_template_context(self, eventtime: Optional[float] = None) -> Dict[str, Any]: ...
