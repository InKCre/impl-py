from io import BytesIO
from zipfile import ZipFile
import pytest
from pydantic import SecretStr
from pypdf import PdfWriter

from inkcre_core.business.info_base.files import FileError, pdf_pages
from inkcre_core.business.info_base.resolver.contracts import ResolverContentError
from inkcre_core.business.info_base.resolver.inspection import detect_media_type
from inkcre_core.business.info_base.resolver.ofd import ofd_text
from inkcre_core.business.info_base.resolver.zip import _inspect_zip


def package(location="Pages/1.xml", prefix=""):
  content = BytesIO()
  ns = 'xmlns="http://www.ofdspec.org/2016"'
  with ZipFile(content, "w") as archive:
    archive.writestr(
      "OFD.xml", f"<OFD {ns}><DocBody><DocRoot>/Doc/Document.xml</DocRoot></DocBody></OFD>"
    )
    archive.writestr(
      "Doc/Document.xml",
      f'<Document {ns}><Pages><Page BaseLoc="{location}"/></Pages></Document>',
    )
    archive.writestr(
      "Doc/Pages/1.xml",
      f"{prefix}<Page {ns}><Content><TextCode>发票号码</TextCode>"
      "<TextCode>00123</TextCode></Content></Page>",
    )
    archive.writestr("other.xml", "<TextCode>not on page</TextCode>")
  return content.getvalue()


def test_ofd_uses_page_tree_for_new_files_and_legacy_zips(async_runner):
  raw = package()
  assert (
    detect_media_type(raw) == _inspect_zip(raw).detected_media_type == "application/ofd"
  )
  assert async_runner.run(ofd_text(raw)) == "发票号码\n00123"
  for bad in [
    package("../other.xml"),
    package("https://example.test/"),
    package(prefix='<!DOCTYPE Page [<!ENTITY x SYSTEM "file:///irrelevant">]>'),
  ]:
    with pytest.raises(ResolverContentError):
      async_runner.run(ofd_text(bad))


def test_encrypted_pdf_is_ephemeral_and_requires_the_supplied_password():
  buf = BytesIO()
  writer = PdfWriter()
  writer.add_blank_page(100, 100)
  writer.encrypt("only-in-test")
  writer.write(buf)
  raw = buf.getvalue()
  for password, reason in [
    (None, "password_required"),
    (SecretStr("bad-secret"), "incorrect_password"),
  ]:
    with pytest.raises(FileError) as failure:
      pdf_pages(raw, password)
    assert failure.value.reason == reason and "bad-secret" not in str(failure.value)
  assert pdf_pages(raw, SecretStr("only-in-test")) == ("",)
  with pytest.raises(FileError, match="required"):
    pdf_pages(raw)
