"""The ledger: one JSON line per stage run, appended, never edited.

Fields: product, stage, harness, model, tokens, cost, time, outcome, commit, plus order and run.
RESULTS.md and RELEASES.md are generated from these files; no figure is typed by hand.
"""

from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from harness.llm import Usage


@dataclass
class StageRun:
    stage: str
    product_id: str
    order_id: str
    run_id: str | None
    harness: str = "trp2-harness"
    id: str = field(default_factory=lambda: f"sr-{uuid.uuid4().hex[:12]}")
    started_at: float = field(default_factory=time.time)
    usage: dict[str, Usage] = field(default_factory=dict)
    outcome: str = "ok"
    commit: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def add_usage(self, usage: Usage) -> None:
        self.usage.setdefault(usage.model, Usage(model=usage.model)).add(usage)


class Ledger:
    def __init__(self, records_dir: Path):
        self.dir = records_dir / "ledger"
        self.dir.mkdir(parents=True, exist_ok=True)

    def write(self, run: StageRun) -> dict[str, Any]:
        ended = time.time()
        models = sorted(run.usage)
        entry = {
            "id": run.id,
            "product_id": run.product_id,
            "order_id": run.order_id,
            "run_id": run.run_id,
            "stage": run.stage,
            "harness": run.harness,
            "model": ",".join(models) if models else None,
            "prompt_tokens": sum(u.prompt_tokens for u in run.usage.values()),
            "completion_tokens": sum(u.completion_tokens for u in run.usage.values()),
            "model_calls": sum(u.calls for u in run.usage.values()),
            "cost_usd": round(sum(u.cost_usd for u in run.usage.values()), 6),
            "started_at": run.started_at,
            "ended_at": ended,
            "seconds": round(ended - run.started_at, 3),
            "outcome": run.outcome,
            "commit": run.commit,
            "detail": run.detail,
        }
        with (self.dir / f"{run.product_id}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry

    @contextmanager
    def stage(self, stage: str, product_id: str, order_id: str, run_id: str | None, **kw: Any) -> Iterator[StageRun]:
        run = StageRun(stage=stage, product_id=product_id, order_id=order_id, run_id=run_id, **kw)
        try:
            yield run
        except BaseException as exc:
            run.outcome = f"failed: {type(exc).__name__}: {exc}"[:300]
            self.write(run)
            raise
        self.write(run)
