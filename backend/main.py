"""FastAPI app: live data, optimization and benchmark endpoints, plus the single-page dashboard.

    uvicorn backend.main:app --port 8000
"""
from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import qubo_solver as qs
from .benchmarks import BENCH_FILE, compare, run_benchmark, trained_angles
from .data_pipeline import get_live_data
from .dispatch import build_block_dispatch, build_dispatch
from .plan import plan_block

FRONTEND = Path(__file__).resolve().parent.parent / "frontend" / "index.html"

# Billed or CPU-heavy actions (AWS Braket SV1/QPU runs, benchmark re-runs) are off unless explicitly enabled.
# The public deployment leaves this unset; set ACUIFERO_ALLOW_BILLED=1 locally to use them.
ALLOW_BILLED = os.environ.get("ACUIFERO_ALLOW_BILLED", "0") == "1"

app = FastAPI(title="Chihuahua Irrigation & Aquifer Quota Optimizer — solver-agnostic QUBO engine")
_jobs: dict[str, dict] = {}
_lock = threading.Lock()


class OptimizeRequest(BaseModel):
    n_qubits: Literal[12, 20, 28, 32] = 32
    cap_pct: float = Field(100, ge=20, le=120)     # 100 = the full crop demand is allowed
    et0_mult: float = Field(1.0, ge=0.5, le=3.0)   # 1.0 = real weather for the date
    date: str | None = None                        # ISO date; None = today (live). Past days use archived data.
    pricing: Literal["cenace", "cfe9n"] = "cfe9n"
    backend: Literal["off", "local", "sv1"] = "off"  # QAOA quantum lane


def _optimize(req: OptimizeRequest) -> dict:
    from datetime import date
    day = date.fromisoformat(req.date) if req.date else None
    if day and day > date.today():
        raise HTTPException(400, "Plan dates must be today or in the past (archived data).")
    live = get_live_data(day)
    tr = trained_angles(live, req.cap_pct, req.et0_mult, req.pricing) if req.backend != "off" else None
    angles = {"gammas": tr["gammas"], "betas": tr["betas"]} if tr else None
    backend = None if req.backend == "off" else req.backend
    if backend == "local" and req.n_qubits > qs.LOCAL_MAX_QUBITS:
        backend = "cache"  # local statevector impossible → cached SV1 result or a clear message
    res = compare(req.n_qubits, live, req.cap_pct, req.et0_mult, req.pricing, qaoa_backend=backend, angles=angles)
    res["training"] = tr
    res["aws_credentials"] = qs.aws_available()
    res["dispatch"] = build_dispatch(res, res["router"]["engine"])
    return res


class PlanRequest(BaseModel):
    cap_pct: float = Field(100, ge=20, le=120)
    et0_mult: float = Field(1.0, ge=0.5, le=3.0)
    pricing: Literal["cenace", "cfe9n"] = "cfe9n"
    date: str | None = None


@app.post("/api/plan")
def plan(req: PlanRequest):
    """Daily pump plan for the real farm (single block): exact, hour by hour."""
    from datetime import date
    day = date.fromisoformat(req.date) if req.date else None
    if day and day > date.today():
        raise HTTPException(400, "Plan dates must be today or in the past (archived data).")
    live = get_live_data(day)
    p = plan_block(live, req.cap_pct, req.et0_mult, req.pricing)
    p["dispatch"] = build_block_dispatch(p)
    return p


def _run_job(job_id: str, req: OptimizeRequest) -> None:
    try:
        result = _optimize(req)
        with _lock:
            _jobs[job_id] = {"status": "done", "result": result}
    except Exception as e:
        with _lock:
            _jobs[job_id] = {"status": "error", "error": str(e)}


@app.get("/")
def index():
    return FileResponse(FRONTEND)


@app.get("/api/config")
def config():
    return {"allow_billed": ALLOW_BILLED}


@app.get("/api/live-data")
def live_data(date: str | None = None):
    from datetime import date as _d
    return get_live_data(_d.fromisoformat(date) if date else None)


@app.post("/api/optimize")
def optimize(req: OptimizeRequest):
    """Local runs return the result directly; SV1 runs return a job id to poll at /api/jobs/{id}."""
    if req.backend == "sv1":
        if not ALLOW_BILLED:
            raise HTTPException(403, "AWS Braket SV1 runs are disabled on this deployment (they are billed). "
                                     "Cached SV1 results are shown when available.")
        if not qs.aws_available():
            raise HTTPException(400, "AWS credentials not found. Run `aws configure` (region us-east-1) and restart.")
        job_id = uuid.uuid4().hex[:12]
        with _lock:
            _jobs[job_id] = {"status": "running"}
        threading.Thread(target=_run_job, args=(job_id, req), daemon=True).start()
        return {"job_id": job_id, "status": "running"}
    return {"status": "done", "result": _optimize(req)}


@app.get("/api/jobs/{job_id}")
def job(job_id: str):
    with _lock:
        if job_id not in _jobs:
            raise HTTPException(404, "unknown job")
        return _jobs[job_id]


@app.get("/api/benchmark")
def benchmark(refresh: bool = False):
    """Scaling benchmark (N = 12, 20, 28, 32). Cached in results/benchmark.json; ?refresh=true reruns locally."""
    import json
    if (refresh and ALLOW_BILLED) or not BENCH_FILE.exists():
        return run_benchmark(verbose=False)
    return json.loads(BENCH_FILE.read_text())
