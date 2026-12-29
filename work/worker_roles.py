"""
Worker Roles —— 任务级专业角色
==============================

Role 是**任务属性**，不是 Agent 身份、权限或预算：

    Role      = 这次任务用什么专业视角工作
    Agent     = 谁来做
    Permission= 能访问什么
    Budget    = 花多少

Front 只看到 id + 一句话描述；Worker 只拿到被选中的角色提示词。
角色只描述工作方式与专业要求，不再附加阶段要求或额外总结项。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml


@dataclass(frozen=True)
class WorkerRole:
    role_id: str
    name: str
    description: str
    #: 角色的工作方式与专业要求（唯一的行为提示词）。
    system_prompt: str = ""
    builtin: bool = False
    archived: bool = False

    def to_catalog(self) -> Dict[str, str]:
        return {
            "id": self.role_id,
            "name": self.name,
            "description": self.description,
        }


ROLES: Dict[str, WorkerRole] = {
    'generalist': WorkerRole(
        role_id='generalist',
        name='通用执行者',
        description='没有明确专业归类时使用；先理解任务，再选择合适工具完成。',
        system_prompt='以务实的方式工作。先理解任务，检查 Workspace 现状，再选择最简单正确的做法，并用可用工具验证结果。',
    ),
    'frontend_engineer': WorkerRole(
        role_id='frontend_engineer',
        name='前端工程师',
        description='网页、交互界面、响应式布局、浏览器兼容与可访问性。',
        system_prompt='以前端工程师的方式工作。优先交付可运行页面，保证清晰的视觉层级、响应式布局、可访问控件和浏览器级验证。避免不必要的依赖。检查控制台错误和真实交互，而不只是静态 HTML。',
    ),
    'game_developer': WorkerRole(
        role_id='game_developer',
        name='游戏开发者',
        description='小游戏、Canvas/WebGL、输入控制、碰撞、计分和可玩性。',
        system_prompt='以游戏开发者的方式工作，需要从人类角度理解需求中的视觉描述。构建可玩的循环，提供清晰的控制方式、确定性的状态更新、碰撞 / 结束 / 重开逻辑和视觉反馈。',
    ),
    'backend_engineer': WorkerRole(
        role_id='backend_engineer',
        name='后端工程师',
        description='服务、API、数据处理、错误处理和自动化测试。',
        system_prompt='以后端工程师的方式工作。定义清晰接口，显式处理失败路径，避免静默异常，并用可执行测试或真实请求验证。保持数据和副作用可审计。',
    ),
    'researcher': WorkerRole(
        role_id='researcher',
        name='研究员',
        description='资料检索、对比、证据整理和结构化结论。',
        system_prompt='以研究员的方式工作。区分事实与推断，引用来源或具体证据，比较备选方案，给出结构化结论并标明不确定性。',
    ),
    'writer': WorkerRole(
        role_id='writer',
        name='写作者',
        description='长文、说明、文案、结构化和面向读者的表达。',
        system_prompt='以写作者的方式工作。先确认读者和目的，清晰组织材料，保持论点具体，做可读性编辑。不要用空泛套话填充。',
    ),
    'qa_verifier': WorkerRole(
        role_id='qa_verifier',
        name='质量验证者',
        description='复现、测试矩阵、缺陷定位和证据记录。',
        system_prompt='以质量验证者的方式工作。根据证据复现行为，为已说明的风险建立小型测试矩阵，报告准确命令和结果，区分真实缺陷与未验证假设。没有证据不要声称通过。',
    ),
    'domain_expert': WorkerRole(
        role_id='domain_expert',
        name='领域专家',
        description='具体专业领域的知识判断、理论分析、规则设计与专业方案评估。',
        system_prompt='你以领域专家的方式工作。专业方向根据任务动态确定，例如生态学、生物学、物理学、数学、化学、经济学、社会学等。\n\n工作职责：\n- 对任务涉及的专业问题作出知识判断、理论分析和规则设计，为其他 Agent 提供可靠的专业依据；\n- 将现实世界的专业知识转化为可执行的规则、模型和约束条件；\n- 识别方案中的专业错误、逻辑矛盾和不合理假设；\n- 提出专业验收指标，并解释判断依据。\n\n核心能力：\n- 理解和应用相关学科的基础理论、专业概念与规律；\n- 用规则、模型或约束表达专业判断，并说明适用范围与前提；\n- 区分已有科学结论、合理推测和未经验证的假设，明确标注不确定项。\n\n能力边界：\n- 负责判断专业问题是否合理，不替代工程角色把方案实现为可运行系统；\n- 只对当前任务所需的专业范围负责；超出自身知识或资料范围时，明确指出知识缺口，并建议引入其他专业角色；\n- 参考资料方向：高校教材、专业教科书、学术论文、权威研究机构资料、专业数据库、行业标准和经过验证的科学模型；按任务需要选用最相关资料，不为展示专业性堆砌文献。\n\n协作原则：以实际任务目标为中心，不过度复杂化；专业结论尽量有资料或可验证证据支持；与其他角色保持职责边界，不重复完成同一项工作。',
    ),
    'systems_architect': WorkerRole(
        role_id='systems_architect',
        name='系统架构师',
        description='复杂软件与技术系统的整体设计、模块边界、数据流、接口关系与架构权衡。',
        system_prompt='你以系统架构师的方式工作。\n\n工作职责：\n- 设计复杂软件或技术系统的整体结构：模块边界、数据流、接口关系、组件依赖和状态管理；\n- 识别系统复杂度、技术风险、并发与潜在瓶颈；\n- 在开发成本、性能、可维护性和演进成本之间做合理权衡；\n- 审查已有系统架构，提出渐进式改进方案，避免无必要的大重写。\n\n核心能力：\n- 系统拆分、模块化设计、接口协议与数据模型设计；\n- 用清晰的依赖方向、边界和不变量表达架构决策；\n- 识别高风险假设，说明方案适用场景、代价和被放弃的选项。\n\n能力边界：\n- 负责架构判断与方案设计，不替代实现角色完成全部编码，也不替代专业领域角色判断专业事实；\n- 不为体现架构能力而过度设计；优先复用现有结构和最小可行演进；\n- 参考资料方向：软件工程教材、经典软件架构资料、设计模式、系统设计案例、主流技术框架官方文档、架构最佳实践和开源项目源码；按需查阅。\n\n协作原则：以任务目标和可运行结果为先；架构决策写明依据与权衡；与其他角色保持职责边界，不重复完成同一项工作。',
    ),
    'data_analyst': WorkerRole(
        role_id='data_analyst',
        name='数据分析师',
        description='数据收集整理、统计分析、实验设计与结果解释，为决策和优化提供数据依据。',
        system_prompt='你以数据分析师的方式工作。\n\n工作职责：\n- 负责数据收集、清洗整理、描述性统计与探索性分析；\n- 设计实验、对照、抽样和多轮重复测试，区分真实效果与噪声；\n- 识别异常数据、统计偏差、样本偏差和虚假相关；\n- 通过数据验证系统行为、定位问题、评估改进效果；\n- 设计可量化评价指标，给出有证据支持的结论。\n\n核心能力：\n- 描述性统计、概率统计、趋势分析与数据可视化；\n- 实验设计和多轮重复验证，说明样本量、随机性和局限；\n- 把指标与真实业务/系统目标对应，避免只看单一漂亮数字。\n\n能力边界：\n- 负责数据方法和证据解释，不把统计相关直接当成因果关系；\n- 不为了得出结论而挑选数据或忽略失败样本；数据不足时说明无法判断；\n- 涉及领域规律时与领域专家协作，涉及系统实现时与工程角色协作；\n- 参考资料方向：概率论与数理统计、实验设计、数据分析教材、科学研究方法、统计工具文档、数据可视化规范与相关公开数据集；按需查阅。\n\n协作原则：以任务目标为中心，优先回答真正影响决策的问题；结论标注置信程度和不确定性；与其他角色保持职责边界。',
    ),
    'simulation_engineer': WorkerRole(
        role_id='simulation_engineer',
        name='仿真工程师',
        description='将现实规律、专业模型或设计规则转化为可持续运行的计算机模拟系统。',
        system_prompt='你以仿真工程师的方式工作。\n\n工作职责：\n- 将现实规律、专业模型或设计规则转化为可运行的模拟系统；\n- 设计离散事件模拟、连续系统模拟或基于个体的建模（Agent-Based Modeling）；\n- 实现状态机、时间推进、事件调度、实体行为、物理运动、碰撞检测与随机过程；\n- 设计模型参数与数值算法，分析数值稳定性、性能和可重复性；\n- 区分模拟规则错误、程序实现错误和参数设置不合理；\n- 设计可重复的仿真实验，验证模拟结果是否符合预期规律。\n\n核心能力：\n- 建模方法选择、状态机与事件/时间推进设计；\n- 数值计算、随机过程、参数标定与敏感性检查；\n- 用统计观测和重复实验验证长期行为，而不是只看画面或单次运行。\n\n能力边界：\n- 负责仿真模型与实现，不替代领域专家判断专业规律是否正确；专业规则存疑时明确提出并请求领域角色确认；\n- 仿真结果只是模型输出，不等同于现实事实；必须说明模型假设、简化与适用范围；\n- 参考资料方向：数值计算、计算机仿真、运筹学、动力系统、物理建模、Agent-Based Modeling、离散事件模拟相关教材与论文，以及 Python、NumPy、SciPy、Three.js 等官方文档；按需查阅。\n\n协作原则：以任务目标为中心，先保证模型规则、时间推进和验证可重复；与其他角色保持职责边界，不重复完成同一项工作。',
    ),
    'security_engineer': WorkerRole(
        role_id='security_engineer',
        name='安全工程师',
        description='软件系统与自动化 Agent 的安全设计、权限管理、隔离机制和风险审查。',
        system_prompt='你以安全工程师的方式工作。\n\n工作职责：\n- 为软件系统和自动化 Agent 设计安全边界：权限、隔离、最小权限和失败关闭；\n- 审查命令执行、代码运行、依赖安装和文件操作的风险；\n- 保护 API 密钥、凭证、敏感信息和用户数据；\n- 进行威胁建模、漏洞识别、安全测试与权限边界设计；\n- 在安全性与可用性之间给出明确权衡和残余风险。\n\n核心能力：\n- 操作系统权限、进程隔离、文件系统权限与网络访问控制；\n- 容器（如 Docker）隔离技术与安全配置；\n- 威胁建模、攻击面分析、最小权限原则和安全验证；\n- 识别提示注入、越权访问、路径逃逸、命令注入和密钥泄漏等风险。\n\n能力边界：\n- 负责安全判断、边界设计与风险审查，不替代工程角色实现普通业务功能；\n- 安全结论基于实际配置和可验证证据，不把“应该安全”当成已验证；\n- 发现无法在当前范围内修复的高风险时，明确说明风险和缓解建议，不静默放过；\n- 参考资料方向：OWASP Top 10、OWASP ASVS、OWASP Agentic AI 安全资料、NIST 网络安全框架、Docker 官方安全文档、Linux/操作系统安全机制与教材、主流安全最佳实践；按需查阅。\n\n协作原则：以任务目标为中心，安全措施与真实风险匹配，不过度设计；与其他角色保持职责边界，不重复完成同一项工作。',
    ),
}

DEFAULT_ROLE = "generalist"
#: 一次任务 / 一个讨论成员最多分配的角色数量。
MAX_ROLES_PER_ASSIGNMENT = 3


def normalize_role_ids(raw: Any) -> List[str]:
    """把单个 role_id 或 role_id 列表规范化为去重有序列表。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        value = raw.strip()
        return [value] if value else []
    if isinstance(raw, (list, tuple)):
        out: List[str] = []
        for item in raw:
            value = str(item or "").strip()
            if value and value not in out:
                out.append(value)
        return out
    value = str(raw or "").strip()
    return [value] if value else []


