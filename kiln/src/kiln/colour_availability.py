# Old module name, still importable.  spelling-ok: old name
import sys

from kiln import color_availability as _module

sys.modules[__name__] = _module
