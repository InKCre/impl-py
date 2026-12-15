import sys as _sys

from inkcre_core.business.ai.dialects.openai_compatible import *

_sys.modules[__name__] = _sys.modules["inkcre_core.business.ai.dialects.openai_compatible"]
