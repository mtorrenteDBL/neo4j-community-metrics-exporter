"""
Neo4j Community Metrics Exporter
─────────────────────────────────
FastAPI service that scrapes APOC procedures and exposes the data both as
a Prometheus text-format scrape endpoint and as a JSON diagnostics endpoint.

Endpoints
─────────
  GET /metrics          – Prometheus text-format (0.0.4) scrape target
  GET /running-queries  – Active transactions via SHOW TRANSACTIONS
  GET /health           – Liveness / connectivity probe

APOC sources
────────────
  CALL apoc.monitor.tx()           → transaction counters & gauges
  CALL apoc.metrics.storage(null)  → disk / storage metrics
  CALL apoc.monitor.store()        → per-store file sizes
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from neo4j import Driver, GraphDatabase

# ─────────────────────────────────────────────────────────────────────────────
# Configuration  (populated from .env via load_dotenv)
# ─────────────────────────────────────────────────────────────────────────────
load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
log = logging.getLogger("neo4j_exporter")

NEO4J_URI      = os.getenv("NEO4J_URI",      "bolt://localhost:7687")
NEO4J_USER     = os.getenv("NEO4J_USER",     "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE", "neo4j")
APP_HOST       = os.getenv("APP_HOST",       "0.0.0.0")
APP_PORT       = int(os.getenv("APP_PORT",   "8000"))


# ─────────────────────────────────────────────────────────────────────────────
# Driver lifecycle
# ─────────────────────────────────────────────────────────────────────────────
_driver: Driver | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _driver
    log.info("Connecting to Neo4j at %s (database=%s) …", NEO4J_URI, NEO4J_DATABASE)
    _driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    _driver.verify_connectivity()
    log.info("Neo4j connection verified.")
    yield
    _driver.close()
    log.info("Neo4j driver closed.")


app = FastAPI(
    title="Neo4j Community Metrics Exporter",
    version="1.0.0",
    lifespan=lifespan,
)


# ─────────────────────────────────────────────────────────────────────────────
# Cypher helper
# ─────────────────────────────────────────────────────────────────────────────
def _run(cypher: str, params: dict | None = None) -> list[dict]:
    """Execute Cypher and return all rows as plain dicts."""
    with _driver.session(database=NEO4J_DATABASE) as session:
        return [r.data() for r in session.run(cypher, params or {})]


# ─────────────────────────────────────────────────────────────────────────────
# Prometheus text-format (0.0.4) helpers
# ─────────────────────────────────────────────────────────────────────────────
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_INVALID_CHARS = re.compile(r"[^a-zA-Z0-9_]")


def _safe_label_value(value: str) -> str:
    """Escape backslash, double-quote, and newline in label values."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _safe_metric_name(name: str) -> str:
    """Replace characters invalid in Prometheus metric names with underscores."""
    cleaned = _INVALID_CHARS.sub("_", name).lower()
    return re.sub(r"_+", "_", cleaned).strip("_")


def _labels(d: dict[str, str] | None) -> str:
    if not d:
        return ""
    pairs = ", ".join(f'{k}="{_safe_label_value(v)}"' for k, v in d.items())
    return "{" + pairs + "}"


def _fmt(v: Any) -> str:
    """Format a value as a Prometheus-compatible number string."""
    try:
        f = float(v)
        # Avoid unnecessary decimals for whole numbers
        return str(int(f)) if f == int(f) else repr(f)
    except (TypeError, ValueError):
        return "0"


class MetricFamily:
    """
    Represents one Prometheus metric family.

    Collects all samples first, then renders a single HELP/TYPE header
    followed by all sample lines — which is what Prometheus expects.
    """

    def __init__(self, name: str, help_text: str, kind: str = "gauge") -> None:
        self.name = name
        self.help_text = help_text
        self.kind = kind  # "gauge" | "counter" | "untyped"
        self._samples: list[tuple[dict[str, str] | None, Any]] = []

    def add(self, value: Any, labels: dict[str, str] | None = None) -> "MetricFamily":
        self._samples.append((labels, value))
        return self

    def render(self) -> str | None:
        if not self._samples:
            return None
        lines = [
            f"# HELP {self.name} {self.help_text}",
            f"# TYPE {self.name} {self.kind}",
        ]
        for lbl, val in self._samples:
            lines.append(f"{self.name}{_labels(lbl)} {_fmt(val)}")
        return "\n".join(lines)


