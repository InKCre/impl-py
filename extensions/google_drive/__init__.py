"""Optional storage of InKCre content in Google Drive."""

from app.business.extension import ExtensionBase
from inkcre_core.business.info_base.storage import StorageManager


class Extension(ExtensionBase, ext_id="google-drive"):
  @classmethod
  async def on_start_async(cls, app) -> None:
    from .storage import GoogleDriveStorage

    await super().on_start_async(app)
    await StorageManager.enable_extension_storage_async(GoogleDriveStorage)

  @classmethod
  async def on_close(cls) -> None:
    from .storage import GoogleDriveStorage

    StorageManager.disable_extension_storage(GoogleDriveStorage)
    await super().on_close()
