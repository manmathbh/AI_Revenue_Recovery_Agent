"""Live worker behaviour. Requires Postgres; clears the database like test_eval."""

import time
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from app import worker
from app.batch.run_eval import reset_db
from app.db import session as db
from app.db.enums import CaseStatus
from app.db.models import RecoveryAction, RecoveryCase, utcnow
from app.executors.actions import ExecutorDeps
from app.integrations.simulated_gateway import SimulatedGatewayAdapter
from app.policy.config import PolicyConfig
from app.services.ingest import ingest_event

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

HIGH_VALUE = 50_000_00
SMALL = 500_00


class UnpaidLinks(SimulatedGatewayAdapter):
    async def simulate_link_payment(self, rzp_payment_id, capture_probability):
        return await super().simulate_link_payment(rzp_payment_id, 0.0)


@pytest.fixture
async def deps():
    db._engine = db._session_factory = None  # the engine belongs to one event loop
    async with db.session_scope() as s:
        await reset_db(s)
    yield ExecutorDeps(simulated=UnpaidLinks(seed=42), real=None, cfg=PolicyConfig(), fast_forward=False)
    await db.get_engine().dispose()
    db._engine = db._session_factory = None


async def add_case(name: str, amount: int) -> None:
    now = int(time.time())
    entity = {
        "id": f"pay_{name}", "status": "failed", "amount": amount, "currency": "INR",
        "method": "card", "error_reason": "insufficient_funds", "created_at": now,
    }
    event = {"id": f"evt_{name}", "event": "payment.failed", "created_at": now, "payload": {"payment": {"entity": entity}}}
    async with db.session_scope() as s:
        await ingest_event(s, event)


async def statuses() -> list[CaseStatus]:
    async with db.session_scope() as s:
        return list((await s.execute(select(RecoveryCase.status).order_by(RecoveryCase.created_at))).scalars())


async def action_count() -> int:
    async with db.session_scope() as s:
        return await s.scalar(select(func.count()).select_from(RecoveryAction))


async def test_case_needing_approval_stays_open(deps):
    await add_case("big", HIGH_VALUE)
    assert await worker.tick(deps) == 1
    assert await statuses() == [CaseStatus.AWAITING_APPROVAL]
    assert await worker.tick(deps) == 0  # nothing to do, so the loop sleeps
    assert await action_count() == 1


async def test_sent_link_waits_for_cooldown(deps):
    await add_case("small", SMALL)
    assert await worker.tick(deps) == 1
    assert await statuses() == [CaseStatus.VERIFYING]
    assert await worker.tick(deps) == 0
    assert await action_count() == 1

    async with db.session_scope() as s:
        await s.execute(update(RecoveryCase).values(last_attempt_at=utcnow() - timedelta(minutes=31)))
    assert await worker.tick(deps) == 1
    assert await statuses() == [CaseStatus.VERIFYING]
    assert await action_count() == 2


async def test_waiting_cases_do_not_block_new_ones(deps, monkeypatch):
    monkeypatch.setattr(worker, "CLAIM_BATCH", 1)
    await add_case("big", HIGH_VALUE)
    await worker.tick(deps)
    await add_case("small", SMALL)
    assert await worker.tick(deps) == 1
    assert await statuses() == [CaseStatus.AWAITING_APPROVAL, CaseStatus.VERIFYING]


async def test_one_failing_case_does_not_undo_others(deps, monkeypatch):
    await add_case("bad", SMALL)
    await add_case("good", SMALL)
    real = worker.advance_case
    calls = 0

    async def fail_first(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return await real(*args)

    monkeypatch.setattr(worker, "advance_case", fail_first)
    assert await worker.tick(deps) == 1
    assert await statuses() == [CaseStatus.DETECTED, CaseStatus.VERIFYING]
