from hashlib import sha256

from mcp.client import Client
from mcp.server import MCPServer

from app.business.sink.mcp import MCPSink
from app.business.sink.skill import InkCreSkillsExtension, _skill_entry
from inkcre_core.schemas.sink import SinkModel


def test_discovered_skill_metadata_and_digest_match_the_read_resource(async_runner):
  server = MCPServer("skill-consumer", extensions=[InkCreSkillsExtension()])
  sink = MCPSink(SinkModel(id=1, type="core.mcp.v1", config={"pat": "test-only"}))
  sink._register_resources(server)
  entry = _skill_entry()

  async def read():
    async with Client(server, mode="legacy") as client:
      return await client.read_resource(entry["uri"])

  (resource,) = async_runner.run(read()).contents
  assert resource.mime_type == "text/markdown" and hasattr(resource, "text")
  header = resource.text.split("---", 2)[1]
  for key, value in entry["frontmatter"].items():
    assert f"{key}: {value}" in header.splitlines()
  assert entry["resources"] == [
    {"uri": entry["uri"], "digest": "sha256:" + sha256(resource.text.encode()).hexdigest()}
  ]
