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
