"""Agent 学习资产目录脚手架。

只在缺失时创建目录与模板，不覆盖 Agent 已经写过的内容。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from core import paths as core_paths

LEARNING_DIRS = (
    "knowledge/experiences",
    "knowledge/heuristics",
    "knowledge/principles",
    "workflows",
    "tools/scripts",
    "tools/utilities",
    "experiments/records",
    "experiments/evaluations",
    "history",
)

README_TEMPLATE = """# 私有 workspace

这里是 {agent_id} 自己的长期工作区，跨任务保留。

- 草稿、笔记、中间产物放在这里；
- 可复用的辅助脚本可以放在 `tools/`；
- 大段内容先写进这里，再分步写入 Task Workspace；
- Task Workspace 放本次任务的交付物和验收产物。

## 学习资产

以下目录用于记录你自己的可复用经验、规则、流程和工具，
可以直接使用现有工具读写：

- `knowledge/experiences/`：经验条目；
- `knowledge/heuristics/`：启发式规则；
- `knowledge/principles/`：原则与判断依据；
- `workflows/`：可复用工作流程；
- `tools/scripts/`：脚本工具；
- `tools/utilities/`：其他小工具；
- `experiments/records/`：实验与任务记录；
- `experiments/evaluations/`：验证与评估结果；
- `history/`：资产旧版本留档；
- `index.md`：学习资产索引。新增、更新或弃用资产时同步更新它。

建议在条目中记录名称、内容、适用条件、不适用条件或例外、来源、
验证情况、成功/失败案例和状态（experimental / candidate / validated /
deprecated）。状态升级以实际执行或验证证据为准；遇到反例时先修订
适用条件或增加例外，不要直接删除规则。工具条目记录用途、用法、
输入输出和验证结果；修改工具时把旧版本保存到 `history/`。
"""

INDEX_TEMPLATE = """# 学习资产索引

> 这里记录你拥有的可复用工具、经验、启发/原则、工作流和实验。
> 任务开始时本文件内容会交给 Agent；请保持简洁，并写明详情路径。

## 工具
<!-- 记录工具用途、适用场景、使用方式与详情路径 -->

## 经验
<!-- 记录经验适用条件、不适用/例外、关键做法与详情路径 -->

## 启发与原则
<!-- 记录个人总结出的判断原则和启发 -->

## 工作流
<!-- 记录可复用的步骤流程 -->

## 实验与评估
<!-- 记录实验、工具验证和评估结果 -->
"""


def _read_text_if_exists(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def ensure_learning_scaffold(
    workspace_root: Path | str,
    *,
    agent_id: str = "Agent",
) -> dict:
    """确保一个 Agent 的 workspace 具备学习资产目录与模板。

    - 目录只创建缺失的；
    - README.md / index.md 只在不存在时写入模板；
    - 不覆盖已有文件。
    """
    root = Path(workspace_root)
    root.mkdir(parents=True, exist_ok=True)

    created_dirs: list[str] = []
    for relative in LEARNING_DIRS:
        directory = root / relative
        if not directory.exists():
            directory.mkdir(parents=True, exist_ok=True)
            created_dirs.append(relative)

    readme = root / "README.md"
    created_readme = False
    if not readme.exists():
        readme.write_text(
            README_TEMPLATE.format(agent_id=agent_id), encoding="utf-8")
        created_readme = True

    index = root / "index.md"
    created_index = False
    if not index.exists():
        index.write_text(INDEX_TEMPLATE, encoding="utf-8")
        created_index = True

    return {
        "root": str(root),
        "created_dirs": created_dirs,
        "created_readme": created_readme,
        "created_index": created_index,
        "index_chars": len(_read_text_if_exists(index)),
    }


def ensure_learning_scaffold_for_agent(
    agent_id: str,
    *,
    agents_dir: Optional[Path | str] = None,
) -> dict:
    """按 Agent ID 创建/补齐学习资产目录和模板。"""
    agent_id = str(agent_id or "").strip()
    if not agent_id:
        raise ValueError("agent_id 不能为空")
    base = Path(agents_dir) if agents_dir is not None else core_paths.AGENTS_DIR
    workspace_root = base / agent_id / "workspace"
    return ensure_learning_scaffold(workspace_root, agent_id=agent_id)
