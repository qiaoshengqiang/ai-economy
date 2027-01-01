"""Agent 学习资产服务。

这里只做三件轻量的事：
1. 确保 Agent 私有 workspace 下有学习资产目录和模板；
2. 把 index.md 内容与事实边界拼进任务提示词；
3. 生成任务结束后的独立反思提示词。

不解析 front matter，不做检索打分，也不拦截 Agent 直接读写自己的文件。
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional

from learning.scaffold import ensure_learning_scaffold


class LearningService:
    def __init__(self, *, agents_dir: Optional[Path | str] = None) -> None:
        self.agents_dir = Path(agents_dir) if agents_dir is not None else None

    def _root(self, agent_id: str, workspace_root: Optional[Path | str]) -> Path:
        if workspace_root is not None:
            return Path(workspace_root)
        if self.agents_dir is not None:
            return self.agents_dir / str(agent_id) / "workspace"
        from core import paths as core_paths

        return core_paths.AGENTS_DIR / str(agent_id) / "workspace"

    def ensure_agent(
        self,
        agent_id: str,
        *,
        workspace_root: Optional[Path | str] = None,
    ) -> dict:
        return ensure_learning_scaffold(
            self._root(agent_id, workspace_root), agent_id=str(agent_id))

    def _index_text(self, root: Path) -> str:
        try:
            return (root / "index.md").read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def task_context(
        self,
        agent_id: str,
        *,
        workspace_root: Optional[Path | str] = None,
        extra_lines: Iterable[str] = (),
    ) -> str:
        """任务开始时交给 Agent 的私有学习资产区块。"""
        root = self._root(agent_id, workspace_root)
        self.ensure_agent(agent_id, workspace_root=root)
        index_text = self._index_text(root)
        lines = [
            "========== 私有学习资产 ==========",
            f"你的私有 workspace：{root}",
            "以下学习资产属于你，可以用现有工具直接读写。",
            "学习资产目录：knowledge/experiences/、knowledge/heuristics/、"
            "knowledge/principles/、workflows/、tools/scripts/、"
            "tools/utilities/、experiments/records/、"
            "experiments/evaluations/、history/。",
            "目录职责：",
            "- knowledge/experiences/：具体任务经历 / 案例复盘（发生了什么、结果）；",
            "- knowledge/heuristics/：从经验提炼的启发式规则——遇到什么情况时"
            "优先怎么做 / 先检查什么，写明适用条件与例外；",
            "  例：交付 WPS/Word docx 公式时，先检查是否原生 OMML；"
            "QuickLook 预览不能作为公式缺失的证据；",
            "- knowledge/principles/：更稳定的原则与判断依据（为什么这样判断）；",
            "- workflows/：可复用步骤流程；tools/：可执行脚本/工具。",
            f"目录说明见 {root / 'README.md'}，索引见 {root / 'index.md'}。",
            "",
            "你可以在自己的 workspace 内创建和更新学习资产；",
            "不要修改 AIEOS 系统代码、系统设置或其他 Agent 的私有目录。",
        ]
        for item in extra_lines or ():
            text = str(item or "").strip()
            if text:
                lines.append(text)
        if index_text:
            lines.extend([
                "",
                "========== 学习资产索引 ==========",
                index_text,
            ])
        return "\n".join(lines)

    def reflection_prompt(
        self,
        agent_id: str,
        *,
        task_id: str = "",
        description: str = "",
        status: str = "",
        summary: str = "",
        workspace_root: Optional[Path | str] = None,
    ) -> str:
        """任务结束后的一次独立回顾提示词。"""
        root = self._root(agent_id, workspace_root)
        self.ensure_agent(agent_id, workspace_root=root)
        index_text = self._index_text(root)
        parts = [
            "========== 任务结束反思 ==========",
            "任务已经结束。这是一次独立回顾，不是继续执行任务。",
        ]
        task_line = f"任务：{task_id}"
        if status:
            task_line += f"（{status}）"
        parts.append(task_line)
        if description:
            parts.append("任务描述：\n" + str(description)[:4000])
        if summary:
            parts.append("结果摘要：\n" + str(summary)[:6000])
        parts.extend([
            f"你的私有 workspace：{root}",
            f"学习资产目录说明：{root / 'README.md'}",
        ])
        if index_text:
            parts.extend([
                "当前 index.md 内容：\n" + index_text,
            ])
        parts.extend([
            "请检查是否有值得保留的经验、启发式规则、原则、流程或工具：",
            "- 有：按 README 约定创建或更新对应目录中的资产文件，并同步更新 index.md；",
            "- 若本次经验可抽象为「遇到什么情况时优先怎么做 / 先检查什么」的"
            "快速判断规则（heuristic），写入 knowledge/heuristics/，"
            "写明适用条件、例外与来源/验证，并同步更新 index.md 的"
            "「启发式规则」分区；",
            "- 没有值得保留的内容：直接结束，不要新增；",
            "- 遇到反例时先修订适用条件或例外，不要直接删除规则；",
            "- 更新或替换工具时保留旧版本到 history/；",
            "- 只修改你自己的学习资产，不修改任务工作目录、AIEOS 代码或其他 Agent 的目录。",
            "完成后简要回复即可。",
        ])
        return "\n".join(parts)


__all__ = ["LearningService"]
