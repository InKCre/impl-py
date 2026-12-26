from inkcre_core.schemas.info_base.main import (
  GraphBlockIDMapping,
  GraphForm,
  SubmitGraphResult,
  StarsGraphForm,
)
from inkcre_core.schemas.info_base.block import BlockForm, BlockID, BlockModel
from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel

from inkcre_core.persistence.info_base.repository import BlockRepository
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow


async def persist_graph(graph: GraphForm, uow: GraphUnitOfWork) -> SubmitGraphResult:
  """Add a flat graph to the supplied unit of work without ending its transaction."""
  blocks = await uow.blocks.create_many(graph.blocks)
  mappings: list[GraphBlockIDMapping] = []
  for form, block in zip(graph.blocks, blocks, strict=True):
    if block.id is None:
      raise RuntimeError("Inserted Block is missing its database ID")
    mappings.append(GraphBlockIDMapping(local_id=form.id, id=block.id))
  persisted_ids = {mapping.local_id: mapping.id for mapping in mappings}
  await uow.relations.create_many(
    RelationCreateForm(
      from_block_id=persisted_ids.get(form.from_block_id, form.from_block_id),
      to_block_id=persisted_ids.get(form.to_block_id, form.to_block_id),
      content=form.content,
    )
    for form in graph.relations
  )
  return SubmitGraphResult(blocks=tuple(mappings))


async def submit_graph(graph: GraphForm) -> SubmitGraphResult:
  """Commit one complete flat graph before returning its Block identity mapping."""
  async with graph_uow() as uow:
    result = await persist_graph(graph, uow)
  return result


async def get_related_block(
  block_id: int, *, content: str, outgoing: bool = True
) -> BlockModel | None:
  async with graph_uow() as uow:
    return await uow.blocks.get_related(block_id, content=content, outgoing=outgoing)


async def reconcile_block(form: BlockForm, blocks: BlockRepository) -> BlockModel:
  """Let the resolver define identity, including extension-specific keys."""
  from .resolver import ResolverManager

  resolver = ResolverManager.get(BlockModel.model_validate(form))
  existing = await resolver.get_existing_async(blocks)
  return existing if existing is not None else await blocks.create(form)


async def persist_stars(graph: StarsGraphForm, uow: GraphUnitOfWork) -> BlockModel:
  """Reconcile each star before visiting its outgoing and then incoming arcs."""

  async def visit(star: StarsGraphForm) -> tuple[BlockModel, BlockID]:
    block = await reconcile_block(star.block, uow.blocks)
    if block.id is None:
      raise RuntimeError("Persisted star Block is missing its database ID")
    for arc in star.out_arcs:
      _, target = await visit(arc.to_graph)
      await uow.relations.fetchsert(
        RelationModel(
          from_block_id=block.id, to_block_id=target, content=arc.relation.content
        )
      )
    for arc in star.in_arcs:
      _, source = await visit(arc.from_graph)
      await uow.relations.fetchsert(
        RelationModel(
          from_block_id=source, to_block_id=block.id, content=arc.relation.content
        )
      )
    return block, block.id

  root, _ = await visit(graph)
  return root


async def submit_stars(graph: StarsGraphForm) -> BlockModel:
  async with graph_uow() as uow:
    result = await persist_stars(graph, uow)
  return result
