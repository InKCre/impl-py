from typing import TYPE_CHECKING
from importlib import import_module
import sys

sys.modules[__name__] = import_module("inkcre_core.business.info_base.storage.http")

if TYPE_CHECKING:
  from inkcre_core.business.info_base.storage.http import *
