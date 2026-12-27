"""Credentialed two-world Organization journey for Human graph review."""

from __future__ import annotations

import json
import os
from collections.abc import Container
from pathlib import Path

import pytest
import sqlmodel

from inkcre_core.business.agent import register_core_agent_tools
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.graph_navigation_retrieval import GraphNavigationRetrievalManager
from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.organization import (
  DUPLICATES_ASSERTION_RELATION,
  HAS_MENTION_RELATION,
  REFERS_TO_RELATION,
  SUPERSEDES_RELATION,
  SYNTHESIS_RELATION,
  SupersessionBehaviorResolver,
  jobs,
  register_core_organization_behaviors,
)
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.ai import ChatCapability
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from tests.database import (
  TestSession,
  isolated_config,
  isolated_corpus,
  required_id,
  seed_block,
  seed_relation,
)

from .corpus import Artifact, CorpusManifest, load_manifest, read_artifact


pytestmark = [pytest.mark.acceptance, pytest.mark.usefixtures("job_execution")]

_REQUIRED_ENVIRONMENT = (
  "INKCRE_TEST_DATABASE_URL",
  "INKCRE_ORGANIZATION_ACCEPTANCE_AI_API_KEY",
  "INKCRE_ORGANIZATION_ACCEPTANCE_CHAT_MODEL",
)
_BEHAVIORS = {
  "rumination": jobs.RuminationJobHandler,
  "supersession": jobs.SupersessionJobHandler,
  "refinement": jobs.RefinementJobHandler,
  "evidence stance": jobs.EvidenceStanceJobHandler,
  "synthesis": jobs.SynthesisJobHandler,
  "existing referent anchoring": jobs.ExistingReferentAnchoringJobHandler,
  "duplicate assertion": jobs.DuplicateAssertionJobHandler,
}


def _add_text(db: sqlmodel.Session, artifact: Artifact) -> int:
  form = BlockForm(resolver="core.text.v1", content=read_artifact(artifact.path))
  return required_id(seed_block(form, db).id)


def _ingest(manifest: CorpusManifest) -> dict[str, int]:
  aliases: dict[str, int] = {}
  with TestSession() as db, db.begin():
    for world in manifest.worlds:
      for item in world.artifacts:
        aliases[item.alias] = _add_text(db, item)
      for link in world.relations:
        seed_relation(aliases[link.from_], aliases[link.to], link.content, db)
  return aliases


async def _maintain_lexical_projection() -> None:
  report = await LexicalRetrievalManager.maintain(
    LexicalMaintenanceOptions(max_records=10_000, scan_page_size=100)
  )
  assert report.failed == 0, report.diagnostics


async def _configure_agents(create_model, seed_record) -> None:
  config = {"api_key": os.environ["INKCRE_ORGANIZATION_ACCEPTANCE_AI_API_KEY"]}
  if base_url := os.getenv("INKCRE_ORGANIZATION_ACCEPTANCE_AI_BASE_URL"):
    config["base_url"] = base_url
  model = create_model(
    ChatCapability(
      input_modalities=("text",), output_modalities=("text",), features=("tool_calling",)
    ),
    provider_name="Organization acceptance provider",
    native_model_id=os.environ["INKCRE_ORGANIZATION_ACCEPTANCE_CHAT_MODEL"],
    config=config,
  )
  definitions = json.loads(Path(__file__).with_name("agent_definitions.json").read_text())
  for name, handler in _BEHAVIORS.items():
    definition = definitions["agents"][name]
    prompt = definition["system_prompt"]
    if name != "rumination":
      prompt = definitions["common_system_prompt"] + "\n\n" + prompt
    agent = seed_record(
      AgentDefinitionModel(
        name=f"Organization acceptance: {name}",
        system_prompt=prompt,
        tools=tuple(definition["tools"]),
        tool_choice="auto",
        model=required_id(model.id),
        max_model_calls_per_turn=12,
      )
    )
    setting = handler.behavior.agent_config
    await DeploymentConfigService.replace(
      setting.key, setting.schema_id, {"agent": required_id(agent.id)}
    )


