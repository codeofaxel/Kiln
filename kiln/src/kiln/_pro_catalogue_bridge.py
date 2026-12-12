# Old module name, still importable.  spelling-ok: old name
import sys

from kiln import _pro_catalog_bridge as _module

sys.modules[__name__] = _module