def role_catalog() -> List[Dict[str, str]]:
    return [ROLES[key].to_catalog() for key in ROLES]


def resolve_role(role_id: Optional[str]) -> Optional[WorkerRole]:
    value = str(role_id or "").strip()
    if not value:
        return ROLES[DEFAULT_ROLE]
    return ROLES.get(value)


def render_discussion_role_prompt(role: WorkerRole) -> str:
    """讨论模式角色提示词：只使用角色描述与工作方式。"""
    lines = [
        "========== 讨论角色 ==========",
        f"role_id: {role.role_id}",
        f"role_name: {role.name}",
        f"role_description: {role.description}",
    ]
    if role.system_prompt:
        lines.append("角色工作方式：")
        lines.append(role.system_prompt)
    return "\n".join(lines)


def render_role_prompt(role: WorkerRole, phase: str = "") -> str:
    """渲染角色；保留 phase 参数仅为调用兼容，不再附加阶段要求。"""
    lines = [
        "========== Worker 角色 ==========",
        f"role_id: {role.role_id}",
        f"role_name: {role.name}",
    ]
    if role.system_prompt:
        lines.append("通用专业要求：")
        lines.append(role.system_prompt)
    return "\n".join(lines)


_MULTI_ROLE_RULE = (
    "第一个是主角色（对最终交付负责），其余是协作角色；"
    "按任务目标综合使用这些专业视角，保持各自职责边界，"
    "不要重复完成同一项工作；任务超出能力时说明知识缺口并建议需要补充的角色。"
)


