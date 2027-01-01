"""Live worker loop: claim active cases (SKIP LOCKED) and advance them.

Batch/deterministic behavior lives in app.batch.run_eval; this is the always-on
service for real webhook-driven traffic. A virtual clock is NOT used here:
cases waiting for a cooldown or a human stay open until they are ready.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, case, or_, select

from app.db.enums import ACTIVE_CASE_STATUSES, CaseStatus
from app.db.models import RecoveryCase
from app.db.session import session_scope
from app.domain.strategies import COOLDOWN_MINUTES
from app.executors.actions import ExecutorDeps
from app.integrations.razorpay import RazorpayAdapter
from app.integrations.simulated_gateway import SimulatedGatewayAdapter
from app.policy.config import PolicyConfig
from app.services.pipeline import VirtualClock, advance_case, load_case_full

log = logging.getLogger("recoup.worker")

POLL_INTERVAL_S = 5.0
CLAIM_BATCH = 20


class RealtimeClock(VirtualClock):
    def now(self) -> datetime:
        return datetime.now(UTC)

    def advance_minutes(self, minutes: int) -> None:  # never fast-forward live time
        pass


async def build_deps() -> ExecutorDeps:
    from app.config import get_settings

    s = get_settings()
    real = None
    if s.razorpay_key_id and not s.razorpay_key_id.startswith("rzp_test_dummy"):
        real = RazorpayAdapter(s)
    return ExecutorDeps(
        simulated=SimulatedGatewayAdapter(seed=42),
        real=real,
        cfg=PolicyConfig(),
        fast_forward=False,
    )


def _ready(now: datetime):
    """Active cases that can move now: not waiting for a human or a cooldown."""
    cooldown = case(
        *((RecoveryCase.retry_count <= n, timedelta(minutes=m)) for n, m in enumerate(COOLDOWN_MINUTES)),
        else_=timedelta(minutes=COOLDOWN_MINUTES[-1]),
    )
    return and_(
        RecoveryCase.status.in_(ACTIVE_CASE_STATUSES - {CaseStatus.AWAITING_APPROVAL}),
        or_(
            RecoveryCase.status != CaseStatus.VERIFYING,
            RecoveryCase.last_attempt_at.is_(None),
            RecoveryCase.last_attempt_at + cooldown <= now,
        ),
    )


async def tick(deps: ExecutorDeps) -> int:
    """Advance up to CLAIM_BATCH ready cases. Returns how many moved.

    Each case has its own transaction, so one failure does not undo the others.
    """
    moved = 0
    clock = RealtimeClock(datetime.now(UTC))
    ready = _ready(clock.now())
    async with session_scope() as session:
        ids = (
            await session.execute(
                select(RecoveryCase.id).where(ready).order_by(RecoveryCase.created_at).limit(CLAIM_BATCH)
            )
        ).scalars().all()
    for cid in ids:
        try:
            async with session_scope() as session:
                claimed = await session.scalar(
                    select(RecoveryCase.id)
                    .where(RecoveryCase.id == cid, ready)
                    .with_for_update(skip_locked=True)
                )
                if claimed is None:
                    continue  # another worker has it, or it changed
                row = await load_case_full(session, cid)
                moved += bool(row and await advance_case(session, row, deps, clock))
        except Exception:
            log.exception("case %s failed", cid)
    return moved


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    deps = await build_deps()
    log.info("worker started (real gateway=%s)", deps.real is not None)
    while True:
        try:
            n = await tick(deps)
            if n == 0:
                await asyncio.sleep(POLL_INTERVAL_S)
        except Exception:
            log.exception("worker tick failed")
            await asyncio.sleep(POLL_INTERVAL_S)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "batch":
        # `python -m app.worker batch [--seed N]` -> deterministic batch eval.
        import json

        from app.batch.run_eval import run

        seed = 42
        if "--seed" in sys.argv:
            seed = int(sys.argv[sys.argv.index("--seed") + 1])
        report = asyncio.run(run(seed))
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        asyncio.run(main())
