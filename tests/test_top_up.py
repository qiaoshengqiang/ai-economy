"""人类 / 系统给已有 Agent 充值 AIC 的受控入口。"""

from __future__ import annotations

import pytest

from core.economy import AgentNotFoundError, EconomyError
from core.ledger import TX_TOP_UP


def test_top_up_credits_ledger_and_balance(funded_agents):
    economy, agent_a, _ = funded_agents
    before_supply = economy.ledger.total_supply()

    tx = economy.top_up("agent_a", 25.5, reason="manual_topup")

    assert tx.tx_type == TX_TOP_UP
    assert tx.from_agent is None
    assert tx.to_agent == "agent_a"
    assert tx.amount == 25.5
    assert tx.reason == "manual_topup"
    assert agent_a.balance == 125.5
    assert economy.ledger.total_supply() == pytest.approx(before_supply + 25.5)
    assert economy.audit()["balanced"] is True


def test_top_up_can_revive_insolvent_agent(funded_agents):
    economy, agent_a, _ = funded_agents
    economy.transfer("agent_a", "agent_b", 100)
    assert agent_a.balance == 0
    assert not agent_a.can_take_financial_risk

    economy.top_up("agent_a", 10)

    assert agent_a.balance == 10
    assert agent_a.can_take_financial_risk


def test_top_up_is_recorded_in_history(funded_agents):
    economy, _, _ = funded_agents

    tx = economy.top_up("agent_b", 12.5)

    history = economy.ledger.history(agent_id="agent_b", limit=10)
    assert any(
        item.tx_id == tx.tx_id and item.tx_type == TX_TOP_UP
        for item in history
    )


def test_top_up_unknown_agent_fails_without_ledger_change(economy):
    with pytest.raises(AgentNotFoundError):
        economy.top_up("agent_missing", 10)

    assert economy.ledger.total_supply() == 0
    assert economy.ledger.history(limit=10) == []


@pytest.mark.parametrize(
    "amount",
    [0, -1, -0.0001, float("nan"), float("inf"), "abc", None],
)
def test_top_up_rejects_invalid_amount_without_ledger_change(
    funded_agents, amount,
):
    economy, agent_a, _ = funded_agents
    before = agent_a.balance
    before_supply = economy.ledger.total_supply()

    with pytest.raises(EconomyError):
        economy.top_up("agent_a", amount)

    assert agent_a.balance == before
    assert economy.ledger.total_supply() == before_supply
    assert economy.audit()["balanced"] is True


def test_top_up_rounds_to_amount_precision(funded_agents):
    economy, agent_a, _ = funded_agents

    tx = economy.top_up("agent_a", 1.23456)

    assert tx.amount == pytest.approx(1.2346)
    assert agent_a.balance == pytest.approx(101.2346)
