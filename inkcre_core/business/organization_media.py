"""Compatibility imports for media interpretation callers."""

from .organization.media_interpretation import (
  MEDIA_INTERPRETATION_CONFIG_KEY as MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA as MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  MEDIA_INTERPRETATION_JOB_TYPE as MEDIA_INTERPRETATION_JOB_TYPE,
  MediaInterpretationBehaviorResolver,
)


can_handle_media_interpretation = MediaInterpretationBehaviorResolver.can_handle_automatic
interpret_missing_media = MediaInterpretationBehaviorResolver.interpret_missing_media