async def _run_round(round_number: int) -> list[dict[str, object]]:
  results: list[dict[str, object]] = []
  for name, handler in _BEHAVIORS.items():
    job = await JobManager.create(handler.contract().id, {"max_seeds": 100})
    job_id = required_id(job.id)
    claimed = await JobManager.run(job_id)
    with TestSession() as db_session:
      closed = db_session.get(JobModel, job_id)
    assert claimed and closed is not None
    assert closed.status is JobStatus.FINISHED, closed.state
    results.append(
      {
        "round": round_number,
        "behavior": name,
        "job": job_id,
        "status": closed.status.value,
        "state": closed.state,
      }
    )
  return results


def _apply_upstream_change(manifest: CorpusManifest, aliases: dict[str, int]) -> None:
  change = manifest.upstream_change
  with TestSession() as db, db.begin():
    block_id = _add_text(db, change)
    seed_relation(aliases[change.predecessor], block_id, change.relation, db)
  aliases[change.alias] = block_id


async def _use_readback(previous: Container[int]) -> dict[str, object]:
  with TestSession() as db:
    blocks = db.exec(sqlmodel.select(BlockModel)).all()
    relations = db.exec(sqlmodel.select(RelationModel)).all()
  added = {key: block for block in blocks if (key := required_id(block.id)) not in previous}
  graph = {
    "blocks": [
      {"id": key, "resolver": block.resolver, "content": block.content}
      for key, block in added.items()
    ],
    "relations": [
      {
        "id": link.id,
        "from": link.from_block_id,
        "content": link.content,
        "to": link.to_block_id,
      }
      for link in relations
      if link.from_block_id in added or link.to_block_id in added
    ],
  }

  def edges(*labels: str) -> list[RelationModel]:
    return [link for link in relations if link.content in labels]

  duplicate_edges = edges(DUPLICATES_ASSERTION_RELATION)
  supersession_edges = edges(SUPERSEDES_RELATION)
  descriptor = next(
    (
      block
      for block in blocks
      if block.resolver == SupersessionBehaviorResolver.__rsotype__
    ),
    None,
  )
  duplicate_components = None
  if duplicate_edges:
    duplicate_seeds = tuple(
      dict.fromkeys(
        endpoint
        for relation in duplicate_edges
        for endpoint in (relation.from_block_id, relation.to_block_id)
      )
    )
    duplicate_components = (
      await GraphNavigationRetrievalManager.get_connected_components(
        duplicate_seeds,
        contents=(DUPLICATES_ASSERTION_RELATION,),
      )
    ).model_dump(mode="json")

  lineage = None
  if descriptor is not None and supersession_edges:
    lineage = await ResolverManager.invoke_method(
      descriptor,
      "read_lineage",
      {"focal_block_id": supersession_edges[0].from_block_id},
    )
    lineage = lineage.model_dump(mode="json")

  return {
    "graph": graph,
    "later_use": {
      "duplicate_components": duplicate_components,
      "supersession_lineage": lineage,
      "synthesis_basis": [r.model_dump(mode="json") for r in edges(SYNTHESIS_RELATION)],
      "referent_paths": [
        r.model_dump(mode="json") for r in edges(HAS_MENTION_RELATION, REFERS_TO_RELATION)
      ],
    },
  }


@pytest.mark.skipif(
  not all(os.getenv(name) for name in _REQUIRED_ENVIRONMENT),
  reason=(
    "requires a migrated PostgreSQL database and Organization acceptance chat provider"
  ),
)
async def test_two_information_worlds_are_organized_for_human_review(
  create_model, seed_record
) -> None:
  manifest = load_manifest()
  register_core_agent_tools()
  register_core_resolvers()
  register_core_organization_behaviors()
  await JobManager.sync_job_types()
  keys = [handler.behavior.agent_config.key for handler in _BEHAVIORS.values()]
  with isolated_corpus(JobModel, BlockModel) as initial, isolated_config(*keys):
    aliases = _ingest(manifest)
    await _maintain_lexical_projection()
    await _configure_agents(create_model, seed_record)
    job_results = await _run_round(1)
    _apply_upstream_change(manifest, aliases)
    await _maintain_lexical_projection()
    job_results.extend(await _run_round(2))

    evidence = {
      "aliases": aliases,
      "jobs": job_results,
      **await _use_readback(initial[BlockModel]),
    }
    print("ORGANIZATION_ACCEPTANCE_EVIDENCE=" + json.dumps(evidence, ensure_ascii=False))
