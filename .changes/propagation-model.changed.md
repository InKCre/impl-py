图检索的逐节点判断和脚本的 `judge` 共用按序选项。原 Python 入口、向量加权、停止和失败回退保留。自定义决策模型需按边返回 `skip`、`weak` 或 `follow`。漏答会让该节点按规则继续，全部跳过等同于停止。见[图检索判断](../docs/30-unit-tdd/retrieval-program.md#语义传导和显式判断)。
