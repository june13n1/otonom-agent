from __future__ import annotations

import pytest

from otonom.state import Budget, BudgetExceeded, BudgetGuard, TaskState, TaskStatus


def test_step_budget_raises():
    guard = BudgetGuard(Budget(max_steps=2))
    guard.charge_step()
    guard.charge_step()
    with pytest.raises(BudgetExceeded) as exc:
        guard.charge_step()
    assert exc.value.limit == "max_steps"


def test_tool_call_budget_is_independent():
    guard = BudgetGuard(Budget(max_steps=10, max_tool_calls=1))
    guard.charge_tool_call()
    with pytest.raises(BudgetExceeded):
        guard.charge_tool_call()


def test_byte_budget():
    guard = BudgetGuard(Budget(max_download_bytes=100))
    guard.charge_bytes(60)
    with pytest.raises(BudgetExceeded):
        guard.charge_bytes(60)


def test_prompt_view_hides_raw_state():
    state = TaskState(prompt="test")
    state.status = TaskStatus.RUNNING
    view = state.prompt_view()
    assert view["objective"] == "test"
    assert "recent_observations" in view
    # Ham artefakt içeriği görünümde yer almamalı
    assert "body" not in str(view)
