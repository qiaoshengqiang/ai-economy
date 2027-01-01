"""Agent 私有学习资产：目录脚手架、索引注入、任务结束反思提示。"""

from learning.scaffold import (
    LEARNING_DIRS,
    ensure_learning_scaffold,
    ensure_learning_scaffold_for_agent,
)
from learning.service import LearningService

__all__ = [
    "LEARNING_DIRS",
    "LearningService",
    "ensure_learning_scaffold",
    "ensure_learning_scaffold_for_agent",
]
