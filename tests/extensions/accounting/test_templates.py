import json

from extensions.accounting import catalog
from extensions.accounting.domain import Definition
from extensions.accounting import resolver as projection


def test_every_packaged_template_uses_generic_definitions():
  packaged = catalog.templates()
  assert {key: len(value["accounts"]) for key, value in packaged.items()} == {
    "general": 7,
    "personal-cn": 25,
    "small-enterprise-cn": 66,
  }
  assert packaged["personal-cn"]["definitions"] == []
  for template in packaged.values():
    for definition in template["definitions"]:
      Definition.model_validate(definition)


def test_template_discovery_only_requires_data(tmp_path, monkeypatch):
  (tmp_path / "templates").mkdir()
  template = {"name": "Independent", "version": 1, "accounts": [], "definitions": []}
  (tmp_path / "templates" / "independent.json").write_text(json.dumps(template))
  monkeypatch.setattr(catalog, "files", lambda _: tmp_path)
  assert catalog.templates() == {"independent": template}


def test_accounting_projection_is_excluded_from_vector_index():
  assert projection.RecordResolver.vector_index is False


def test_other_receivables_and_payables_track_parties():
  accounts = catalog.templates()["small-enterprise-cn"]["accounts"]
  assert {"1221", "2241"} <= {row["code"] for row in accounts if row.get("open_items")}
