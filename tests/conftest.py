"""
pytest 共享配置
============================================================

这个文件做两件关键的事：

1. 让测试能 import 到项目里的模块（core / agents / storage ...）
2. 提供一个干净的「内存数据库 + Economy」测试夹具

为什么用内存数据库？
    测试跑完不留痕迹，不会污染 data/economy.db。
    而且每次都是全新环境，不会出现「测试通过是因为上次的数据还在」
    这种假绿。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# ------------------------------------------------------------
# 把项目根加进 import 路径
# ------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import Config, load_global_config  # noqa: E402
from core.economy import Economy                     # noqa: E402
from core.ledger import Ledger                       # noqa: E402
from storage.database import create_memory_database  # noqa: E402


# ============================================================
# 与用户本机的 .env 隔离（自动应用）
# ============================================================
# 【为什么需要这个】
#
#     项目会在 load_global_config() 时读取 .env 并写入 os.environ。
#     这在运行时是想要的行为 —— 但在测试里是个陷阱：
#
#         你本机 .env 里写了 DEEPSEEK_MODEL=某个值，
#         于是「环境变量覆盖配置」这条规则被激活，
#         某些断言「配置值应该生效」的测试就会莫名其妙地失败。
#
#     更糟的是它【时快时慢】：.env 存在就失败，删掉就通过。
#     这种依赖用户本机状态的测试是假信号 ——
#     它测的不是代码对不对，而是你的 .env 长什么样。
#
# 【怎么隔离】
#
#     1. 把 core.config.ENV_FILE 指到一个不存在的路径
#        → load_env_file() 什么都不做
#     2. 清掉已经进入进程环境的相关变量
#
#     real_api 测试例外 —— 它们【就是要】用你的真实 .env。
PROVIDER_ENV_VARS = (
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "DOUBAO_API_KEY",
    "DOUBAO_BASE_URL",
    "DOUBAO_MODEL",
    "GROK_API_KEY",
    "GROK_BASE_URL",
    "GROK_MODEL",
    "AI_ECONOMY_DB_PATH",
    "AI_ECONOMY_LOG_LEVEL",
)


@pytest.fixture(scope="session", autouse=True)
def isolate_agent_filesystem(tmp_path_factory):
    """测试把 Agent 私有目录指向临时目录，禁止污染仓库 agents/。

    必须是 session 级：module 级夹具（如 disp）可能早于函数级 autouse 夹具
    构建 Runtime；session 级可以保证任何模块/函数夹具创建 Agent 时都隔离。
    """
    import core.paths as paths

    original = paths.AGENTS_DIR
    root = tmp_path_factory.mktemp("agents")
    paths.AGENTS_DIR = root
    try:
        yield root
    finally:
        paths.AGENTS_DIR = original


@pytest.fixture(autouse=True)
def isolate_from_user_dotenv(request, monkeypatch):
    """
    让单元测试不读用户本机的 .env。

    只对 real_api 测试放行 —— 那些测试的目的就是验证真实 API。
    """
    if request.node.get_closest_marker("real_api"):
        return

    # 指向一个不可能存在的文件，于是 load_env_file() 直接返回
    monkeypatch.setattr(
        "core.config.ENV_FILE",
        Path("/nonexistent/dsh-tests-have-no-dotenv"),
    )

    for name in PROVIDER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


# ============================================================
# 基础夹具
# ============================================================
# ============================================================
# 🔒 测试基线 ≠ 本地实验配置
# ============================================================
#
# 【为什么需要这个】
#
#   开发者本机会为了真实实验改**配置里 Agent 用哪个 provider**
#   （现在是 `config/config.yaml` 的 `agents.<id>.brain.model`；
#     重构前是 `agents/*/config.yaml` —— 那个文件已经删了），
#   也可能在 main.py 里把 Agent 加到 3 个。
#
#   而**仓库测试基线**假设的是：provider = mock，2 个 Agent。
#
#   两者混在一起就会出现「28 failed 但其实没有回归」的假象 ——
#   测试读到的是**某台机器的本地配置**，不是仓库的确定状态。
#
#   ⚠️ 更糟的情况：配置指向真实 provider 且本机有 key 时，
#      测试会**真的调用付费 API**（旧注释记过「实测烧掉 259 tokens」）。
#
# 【做法：让测试看到一个确定的配置】
#
#   不修改生产配置，也不改测试断言 ——
#   而是在测试进程里把两个**来源**钉死：
#
#       ① Agent 数量           → 老规矩的 2 个
#       ② Agent 的 brain 配置  → mock（并清掉 credential）
#
#   于是：
#       本地实验配置  仍然可用（真实运行时照读不误）
#       pytest        永远跑在 mock + 2 Agent 上
#
#   ⚠️ 生产代码一行没改 —— 这只在 pytest 进程里生效。
@pytest.fixture(autouse=True)
def isolate_from_local_agent_config(request, monkeypatch):
    """
    把「仓库测试基线」和「开发者本地的实验配置」隔开。

    只对 real_api 测试放行 —— 那些测试本来就要用真实配置。
    """
    if request.node.get_closest_marker("real_api"):
        return

    import core.economy as economy_module
    import main as main_module
    from core.config import AgentConfig

    # ① Agent 数量固定 —— 本地可能已经加到 3 个以上
    monkeypatch.setattr(main_module, "DEFAULT_AGENTS",
                        ["agent_a", "agent_b"])
    monkeypatch.setattr(
        main_module, "_runtime_agent_ids",
        lambda resolved: ["agent_a", "agent_b"])

    # ② Agent 的大脑固定为 mock
    real_load = economy_module.load_agent_config

    def deterministic_load(agent_id, global_config=None,
                           agent_config_path=None):
        # 🔒 这个 seam **在 Configuration System Refactor 之后仍然有效**，
        #    而且**一行都不用改** —— 因为：
        #
        #      `load_agent_config` 保留了名字、签名与返回类型
        #      （仍然是 `AgentConfig`）；它现在从 canonical
        #      `config/config.yaml :: agents.<id>` 投影出 Agent 形状的
        #      dict，其中 `brain.provider` / `brain.model` /
        #      `brain.credential` 都已经被**解析成具体值**。
        #
        #    所以下面这几行覆盖的仍然是「最终生效的那一层」，
        #    而不是某个中间表示。
        cfg = real_load(agent_id, global_config, agent_config_path)
        data = cfg.to_dict()

        brain = dict(data.get("brain") or {})
        brain["provider"] = "mock"
        brain["model"] = ""
        # 本地可能配了 credential（真实 API Key）—— 测试里不该碰
        brain.pop("credential", None)
        brain.pop("credential_ref", None)
        brain["fallback_provider"] = ""
        data["brain"] = brain

        return AgentConfig(data, source=cfg.source)

    monkeypatch.setattr(economy_module, "load_agent_config",
                        deterministic_load)


@pytest.fixture
def db():
    """一个干净的、只在内存里的数据库，建好所有表。"""
    database = create_memory_database()
    yield database
    database.close()


@pytest.fixture
def config() -> Config:
    """真实读取 config/config.yaml（但不受用户 .env 影响）。"""
    return load_global_config()


@pytest.fixture
def ledger(db) -> Ledger:
    """一个绑定在内存数据库上的空账本。"""
    return Ledger(db=db, currency="AIC", amount_precision=4)


@pytest.fixture
def economy(config) -> Economy:
    """
    一个绑定在内存数据库上的 Economy。

    注意这里不复用 db 夹具 —— 因为 Economy 需要自己初始化数据库。
    """
    database = create_memory_database()
    eco = Economy(db=database, config=config)
    yield eco
    eco.close()


# ============================================================
# 测试里使用的固定初始余额
# ============================================================
# 【为什么要单独定一个常量，而不是直接读 config/config.yaml？】
#
# 因为配置是【用户随时可以改的运行参数】。
# 如果测试断言依赖配置文件里的数字，那么你只要把 initial_balance
# 从 100 改成 200 做实验，就会有一堆测试变红 ——
# 但代码其实完全没坏。那种「假警报」会让人不敢动配置，
# 也分不清「我真的改坏了」和「我只是调了个参数」。
#
# 所以测试自己指定明确的初始余额，与用户配置解耦。
# 至于「配置到底有没有生效」，由专门的测试
# （test_config_controls_initial_balance）单独验证。
TEST_INITIAL_BALANCE = 100.0


@pytest.fixture
def funded_agents(economy):
    """
    创建两个各带 TEST_INITIAL_BALANCE (100) AIC 的 Agent。

    返回 (economy, agent_a, agent_b)。
    这是测试经济行为最常用的起点。

    注意 initial_balance 是显式传进去的，不依赖 config/config.yaml。
    """
    agent_a = economy.create_agent(
        "agent_a", initial_balance=TEST_INITIAL_BALANCE
    )
    agent_b = economy.create_agent(
        "agent_b", initial_balance=TEST_INITIAL_BALANCE
    )
    return economy, agent_a, agent_b


@pytest.fixture
def configured_initial_balance() -> float:
    """
    从【真实配置】里读出 Agent A 的初始余额。

    给那些必须跑真实配置的测试用（比如启动 main.py 的子进程测试），
    这样它们就不需要把数字硬编码进断言。
    """
    from core.config import load_agent_config

    return load_agent_config("agent_a").initial_balance


# ============================================================
# Step 3：通信层夹具
# ============================================================
# 【为什么需要 run_async】
#
#     通信层是 async 的（因为未来的网络传输天然是异步的），
#     但整个项目其余部分是同步的，测试也是同步写的。
#
#     为了不引入 pytest-asyncio 这个额外依赖，
#     这里提供一个「把协程跑完」的小工具：
#
#         def test_something(run_async):
#             async def scenario():
#                 ...
#                 return value
#             result = run_async(scenario())
#             assert result == ...
#
#     为什么每个测试只跑一次 asyncio.run？
#         因为每次 asyncio.run 都会新建一个事件循环。
#         如果同一个队列横跨两个循环使用，
#         内部的等待者（future）就会绑到已关闭的循环上，
#         报出很难懂的错。一次跑完就没这个问题。
@pytest.fixture
def run_async():
    """把 async 协程跑到底，返回结果。"""
    import asyncio

    def _run(coro):
        return asyncio.run(coro)

    return _run


@pytest.fixture
def transport():
    """一个空的本地传输层。"""
    from communication import LocalTransport

    return LocalTransport()


@pytest.fixture
def comm_manager(transport):
    """一个绑定了空传输层的通信管理器。"""
    from communication import CommunicationManager

    return CommunicationManager(transport)


@pytest.fixture
def fake_agents():
    """
    两个鸭子类型的假 Agent（不碰数据库，跑得快）。

    真实 Agent 的集成测试在 tests/test_communication.py 里。
    """
    from tests.communication_helpers import FakeAgent

    return FakeAgent("agent_a", "Agent A"), FakeAgent("agent_b", "Agent B")