def _build_output(*families: MetricFamily) -> str:
    blocks = [f.render() for f in families if f._samples]
    return "\n\n".join(b for b in blocks if b) + "\n"


# ─────────────────────────────────────────────────────────────────────────────
# Metric collectors
# ─────────────────────────────────────────────────────────────────────────────

def _collect_tx_metrics() -> list[MetricFamily]:
    """
    Transaction statistics from CALL apoc.monitor.tx()

    Return columns: rolledBackTx, peakTx, lastTxId,
                    currentOpenedTx, totalOpenedTx, totalTransactions
    """
    rows = _run("CALL apoc.monitor.tx()")
    if not rows:
        log.warning("apoc.monitor.tx() returned no rows.")
        return []

    tx = rows[0]

    return [
        MetricFamily(
            "neo4j_transactions_opened_total",
            "Total number of transactions opened since the last Neo4j restart.",
            "counter",
        ).add(tx.get("totalOpenedTx", 0)),

        MetricFamily(
            "neo4j_transactions_committed_total",
            "Total number of committed (successful) transactions since the last restart.",
            "counter",
        ).add(tx.get("totalTransactions", 0)),

        MetricFamily(
            "neo4j_transactions_rolled_back_total",
            "Total number of rolled-back transactions since the last restart.",
            "counter",
        ).add(tx.get("rolledBackTx", 0)),

        MetricFamily(
            "neo4j_transactions_open",
            "Number of currently open (in-flight) transactions.",
            "gauge",
        ).add(tx.get("currentOpenedTx", 0)),

        MetricFamily(
            "neo4j_transactions_peak_concurrent",
            "Peak number of concurrent open transactions observed since the last restart.",
            "gauge",
        ).add(tx.get("peakTx", 0)),

        MetricFamily(
            "neo4j_last_committed_transaction_id",
            "Transaction ID of the most recently committed transaction.",
            "gauge",
        ).add(tx.get("lastTxId", 0)),
    ]


def _collect_storage_metrics() -> list[MetricFamily]:
    """
    Disk / storage metrics from CALL apoc.metrics.storage(null)

    APOC exposes two possible row schemas depending on version:

      Schema A  (APOC 4.4 / 5.x flat metrics):
        {metric: str, lastUpdated: int, value: int}
        → emitted as neo4j_storage_bytes{metric="..."}

      Schema B  (some community / older builds – per-path disk stats):
        {freeSpaceBytes, totalSpaceBytes, usableSpaceBytes, percentFree, path}
        → emitted as separate gauge families with path labels
    """
    rows = _run("CALL apoc.metrics.storage(null)")
    if not rows:
        log.warning("apoc.metrics.storage(null) returned no rows.")
        return []

    first = rows[0]

    # ── Schema A: flat {metric, value} ──────────────────────────────────────
    if "metric" in first and "value" in first:
        mf = MetricFamily(
            "neo4j_storage_bytes",
            "Storage metric value in bytes as reported by apoc.metrics.storage.",
            "gauge",
        )
        for row in rows:
            metric_name = _safe_metric_name(str(row.get("metric", "unknown")))
            mf.add(row.get("value", 0), {"metric": metric_name})
        return [mf]

    # ── Schema B: per-path disk space breakdown ──────────────────────────────
    if "freeSpaceBytes" in first:
        free   = MetricFamily("neo4j_disk_free_bytes",   "Free disk space in bytes per storage path.",   "gauge")
        total  = MetricFamily("neo4j_disk_total_bytes",  "Total disk space in bytes per storage path.",  "gauge")
        usable = MetricFamily("neo4j_disk_usable_bytes", "Usable disk space in bytes per storage path.", "gauge")
        ratio  = MetricFamily(
            "neo4j_disk_free_ratio",
            "Fraction of free disk space (0–1) per storage path.",
            "gauge",
        )
        for row in rows:
            lbl = {"path": str(row.get("path", "unknown"))}
            free.add(row.get("freeSpaceBytes",   0), lbl)
            total.add(row.get("totalSpaceBytes",  0), lbl)
            usable.add(row.get("usableSpaceBytes", 0), lbl)
            # APOC reports percentFree in the range 0–100; convert to 0–1 ratio
            ratio.add(row.get("percentFree", 0) / 100.0, lbl)
        return [free, total, usable, ratio]

    # ── Unknown schema – log and skip ────────────────────────────────────────
    log.warning(
        "apoc.metrics.storage returned an unrecognised schema. Columns: %s",
        list(first.keys()),
    )
    return []