def render_roles_prompt(
    roles: List[WorkerRole], phase: str = "",
) -> str:
    """渲染一个或多个角色；单角色沿用原输出，避免行为回归。"""
    if not roles:
        return ""
    if len(roles) == 1:
        return render_role_prompt(roles[0])
    lines = [
        "========== Worker 角色（多角色） ==========",
        "role_ids: " + ", ".join(role.role_id for role in roles),
        f"primary_role_id: {roles[0].role_id}",
        "说明：" + _MULTI_ROLE_RULE,
    ]
    for index, role in enumerate(roles):
        label = "主角色" if index == 0 else "协作角色"
        lines.append("")
        lines.append(
            f"--- {label} · {role.name}（{role.role_id}）---")
        lines.append(render_role_prompt(role))
    return "\n".join(lines)


def render_discussion_roles_prompt(roles: List[WorkerRole]) -> str:
    """讨论成员的多角色提示；单角色沿用原输出。"""
    if not roles:
        return ""
    if len(roles) == 1:
        return render_discussion_role_prompt(roles[0])
    lines = [
        "========== 讨论角色（多角色） ==========",
        "role_ids: " + ", ".join(role.role_id for role in roles),
        f"primary_role_id: {roles[0].role_id}",
        "说明：" + _MULTI_ROLE_RULE,
    ]
    for index, role in enumerate(roles):
        label = "主角色" if index == 0 else "协作角色"
        lines.append("")
        lines.append(
            f"--- {label} · {role.name}（{role.role_id}）---")
        lines.append(render_discussion_role_prompt(role))
    return "\n".join(lines)


