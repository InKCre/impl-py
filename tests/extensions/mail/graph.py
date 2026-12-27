"""Mailbox graphs for replaying provider observations in the caller's transaction."""

from inkcre_core.persistence.source.uow import SourceUnitOfWork
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from extensions.mail.reconcile import MailGraphReconciler
from extensions.mail.schema import CanonicalMailbox, MailboxFact


async def mailbox(mail: MailGraphReconciler, name: str) -> BlockModel:
  return await mail.ensure_mailbox(
    MailboxFact(mailbox=CanonicalMailbox(name=name), uid_validity=4)
  )


async def mail_graph(uow: SourceUnitOfWork) -> tuple[MailGraphReconciler, BlockModel]:
  source = await uow.graph.blocks.create(BlockForm(resolver="core.text.v1", content="Mail"))
  mail = MailGraphReconciler(uow, source)
  return mail, await mailbox(mail, "INBOX")
