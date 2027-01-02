from .main import ResolverManager


def register_core_resolvers() -> None:
  """Register built-in decoders independently of extension loading."""
  from inkcre_core.business.source.resolver import SourceResolver

  from .audio import AudioResolver
  from .epub import EPUBResolver
  from .file import FileResolver
  from .folder import FolderResolver
  from .html import HTMLResolver
  from .image import ImageResolver
  from .ofd import OFDResolver
  from .pdf import PDFResolver
  from .text import TextResolver
  from .markdown import MarkdownResolver
  from .video import VideoResolver
  from .zip import ZIPResolver

  for resolver_class in (
    TextResolver,
    MarkdownResolver,
    HTMLResolver,
    ImageResolver,
    AudioResolver,
    VideoResolver,
    OFDResolver,
    PDFResolver,
    EPUBResolver,
    ZIPResolver,
    FileResolver,
    FolderResolver,
    SourceResolver,
  ):
    ResolverManager.register_resolver(resolver_class)
