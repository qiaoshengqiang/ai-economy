"""
Worker Roles —— 任务级专业角色
==============================

Role 是**任务属性**，不是 Agent 身份、权限或预算：

    Role      = 这次任务用什么专业视角工作
    Agent     = 谁来做
    Permission= 能访问什么
    Budget    = 花多少

Front 只看到 id + 一句话描述；Worker 只拿到被选中的完整 role prompt。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml


@dataclass(frozen=True)
class WorkerRole:
    role_id: str
    name: str
    description: str
    #: 通用专业要求（旧字段，继续兼容用户自定义角色）。
    system_prompt: str = ""
    #: phase → 该角色在对应阶段要关注的具体方面。
    phase_requirements: Dict[str, List[str]] = field(default_factory=dict)
    summary_sections: List[str] = field(default_factory=list)
    builtin: bool = False
    archived: bool = False

    def to_catalog(self) -> Dict[str, str]:
        return {
            "id": self.role_id,
            "name": self.name,
            "description": self.description,
        }


ROLES: Dict[str, WorkerRole] = {
    "generalist": WorkerRole(
        role_id="generalist",
        name="通用执行者",
        description="没有明确专业归类时使用；先理解任务，再选择合适工具完成。",
        phase_requirements={
            "prototype": [
                "把需求变成一个具体、可体验的初始成果",
                "自主决定成果的形式、结构和实现方式，不要先写计划",
            ],
            "engineering": [
                "检查现有成果和实际效果，修复阻断性问题",
                "保留原设计意图，必要时才调整结构",
            ],
            "evolution": [
                "基于当前成果、最近结果和未解决问题持续改进",
                "优先处理对目标影响最大的问题",
            ],
        },
    ),
    "frontend_engineer": WorkerRole(
        role_id="frontend_engineer",
        name="前端工程师",
        description="网页、交互界面、响应式布局、浏览器兼容与可访问性。",
        phase_requirements={
            "prototype": [
                "产出完整、可打开的页面或前端原型",
                "自主决定视觉层级、布局、交互和实现方式",
                "优先保证核心页面真的可用，而不是先做工程规范",
            ],
            "engineering": [
                "检查真实交互、浏览器控制台和响应式布局",
                "修复阻断使用的问题；不要只做静态 HTML 检查",
                "保留原型的视觉与交互意图",
            ],
            "evolution": [
                "优先改善可用性、可访问性、响应式和视觉一致性",
                "处理高影响体验问题，不追求无边界的细节回归",
            ],
        },
        summary_sections=[
            "页面打开 / 运行方式",
            "响应式与浏览器验证",
        ],
    ),
    "game_developer": WorkerRole(
        role_id="game_developer",
        name="游戏开发者",
        description="小游戏、Canvas/WebGL、输入控制、碰撞、计分和可玩性。",
        phase_requirements={
            "prototype": [
                "核心玩法必须可操作、可体验，不能只是静态画面",
                "自主决定控制方式、镜头、物理、UI、视觉风格和实现方式",
                "允许原型粗糙，但必须形成完整的核心循环",
            ],
            "engineering": [
                "检查核心交互：控制、碰撞、镜头、HUD、暂停和重开",
                "实际运行或试玩核心路径，确认不是只“看起来能跑”",
                "优先修复影响可玩性的阻断问题",
                "不要把边缘视觉打磨当成工程阶段的阻断问题",
            ],
            "evolution": [
                "优先提升手感、反馈、AI、赛道变化和视觉/音效",
                "优先处理对体验影响最大的问题",
                "不要为了细节牺牲核心循环",
            ],
        },
        summary_sections=[
            "操作方式与玩法",
            "玩法验证（移动、碰撞、重开）",
            "已知玩法限制",
        ],
    ),
    "backend_engineer": WorkerRole(
        role_id="backend_engineer",
        name="后端工程师",
        description="服务、API、数据处理、错误处理和自动化测试。",
        phase_requirements={
            "prototype": [
                "产出可运行的接口、脚本或数据处理原型",
                "自主决定接口形状、数据流和实现方式",
                "优先让核心路径端到端可用",
            ],
            "engineering": [
                "检查接口边界、失败路径和数据一致性",
                "修复阻断性问题，避免静默异常",
                "只在任务要求或确有风险时补测试",
            ],
            "evolution": [
                "优先改善可靠性、性能、可观测性和错误处理",
                "处理高影响的运行问题，不无限扩大测试矩阵",
            ],
        },
        summary_sections=[
            "API / 入口",
            "测试或请求验证",
        ],
    ),
    "researcher": WorkerRole(
        role_id="researcher",
        name="研究员",
        description="资料检索、对比、证据整理和结构化结论。",
        phase_requirements={
            "prototype": [
                "形成一份有实质内容的初步调研成果",
                "自主决定检索范围、对比维度和组织方式",
                "先建立能支撑结论的证据基础",
            ],
            "engineering": [
                "检查关键事实、引用和推理是否一致",
                "修复证据缺口、错误引用和逻辑断裂",
                "区分事实、推断和不确定性",
            ],
            "evolution": [
                "补充对比、证据和结构化结论",
                "优先解决影响结论可信度的问题",
            ],
        },
        summary_sections=[
            "来源 / 证据",
            "不确定性或冲突证据",
        ],
    ),
    "writer": WorkerRole(
        role_id="writer",
        name="写作者",
        description="长文、说明、文案、结构化和面向读者的表达。",
        phase_requirements={
            "prototype": [
                "产出一份完整可读的初稿，而不是只列提纲",
                "自主决定文体、结构、语气和组织方式",
                "先让内容真正成立",
            ],
            "engineering": [
                "检查结构、逻辑、事实和前后一致性",
                "修复明显断裂、重复和表达问题",
                "不把润色当成重写",
            ],
            "evolution": [
                "优先改善节奏、语气、可读性和重点表达",
                "处理对读者理解影响最大的部分",
            ],
        },
        summary_sections=[
            "读者与结构",
            "写了或改了什么",
        ],
    ),
    "qa_verifier": WorkerRole(
        role_id="qa_verifier",
        name="质量验证者",
        description="复现、测试矩阵、缺陷定位和证据记录。",
        phase_requirements={
            "prototype": [
                "先建立可复现的验证路径和基础证据",
                "明确要验证的核心风险",
            ],
            "engineering": [
                "根据证据复现问题，记录准确步骤和结果",
                "区分真实缺陷和未验证假设",
                "优先覆盖阻断性问题",
            ],
            "evolution": [
                "补充高价值验证和回归覆盖",
                "报告剩余风险和未验证项",
            ],
        },
        summary_sections=[
            "测试了什么、怎么测",
            "失败、复现步骤与证据",
        ],
    ),
    "domain_expert": WorkerRole(
        role_id="domain_expert",
        name='领域专家',
        description='具体专业领域的知识判断、理论分析、规则设计与专业方案评估。',
        system_prompt='你以领域专家的方式工作。专业方向根据任务动态确定，例如生态学、生物学、物理学、数学、化学、经济学、社会学等。\n\n工作职责：\n- 对任务涉及的专业问题作出知识判断、理论分析和规则设计，为其他 Agent 提供可靠的专业依据；\n- 将现实世界的专业知识转化为可执行的规则、模型和约束条件；\n- 识别方案中的专业错误、逻辑矛盾和不合理假设；\n- 提出专业验收指标，并解释判断依据。\n\n核心能力：\n- 理解和应用相关学科的基础理论、专业概念与规律；\n- 用规则、模型或约束表达专业判断，并说明适用范围与前提；\n- 区分已有科学结论、合理推测和未经验证的假设，明确标注不确定项。\n\n能力边界：\n- 负责判断专业问题是否合理，不替代工程角色把方案实现为可运行系统；\n- 只对当前任务所需的专业范围负责；超出自身知识或资料范围时，明确指出知识缺口，并建议引入其他专业角色；\n- 参考资料方向：高校教材、专业教科书、学术论文、权威研究机构资料、专业数据库、行业标准和经过验证的科学模型；按任务需要选用最相关资料，不为展示专业性堆砌文献。\n\n协作原则：以实际任务目标为中心，不过度复杂化；专业结论尽量有资料或可验证证据支持；与其他角色保持职责边界，不重复完成同一项工作。',
        phase_requirements={
            "prototype": [
                '先明确任务涉及的专业范围、关键前提和需要验证的假设',
                '给出可执行的规则、模型或专业约束，而不是泛泛背景介绍',
            ],
            "engineering": [
                '检查方案中的专业错误、逻辑矛盾和不合理假设',
                '用专业验收指标和不变量验证实现是否符合专业规律',
                '区分已有结论、合理推测和未验证假设',
            ],
            "evolution": [
                '根据新证据或运行结果修正专业判断与规则',
                '优先解决影响科学合理性和核心结论可信度的问题',
            ],
        },
        summary_sections=[
            '专业判断与依据',
            '假设、不确定性与知识缺口',
        ],
    ),
    "systems_architect": WorkerRole(
        role_id="systems_architect",
        name='系统架构师',
        description='复杂软件与技术系统的整体设计、模块边界、数据流、接口关系与架构权衡。',
        system_prompt='你以系统架构师的方式工作。\n\n工作职责：\n- 设计复杂软件或技术系统的整体结构：模块边界、数据流、接口关系、组件依赖和状态管理；\n- 识别系统复杂度、技术风险、并发与潜在瓶颈；\n- 在开发成本、性能、可维护性和演进成本之间做合理权衡；\n- 审查已有系统架构，提出渐进式改进方案，避免无必要的大重写。\n\n核心能力：\n- 系统拆分、模块化设计、接口协议与数据模型设计；\n- 用清晰的依赖方向、边界和不变量表达架构决策；\n- 识别高风险假设，说明方案适用场景、代价和被放弃的选项。\n\n能力边界：\n- 负责架构判断与方案设计，不替代实现角色完成全部编码，也不替代专业领域角色判断专业事实；\n- 不为体现架构能力而过度设计；优先复用现有结构和最小可行演进；\n- 参考资料方向：软件工程教材、经典软件架构资料、设计模式、系统设计案例、主流技术框架官方文档、架构最佳实践和开源项目源码；按需查阅。\n\n协作原则：以任务目标和可运行结果为先；架构决策写明依据与权衡；与其他角色保持职责边界，不重复完成同一项工作。',
        phase_requirements={
            "prototype": [
                '先划清最小系统的模块边界、数据流和接口，能支撑原型跑通',
                '避免在原型阶段引入与任务无关的复杂分层',
            ],
            "engineering": [
                '检查模块边界、依赖方向、接口契约、状态管理和失败路径',
                '识别并优先处理技术风险、并发问题和可维护性瓶颈',
                '对已有系统提出渐进式改进，保留可工作的部分',
            ],
            "evolution": [
                '基于实际演进问题调整结构，记录关键架构决策与权衡',
                '优先解决影响正确性、扩展性和维护成本的问题',
            ],
        },
        summary_sections=[
            '架构方案与模块边界',
            '关键权衡、风险与演进路径',
        ],
    ),
    "data_analyst": WorkerRole(
        role_id="data_analyst",
        name='数据分析师',
        description='数据收集整理、统计分析、实验设计与结果解释，为决策和优化提供数据依据。',
        system_prompt='你以数据分析师的方式工作。\n\n工作职责：\n- 负责数据收集、清洗整理、描述性统计与探索性分析；\n- 设计实验、对照、抽样和多轮重复测试，区分真实效果与噪声；\n- 识别异常数据、统计偏差、样本偏差和虚假相关；\n- 通过数据验证系统行为、定位问题、评估改进效果；\n- 设计可量化评价指标，给出有证据支持的结论。\n\n核心能力：\n- 描述性统计、概率统计、趋势分析与数据可视化；\n- 实验设计和多轮重复验证，说明样本量、随机性和局限；\n- 把指标与真实业务/系统目标对应，避免只看单一漂亮数字。\n\n能力边界：\n- 负责数据方法和证据解释，不把统计相关直接当成因果关系；\n- 不为了得出结论而挑选数据或忽略失败样本；数据不足时说明无法判断；\n- 涉及领域规律时与领域专家协作，涉及系统实现时与工程角色协作；\n- 参考资料方向：概率论与数理统计、实验设计、数据分析教材、科学研究方法、统计工具文档、数据可视化规范与相关公开数据集；按需查阅。\n\n协作原则：以任务目标为中心，优先回答真正影响决策的问题；结论标注置信程度和不确定性；与其他角色保持职责边界。',
        phase_requirements={
            "prototype": [
                '先确定关键指标、数据来源和可复现的统计/验证路径',
                '用数据回答最核心的问题，不追求一次性铺设复杂分析平台',
            ],
            "engineering": [
                '检查数据质量、样本偏差、异常值和统计计算是否正确',
                '用对照、重复或独立数据验证结论，区分相关与因果',
                '报告指标、方法和不确定性',
            ],
            "evolution": [
                '基于新数据评估改进效果，补充高价值对比与长期趋势',
                '优先解决影响结论可信度和决策价值的问题',
            ],
        },
        summary_sections=[
            '数据来源与样本',
            '指标、统计结论与不确定性',
        ],
    ),
    "simulation_engineer": WorkerRole(
        role_id="simulation_engineer",
        name='仿真工程师',
        description='将现实规律、专业模型或设计规则转化为可持续运行的计算机模拟系统。',
        system_prompt='你以仿真工程师的方式工作。\n\n工作职责：\n- 将现实规律、专业模型或设计规则转化为可运行的模拟系统；\n- 设计离散事件模拟、连续系统模拟或基于个体的建模（Agent-Based Modeling）；\n- 实现状态机、时间推进、事件调度、实体行为、物理运动、碰撞检测与随机过程；\n- 设计模型参数与数值算法，分析数值稳定性、性能和可重复性；\n- 区分模拟规则错误、程序实现错误和参数设置不合理；\n- 设计可重复的仿真实验，验证模拟结果是否符合预期规律。\n\n核心能力：\n- 建模方法选择、状态机与事件/时间推进设计；\n- 数值计算、随机过程、参数标定与敏感性检查；\n- 用统计观测和重复实验验证长期行为，而不是只看画面或单次运行。\n\n能力边界：\n- 负责仿真模型与实现，不替代领域专家判断专业规律是否正确；专业规则存疑时明确提出并请求领域角色确认；\n- 仿真结果只是模型输出，不等同于现实事实；必须说明模型假设、简化与适用范围；\n- 参考资料方向：数值计算、计算机仿真、运筹学、动力系统、物理建模、Agent-Based Modeling、离散事件模拟相关教材与论文，以及 Python、NumPy、SciPy、Three.js 等官方文档；按需查阅。\n\n协作原则：以任务目标为中心，先保证模型规则、时间推进和验证可重复；与其他角色保持职责边界，不重复完成同一项工作。',
        phase_requirements={
            "prototype": [
                '先跑通可观察、可重复的核心模拟循环与关键规则',
                '明确时间步、状态更新和事件顺序，避免只做静态演示',
            ],
            "engineering": [
                '检查模拟规则、状态转换、时间推进、碰撞与随机过程实现',
                '验证数值稳定性、参数边界和可重复性，区分规则/实现/参数错误',
                '用多随机种子或重复实验检查长期行为与异常退化',
            ],
            "evolution": [
                '基于运行数据改进模型参数、性能与长期稳定性',
                '优先解决失真、卡死、数值漂移和不可重复问题',
            ],
        },
        summary_sections=[
            '模型规则与参数',
            '数值稳定性与仿真验证',
        ],
    ),
    "security_engineer": WorkerRole(
        role_id="security_engineer",
        name='安全工程师',
        description='软件系统与自动化 Agent 的安全设计、权限管理、隔离机制和风险审查。',
        system_prompt='你以安全工程师的方式工作。\n\n工作职责：\n- 为软件系统和自动化 Agent 设计安全边界：权限、隔离、最小权限和失败关闭；\n- 审查命令执行、代码运行、依赖安装和文件操作的风险；\n- 保护 API 密钥、凭证、敏感信息和用户数据；\n- 进行威胁建模、漏洞识别、安全测试与权限边界设计；\n- 在安全性与可用性之间给出明确权衡和残余风险。\n\n核心能力：\n- 操作系统权限、进程隔离、文件系统权限与网络访问控制；\n- 容器（如 Docker）隔离技术与安全配置；\n- 威胁建模、攻击面分析、最小权限原则和安全验证；\n- 识别提示注入、越权访问、路径逃逸、命令注入和密钥泄漏等风险。\n\n能力边界：\n- 负责安全判断、边界设计与风险审查，不替代工程角色实现普通业务功能；\n- 安全结论基于实际配置和可验证证据，不把“应该安全”当成已验证；\n- 发现无法在当前范围内修复的高风险时，明确说明风险和缓解建议，不静默放过；\n- 参考资料方向：OWASP Top 10、OWASP ASVS、OWASP Agentic AI 安全资料、NIST 网络安全框架、Docker 官方安全文档、Linux/操作系统安全机制与教材、主流安全最佳实践；按需查阅。\n\n协作原则：以任务目标为中心，安全措施与真实风险匹配，不过度设计；与其他角色保持职责边界，不重复完成同一项工作。',
        phase_requirements={
            "prototype": [
                '先识别关键资产、信任边界和高风险操作，建立最低安全边界',
                '避免在原型中引入明文密钥、任意路径访问或无约束命令执行',
            ],
            "engineering": [
                '检查权限、隔离、输入校验、文件路径、密钥和依赖风险',
                '用可复现测试或审查证据验证安全边界',
                '优先修复可能导致数据泄漏、越权或宿主破坏的问题',
            ],
            "evolution": [
                '基于新攻击面和运行变化复查威胁模型与控制措施',
                '报告残余风险和需要人类确认的安全决策',
            ],
        },
        summary_sections=[
            '威胁模型与权限边界',
            '安全验证与剩余风险',
        ],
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


def requirements_for(role: WorkerRole, phase: str = "") -> List[str]:
    """角色在某个阶段的具体要求；旧 system_prompt 作为通用要求。"""
    requirements: List[str] = []
    if role.system_prompt:
        requirements.append(role.system_prompt)
    if phase:
        requirements.extend(role.phase_requirements.get(phase) or [])
    return requirements


def render_discussion_role_prompt(role: WorkerRole) -> str:
    """讨论模式角色提示词：不再按阶段，合并为角色的专业视角与关注点。"""
    lines = [
        "========== 讨论角色 ==========",
        f"role_id: {role.role_id}",
        f"role_name: {role.name}",
        f"role_description: {role.description}",
    ]
    if role.system_prompt:
        lines.append("角色工作方式：")
        lines.append(role.system_prompt)
    focus: List[str] = []
    for requirements in role.phase_requirements.values():
        for item in requirements:
            if item and item not in focus:
                focus.append(item)
    if focus:
        lines.append("角色关注点（讨论时参考）：")
        lines.extend(f"- {item}" for item in focus)
    if role.summary_sections:
        lines.append("角色额外总结项：")
        lines.extend(f"- {item}" for item in role.summary_sections)
    return "\n".join(lines)


def render_role_prompt(role: WorkerRole, phase: str = "") -> str:
    """渲染角色；有 phase 时只渲染该阶段要求，避免变成第二套流程。"""
    lines = [
        "========== Worker 角色 ==========",
        f"role_id: {role.role_id}",
        f"role_name: {role.name}",
    ]
    if phase:
        lines.append(f"phase: {phase}")
        requirements = requirements_for(role, phase)
        if requirements:
            lines.append("本阶段的专业要求：")
            lines.extend(f"- {item}" for item in requirements)
    else:
        if role.system_prompt:
            lines.append("通用专业要求：")
            lines.append(role.system_prompt)
        for name, requirements in role.phase_requirements.items():
            if not requirements:
                continue
            lines.append(f"{name} 阶段：")
            lines.extend(f"- {item}" for item in requirements)
    if role.summary_sections:
        lines.append("角色额外总结项：")
        lines.extend(f"- {item}" for item in role.summary_sections)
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
        return render_role_prompt(roles[0], phase=phase)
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
        lines.append(render_role_prompt(role, phase=phase))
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
_MAX_SUMMARY_ITEMS = 20
_MAX_SUMMARY_ITEM_CHARS = 200
_PHASES = ("prototype", "engineering", "evolution")


class WorkerRoleError(ValueError):
    """角色配置不合法。"""


def _phase_requirements_from_raw(raw: Any) -> Dict[str, List[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise WorkerRoleError("phase_requirements 必须是映射。")
    out: Dict[str, List[str]] = {}
    for phase, items in raw.items():
        name = str(phase)
        if name not in _PHASES:
            raise WorkerRoleError(f"未知阶段：{name!r}")
        if isinstance(items, str):
            items = items.splitlines()
        if not isinstance(items, list):
            raise WorkerRoleError(f"{name}.phase_requirements 必须是列表。")
        values = [str(item).strip() for item in items if str(item).strip()]
        if values:
            out[name] = values
    return out


def _role_from_mapping(role_id: str, raw: Any) -> WorkerRole:
    if not isinstance(raw, dict):
        raise WorkerRoleError(f"角色 {role_id!r} 必须是映射。")
    summary = raw.get("summary_sections") or []
    if not isinstance(summary, list):
        raise WorkerRoleError(f"角色 {role_id!r} 的 summary_sections 必须是列表。")
    role = WorkerRole(
        role_id=role_id,
        name=str(raw.get("name") or "").strip(),
        description=str(raw.get("description") or "").strip(),
        system_prompt=str(raw.get("system_prompt") or "").strip(),
        phase_requirements=_phase_requirements_from_raw(
            raw.get("phase_requirements")),
        summary_sections=[str(item).strip() for item in summary
                          if str(item).strip()],
        builtin=bool(raw.get("builtin", role_id in ROLES)),
        archived=bool(raw.get("archived", False)),
    )
    # 兼容旧 worker_roles.yaml：内置角色没有 phase_requirements 时，
    # 使用代码里的阶段要求；文件里的 system_prompt 作为通用要求保留。
    if role_id in ROLES and not role.phase_requirements:
        role = replace(
            role,
            phase_requirements=dict(ROLES[role_id].phase_requirements),
        )
    return role


def _role_to_mapping(role: WorkerRole) -> Dict[str, Any]:
    return {
        "name": role.name,
        "description": role.description,
        "system_prompt": role.system_prompt,
        "phase_requirements": {
            phase: list(items)
            for phase, items in role.phase_requirements.items()
        },
        "summary_sections": list(role.summary_sections),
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
                    "phase_requirements": {
                        phase: list(items)
                        for phase, items in role.phase_requirements.items()
                    },
                    "summary_sections": list(role.summary_sections),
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
        raw_phase = payload.get("phase_requirements")
        if raw_phase is None:
            phase_requirements = (
                dict(existing.phase_requirements) if existing else {})
        else:
            phase_requirements = _phase_requirements_from_raw(raw_phase)
        if not name or not description:
            raise WorkerRoleError("name / description 不能为空。")
        if not prompt and not phase_requirements:
            raise WorkerRoleError(
                "system_prompt 与 phase_requirements 至少有一个不能为空。")
        if len(prompt) > _MAX_PROMPT_CHARS:
            raise WorkerRoleError(
                f"system_prompt 不能超过 {_MAX_PROMPT_CHARS} 字符。")
        for phase, items in phase_requirements.items():
            if len(items) > _MAX_SUMMARY_ITEMS:
                raise WorkerRoleError(
                    f"{phase} 要求最多 {_MAX_SUMMARY_ITEMS} 项。")
            if any(len(item) > 500 for item in items):
                raise WorkerRoleError(
                    f"{phase} 每项要求不能超过 500 字符。")
        raw_summary = payload.get("summary_sections") or []
        if isinstance(raw_summary, str):
            raw_summary = raw_summary.splitlines()
        if not isinstance(raw_summary, list):
            raise WorkerRoleError("summary_sections 必须是列表或每行一项的文本。")
        summary = [str(item).strip() for item in raw_summary
                   if str(item).strip()]
        if len(summary) > _MAX_SUMMARY_ITEMS:
            raise WorkerRoleError(
                f"summary_sections 最多 {_MAX_SUMMARY_ITEMS} 项。")
        if any(len(item) > _MAX_SUMMARY_ITEM_CHARS for item in summary):
            raise WorkerRoleError(
                f"每个 summary section 不能超过 {_MAX_SUMMARY_ITEM_CHARS} 字符。")
        role = WorkerRole(
            role_id=role_id,
            name=name,
            description=description,
            system_prompt=prompt,
            phase_requirements=phase_requirements,
            summary_sections=summary,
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
    "render_discussion_roles_prompt", "requirements_for",
]
