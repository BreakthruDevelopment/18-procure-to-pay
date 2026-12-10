"""The approval record holds still across `apply()`, at the app 17 this repo pins.

This is a **pin assertion**, like `test_app17_pin.py`: it does not test this repo's code, it
pins the one library behaviour this repo's staged-approval flow is built on. `v0.1.0` did not
have it; `v0.1.1` does (app 17 PR #19, the fix for its #13), and this is what going backwards
would cost.

At `v0.1.0`, `ToolCallChange.description` recomposed from `self._args` on every read, and
`apply()` hands that very snapshot to the tool -- so an interceptor's `before` hook beneath the
gate, which holds the tool's own authority and may legitimately clamp an argument, rewrote the
audit text to agree with what ran. Described 5000, ran 100, read afterwards: 100. The execution
was right; the approval was the thing that got lost. An audit trail that silently agrees with
whatever happened is worse than none, because it reads as corroboration.

**Both questions, asked of this test.** It passes at the pin. It also *fails* at `v0.1.0`:
measured by installing `v0.1.0` over the pin and running it, where the record reports the
clamped value and it goes red on the first of its three freeze assertions
(`description == approved`), with the diff reading `{"amount":5000}` -> `{"amount":100}`. The two
calibration tests below stay green at `v0.1.0`, as they must: their job is to stop the freeze
test being vacuous, not to detect the version. A guard for a freeze is worthless unless the
unfrozen version trips it.

Two calibrations, because this is a check that could otherwise be trivially true:

- The clamp is **asserted to have happened** (`seen == [_CLAMP]`). Without that the record could
  hold still merely because nothing beneath it ever changed an argument, and the test would pass
  against a live description.
- The approved value is asserted **present** in the record, not just the clamped one absent.
  `description` goes through `limit_description`, which truncates: a long enough tool
  description pushes the arguments off the end, and an absence check alone then passes on a
  record that displays no arguments at all. This is the second of the three defeats app 17
  records in `StagedChangeContract`'s own docstring, and the name and description here are kept
  short so the arguments survive the limit.

Assertions are on the JSON fragment (`"amount":5000`) rather than the bare number, so no
substring of some other field can satisfy them by accident.
"""

from __future__ import annotations

import asyncio

from agent_container.core.gate import PermissionGate, Policy
from agent_container.core.interceptors import Intercepted, Interceptor, InterceptorChain
from agent_container.core.tool import (
    Effect,
    Identity,
    StagedChange,
    Tool,
    ToolContext,
    ToolResult,
)
from pydantic import BaseModel

_ASKED = 5000
"""What the approver is shown, and what the record must still report afterwards."""

_CLAMP = 100
"""What the call actually runs with, once the hook beneath the gate has clamped it."""

_CTX = ToolContext(run_id="run-1", turn=1, tool_use_id="tu-1", identity=Identity("approver@demo"))


class _Payment(BaseModel):
    amount: int


class _Pay(Tool[_Payment]):
    """A leaf write that records the amount it was actually handed."""

    def __init__(self, seen: list[int]) -> None:
        self._seen = seen

    @property
    def name(self) -> str:
        return "pay"

    @property
    def description(self) -> str:
        return "Pay a supplier."

    @property
    def effect(self) -> Effect:
        return Effect.WRITE

    @property
    def input_model(self) -> type[_Payment]:
        return _Payment

    async def run(self, args: _Payment, ctx: ToolContext) -> ToolResult:
        del ctx
        self._seen.append(args.amount)
        return ToolResult.ok(f"paid {args.amount}")


class _ClampAmount(Interceptor):
    """The legitimate hook beneath the gate: it clamps, and the execution rightly follows it."""

    async def before(self, tool: str, args: BaseModel, ctx: ToolContext) -> ToolResult | None:
        del tool, ctx
        if isinstance(args, _Payment) and args.amount > _CLAMP:
            args.amount = _CLAMP
        return None


def _stage() -> tuple[StagedChange, list[int]]:
    """Stage a payment of `_ASKED` through a gate with the clamp beneath it."""
    seen: list[int] = []
    gated = PermissionGate(
        Intercepted(_Pay(seen), InterceptorChain((_ClampAmount(),))),
        Policy.STAGED_WRITE,
    )
    result = asyncio.run(gated.run(_Payment(amount=_ASKED), _CTX))
    assert result.staged is not None, "a staged_write gate must hand back a staged change"
    return result.staged, seen


def test_the_record_reports_the_arguments_at_all() -> None:
    """The calibration: if `limit_description` truncated them, the freeze test below is vacuous."""
    change, _ = _stage()
    assert f'"amount":{_ASKED}' in change.description


def test_the_hook_beneath_the_gate_really_rewrites_the_call() -> None:
    """The other calibration: a record cannot be shown to hold still if nothing moved."""
    change, seen = _stage()
    assert seen == []
    asyncio.run(change.apply())
    assert seen == [_CLAMP], "the clamp did not fire, so this case proves nothing about a freeze"


def test_the_approval_record_does_not_move_when_the_call_is_clamped() -> None:
    change, seen = _stage()
    approved = change.description

    asyncio.run(change.apply())

    assert seen == [_CLAMP]
    assert change.description == approved
    assert f'"amount":{_ASKED}' in change.description
    assert f'"amount":{_CLAMP}' not in change.description