def _collect_store_metrics() -> list[MetricFamily]:
    """
    Per-store file sizes from CALL apoc.monitor.store()

    Return columns: logSize, stringStoreSize, arrayStoreSize, relStoreSize,
                    propStoreSize, totalStoreSize, nodeStoreSize
    """
    rows = _run("CALL apoc.monitor.store()")
    if not rows:
        log.warning("apoc.monitor.store() returned no rows.")
        return []

    s = rows[0]
    mf = MetricFamily(
        "neo4j_store_size_bytes",
        "Size in bytes of each Neo4j internal store file.",
        "gauge",
    )

    store_map: dict[str, str] = {
        "node":   "nodeStoreSize",
        "rel":    "relStoreSize",
        "prop":   "propStoreSize",
        "string": "stringStoreSize",
        "array":  "arrayStoreSize",
        "log":    "logSize",
        "total":  "totalStoreSize",
    }
    for label, key in store_map.items():
        mf.add(s.get(key, 0), {"store": label})

    return [mf]


# ─────────────────────────────────────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────────────────────────────────────

@app.get(
    "/metrics",
    response_class=PlainTextResponse,
    summary="Prometheus scrape endpoint",
    description=(
        "Returns all Neo4j metrics in Prometheus text format 0.0.4.\n\n"
        "**Sources:** `apoc.monitor.tx()`, `apoc.metrics.storage(null)`, `apoc.monitor.store()`"
    ),
    tags=["Prometheus"],
)
async def metrics() -> PlainTextResponse:
    try:
        families: list[MetricFamily] = []
        families.extend(_collect_tx_metrics())
        families.extend(_collect_storage_metrics())
        families.extend(_collect_store_metrics())
        return PlainTextResponse(
            content=_build_output(*families),
            media_type=PROMETHEUS_CONTENT_TYPE,
        )
    except Exception as exc:
        log.exception("Error while collecting metrics")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get(
    "/running-queries",
    summary="Active database transactions",
    description=(
        "Returns all currently running transactions from `SHOW TRANSACTIONS`.\n\n"
        "Requires the **SHOW TRANSACTION** privilege (granted to the `admin` role by default)."
    ),
    tags=["Diagnostics"],
)
async def running_queries() -> list[dict]:
    try:
        return _run("SHOW TRANSACTIONS")
    except Exception as exc:
        log.exception("Error fetching running queries")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get(
    "/health",
    summary="Connectivity health check",
    description="Lightweight liveness probe — verifies the driver can reach the Neo4j instance.",
    tags=["Diagnostics"],
)
async def health() -> dict:
    try:
        _driver.verify_connectivity()
        return {"status": "ok", "uri": NEO4J_URI, "database": NEO4J_DATABASE}
    except Exception as exc:
        log.exception("Health check failed")
        raise HTTPException(status_code=503, detail=str(exc)) from exc


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=APP_HOST, port=APP_PORT, reload=False)