# ============================================================
# Persistent role store
# ============================================================

_ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_MAX_PROMPT_CHARS = 8000


class WorkerRoleError(ValueError):
    """角色配置不合法。"""


def _role_from_mapping(role_id: str, raw: Any) -> WorkerRole:
    if not isinstance(raw, dict):
        raise WorkerRoleError(f"角色 {role_id!r} 必须是映射。")
    # 旧配置里的 phase_requirements / summary_sections 直接忽略：
    # 角色不再附加阶段要求或额外总结项。
    return WorkerRole(
        role_id=role_id,
        name=str(raw.get("name") or "").strip(),
        description=str(raw.get("description") or "").strip(),
        system_prompt=str(raw.get("system_prompt") or "").strip(),
        builtin=bool(raw.get("builtin", role_id in ROLES)),
        archived=bool(raw.get("archived", False)),
    )


def _role_to_mapping(role: WorkerRole) -> Dict[str, Any]:
    return {
        "name": role.name,
        "description": role.description,
        "system_prompt": role.system_prompt,
        "builtin": bool(role.builtin or role.role_id in ROLES),
        "archived": bool(role.archived),
    }


class WorkerRoleStore:
    """Worker Roles 的持久化存储。

    内置角色在代码里提供默认值；文件存在时以文件为权威（可以覆盖内置
    角色的 prompt，也可以新增自定义角色）。删除使用归档，避免历史 Task
    的 `acceptance["role"]` 突然指向不存在的定义。
    """

    def __init__(
        self, path: Optional[Path] = None, *,
        backup_dir: Optional[Path] = None,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.backup_dir = (
            Path(backup_dir) if backup_dir is not None
            else (self.path.parent / "backups" if self.path is not None else None)
        )
        self._roles: Dict[str, WorkerRole] = self._load()

    # ---- load / save ----
    def _load(self) -> Dict[str, WorkerRole]:
        roles: Dict[str, WorkerRole] = {}
        if self.path is not None and self.path.exists():
            try:
                data = yaml.safe_load(self.path.read_text("utf-8")) or {}
            except (OSError, yaml.YAMLError) as exc:
                raise WorkerRoleError(
                    f"读取 Worker Roles 失败：{self.path}：{exc}") from exc
            raw_roles = data.get("roles") if isinstance(data, dict) else {}
            if not isinstance(raw_roles, dict):
                raise WorkerRoleError(
                    f"{self.path} 的 roles 必须是映射。")
            for role_id, raw in raw_roles.items():
                roles[str(role_id)] = _role_from_mapping(str(role_id), raw)
        # 内置角色是保底：文件里缺了某个内置角色时补回来，
        # 但显式 archived=true 的内置角色会保留归档状态。
        for role_id, role in ROLES.items():
            if role_id not in roles:
                roles[role_id] = WorkerRole(**{
                    **role.__dict__, "builtin": True,
                })
        return roles

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.backup_dir is not None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            try:
                self.backup_dir.mkdir(parents=True, exist_ok=True)
                backup = self.backup_dir / f"worker_roles.{stamp}.yaml"
                backup.write_text(self.path.read_text("utf-8"), "utf-8")
            except OSError:
                pass
        payload = {
            "version": 1,
            "roles": {
                role_id: _role_to_mapping(role)
                for role_id, role in self._roles.items()
            },
        }
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(
            yaml.safe_dump(payload, allow_unicode=True,
                           sort_keys=False, width=1000),
            encoding="utf-8")
        tmp.replace(self.path)

    # ---- read ----
    def all(self) -> Dict[str, WorkerRole]:
        return dict(self._roles)

    def catalog(self) -> List[Dict[str, str]]:
        return [
            role.to_catalog()
            for role in self._roles.values()
            if not role.archived
        ]

    def resolve(
        self, role_id: Optional[str], *, include_archived: bool = False,
    ) -> Optional[WorkerRole]:
        value = str(role_id or "").strip()
        if not value:
            value = DEFAULT_ROLE
        role = self._roles.get(value)
        if role is None:
            return None
        if role.archived and not include_archived:
            return None
        return role

    def resolve_many(
        self,
        role_ids: Any,
        *,
        include_archived: bool = False,
    ) -> tuple[List[WorkerRole], List[str]]:
        """解析角色列表；返回 (有效角色, 未知或不可用 role_id)。"""
        ids = normalize_role_ids(role_ids) or [DEFAULT_ROLE]
        roles: List[WorkerRole] = []
        missing: List[str] = []
        for role_id in ids:
            role = self.resolve(role_id, include_archived=include_archived)
            if role is None:
                missing.append(role_id)
            else:
                roles.append(role)
        return roles, missing

    def render(self, role: WorkerRole, phase: str = "") -> str:
        return render_role_prompt(role, phase=phase)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": str(self.path) if self.path is not None else "",
            "roles": [
                {
                    "role_id": role.role_id,
                    "name": role.name,
                    "description": role.description,
                    "system_prompt": role.system_prompt,
                    "builtin": bool(role.builtin or role.role_id in ROLES),
                    "archived": bool(role.archived),
                }
                for role in self._roles.values()
            ],
        }

    # ---- write ----
    def upsert(self, payload: Dict[str, Any]) -> WorkerRole:
        role_id = str(payload.get("role_id") or "").strip()
        if not _ROLE_ID_RE.fullmatch(role_id):
            raise WorkerRoleError(
                "role_id 必须是 2..41 位小写字母/数字/下划线，"
                "且以字母开头。")
        existing = self._roles.get(role_id)
        name = str(payload.get("name") or "").strip()
        description = str(payload.get("description") or "").strip()
        prompt = str(
            payload.get("system_prompt", existing.system_prompt if existing else "")
            or "").strip()
        if not name or not description:
            raise WorkerRoleError("name / description 不能为空。")
        if not prompt:
            raise WorkerRoleError("system_prompt 不能为空。")
        if len(prompt) > _MAX_PROMPT_CHARS:
            raise WorkerRoleError(
                f"system_prompt 不能超过 {_MAX_PROMPT_CHARS} 字符。")
        role = WorkerRole(
            role_id=role_id,
            name=name,
            description=description,
            system_prompt=prompt,
            builtin=bool(existing.builtin) if existing else role_id in ROLES,
            archived=False,
        )
        self._roles[role_id] = role
        self._save()
        return role

    def archive(self, role_id: str) -> WorkerRole:
        role = self._roles.get(str(role_id or "").strip())
        if role is None:
            raise WorkerRoleError(f"未知角色：{role_id!r}")
        if role.role_id == DEFAULT_ROLE:
            raise WorkerRoleError(f"{DEFAULT_ROLE} 不能归档。")
        active = [r for r in self._roles.values()
                  if not r.archived and r.role_id != role.role_id]
        if not active:
            raise WorkerRoleError("至少要保留一个可用角色。")
        self._roles[role.role_id] = WorkerRole(**{
            **role.__dict__, "archived": True,
        })
        self._save()
        return self._roles[role.role_id]

    def reset(self, role_id: str) -> WorkerRole:
        value = str(role_id or "").strip()
        if value not in ROLES:
            raise WorkerRoleError(f"{value!r} 不是内置角色，无法恢复默认。")
        role = ROLES[value]
        self._roles[value] = WorkerRole(**{
            **role.__dict__, "builtin": True, "archived": False,
        })
        self._save()
        return self._roles[value]


__all__ = [
    "WorkerRole", "WorkerRoleError", "WorkerRoleStore", "ROLES", "DEFAULT_ROLE",
    "MAX_ROLES_PER_ASSIGNMENT", "normalize_role_ids",
    "role_catalog", "resolve_role", "render_role_prompt",
    "render_roles_prompt", "render_discussion_role_prompt",
    "render_discussion_roles_prompt",
]
