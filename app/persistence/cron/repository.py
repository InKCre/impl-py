import sys as _sys

from inkcre_core.persistence.cron.repository import *

_sys.modules[__name__] = _sys.modules["inkcre_core.persistence.cron.repository"]
