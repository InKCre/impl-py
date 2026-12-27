"""Exercise the local wire contract without downloading weights in CI."""

from types import SimpleNamespace

import numpy as np
import pytest

from inkcre_core.business.ai import AIManager, AIInputUnavailableError
from inkcre_core.business.ai.dialects import multilingual_e5 as e5
from inkcre_core.schemas.ai import AIModelModel, AIProviderModel, EmbeddingCapability


def test_local_e5_prefix_mask_and_query_center(tmp_path, async_runner, monkeypatch):
  batches = []

  def tokenize(inputs):
    batches.append(inputs)
    return [
      SimpleNamespace(
        ids=[1 if text.endswith("样本") else 0, 2], attention_mask=[1, 0], type_ids=[0, 0]
      )
      for text in inputs
    ]

  def infer(outputs, arrays):
    ids = arrays["input_ids"]
    states = np.zeros((len(ids), 2, 384))
    states[np.arange(len(ids)), 0, ids[:, 0]] = 2.0
    states[:, 1, 2] = 1e6
    return (states,)

  tokenizer = SimpleNamespace(
    enable_padding=lambda **kw: None,
    enable_truncation=lambda **kw: None,
    encode_batch=tokenize,
  )
  session = SimpleNamespace(
    get_inputs=lambda: [
      SimpleNamespace(name="input_ids"),
      SimpleNamespace(name="attention_mask"),
    ],
    run=infer,
  )
  modules = {
    "tokenizers": SimpleNamespace(
      Tokenizer=SimpleNamespace(from_file=lambda path: tokenizer)
    ),
    "onnxruntime": SimpleNamespace(
      SessionOptions=SimpleNamespace, InferenceSession=lambda *args, **kwargs: session
    ),
  }
  monkeypatch.setattr(e5, "import_module", modules.__getitem__)
  monkeypatch.setattr(AIManager, "_DIALECTS", AIManager._DIALECTS.copy())
  e5.register_multilingual_e5(tmp_path)
  provider = AIProviderModel(
    id=1, name="test", dialect=e5.DIALECT, config={"han_query_baseline": ["样本"]}
  )
  model = AIModelModel(
    id=2,
    provider=1,
    native_model_id=e5.MODEL,
    capabilities=(
      EmbeddingCapability(input_modalities=["text"], output_modalities=["vector"]),
    ),
  )
  records = (model, provider)
  (doc,) = async_runner.run(AIManager.embed(2, ["简介"], 384, records=records))
  query, english = async_runner.run(
    AIManager.embed(2, ["查询", "query"], 384, purpose="query", records=records)
  )
  assert batches == [["passage: 简介"], ["query: 查询", "query: query"], ["query: 样本"]]
  assert doc[:3] == english[:3] == (1.0, 0.0, 0.0)
  assert query[:3] == pytest.approx((2**-0.5, -(2**-0.5), 0))
  with pytest.raises(AIInputUnavailableError):
    async_runner.run(AIManager.embed(2, ["query"], 1024, records=records))


def test_query_peer_lazily_loads_native_model_and_refuses_indexing(
  tmp_path, async_runner, monkeypatch
):

  batches = []

  class Options:
    def add_session_config_entry(self, name, value):
      assert (name, value) == ("session.disable_prepacking", "1")

  def infer(_outputs, feed):
    batches.append(feed["input_ids"].tolist())
    return (np.ones((*feed["input_ids"].shape, 384)),)

  modules = {
    "sentencepiece": SimpleNamespace(
      SentencePieceProcessor=lambda **kw: SimpleNamespace(
        encode=lambda text: [9, 0, 12] if len(text) < 25 else [5] * 800
      )
    ),
    "onnxruntime": SimpleNamespace(
      SessionOptions=Options,
      GraphOptimizationLevel=SimpleNamespace(ORT_DISABLE_ALL=0),
      InferenceSession=lambda *a, **kw: SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name="input_ids")], run=infer
      ),
    ),
  }
  loaded = []

  def module(name):
    loaded.append(name)
    return modules[name]

  monkeypatch.setattr(e5, "import_module", module)
  monkeypatch.setattr(AIManager, "_DIALECTS", AIManager._DIALECTS.copy())
  e5.register_multilingual_e5(tmp_path, query_only=True)
  provider = AIProviderModel(id=1, name="test", dialect=e5.DIALECT, config={})
  model = AIModelModel(
    id=2,
    provider=1,
    native_model_id=e5.MODEL,
    capabilities=(
      EmbeddingCapability(input_modalities=["text"], output_modalities=["vector"]),
    ),
  )
  records = (model, provider)
  assert AIManager.embedding_mode(provider) == "query"
  with pytest.raises(AIInputUnavailableError):
    async_runner.run(AIManager.embed(2, ["not for this peer"], 384, records=records))
  assert not loaded
  for q in ["中文", "a" * 1000]:
    result = async_runner.run(
      AIManager.embed(2, [q], 384, records=records, purpose="query")
    )
    assert len(result[0]) == 384
  assert batches[0] == [[0, 10, 3, 13, 2]]
  assert batches[1] == [[0] + [6] * 510 + [2]]
  assert loaded.count("onnxruntime") == 1
