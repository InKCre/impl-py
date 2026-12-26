from __future__ import annotations

from inkcre_core.business.info_base.resolver import JSONResolver, TextProjectionContext

from .schema import (
  FOLDER_RESOLVER,
  MEMBERSHIP_RESOLVER,
  USER_RESOLVER,
  VIDEO_RESOLVER,
  BilibiliRecord,
  Folder,
  Membership,
  User,
  Video,
  record_title,
)


class _Reader[Record: BilibiliRecord](JSONResolver[Record], rso_type=None):
  decode_inline = False

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    """get text"""
    del context, materialize_missing
    value = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    description = value.description if isinstance(value, (Folder, Video)) else None
    return "\n".join(part for part in (record_title(value), description) if part)

  async def get_label(self, *, refresh: bool = False) -> str:
    """get label"""
    return record_title(
      await self.get_solved_content(refresh=refresh, materialize_missing=False)
    )


class UserResolver(_Reader[User], rso_type=USER_RESOLVER): ...


class FolderResolver(_Reader[Folder], rso_type=FOLDER_RESOLVER): ...


class VideoResolver(_Reader[Video], rso_type=VIDEO_RESOLVER): ...


class MembershipResolver(_Reader[Membership], rso_type=MEMBERSHIP_RESOLVER): ...


__all__ = ["FolderResolver", "MembershipResolver", "UserResolver", "VideoResolver"]
