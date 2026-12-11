from typing import TYPE_CHECKING
from importlib import import_module
import sys

sys.modules[__name__] = import_module("inkcre_core.schemas.info_base.relation")

if TYPE_CHECKING:
  from inkcre_core.schemas.info_base.relation import *
