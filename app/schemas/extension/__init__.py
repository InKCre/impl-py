from inkcre_extension_runtime_core_py import errors as _errors
from inkcre_core.schemas.extension import *

# Runtime 0.2 looks up these legacy model errors when an async write fails.
ExtensionModelNotFoundError = _errors.ExtensionNotInstalledError
ExtensionModelConflictError = _errors.ExtensionStateConflictError
