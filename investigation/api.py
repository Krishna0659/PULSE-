import logging
import os
import secrets
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager

import pandas as pd
from fastapi import Depends, FastAPI, Header, HTTPException
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import Field, StrictBool

from .agent import Snapshot, Strict, gemini, graph, initial
from .data import clean, features, stream


class Request(Strict):
    merchant: uuid.UUID
    source: str = Field(pattern="^(synthetic|csv|pulse)$")
    csv: str = Field(default="", max_length=3000000)
    delay: int = Field(default=0, ge=0, le=86400)


class Decision(Strict):
    approve: StrictBool


class Store:
    def __init__(self, path, model=None):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, merchant TEXT,source TEXT,day TEXT,severity TEXT,
          snapshot TEXT,due REAL,status TEXT,decision INTEGER, attempts INTEGER DEFAULT 0, UNIQUE(merchant,source,day));
        CREATE TABLE IF NOT EXISTS events(run TEXT,event TEXT,value REAL,at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS tickets(run TEXT PRIMARY KEY,reference TEXT);
        UPDATE jobs SET status='queued' WHERE status='running';
        """)
        self.saver = SqliteSaver(self.db)
        self.agent = graph(self.saver, self.audit, self.ticket, model)

    def audit(self, run, name, value):
        self.db.execute(
            "INSERT INTO events(run,event,value) VALUES(?,?,?)", (run, name, value)
        )
        if name == "tokens":
            rate = os.getenv("USD_PER_MILLION")
            if rate:
                self.audit(run, "estimated_usd", float(rate) * value / 1e6)

    def ticket(self, run):
        if not self.db.execute(
            "SELECT 1 FROM jobs WHERE id=? AND decision=1 AND status='running'", (run,)
        ).fetchone():
            raise PermissionError()
        ref = "MOCK-" + run
        self.db.execute("INSERT OR IGNORE INTO tickets VALUES(?,?)", (run, ref))
        return ref

    def enqueue(self, m, source, s, delay):
        with self.lock:
            run = uuid.uuid4().hex
            level = "high" if max(s.z) >= 4 else "medium" if max(s.z) >= 2.5 else "low"
            created = self.db.execute(
                "INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,?,?,'queued',NULL,0)",
                (
                    run,
                    m,
                    source,
                    s.day,
                    level,
                    s.model_dump_json(),
                    time.time() + delay,
                ),
            )
            if created.rowcount:
                self.audit(run, "queued", delay)
            return self.db.execute(
                "SELECT id FROM jobs WHERE merchant=? AND source=? AND day=?",
                (m, source, s.day),
            ).fetchone()[0]

    def config(self, run):
        return {"configurable": {"thread_id": run}, "recursion_limit": 24}

    def view(self, m, run):
        with self.lock:
            row = self.db.execute(
                "SELECT status,severity,day,source,decision FROM jobs WHERE id=? AND merchant=?",
                (run, m),
            ).fetchone()
            if not row:
                raise HTTPException(404)
            state = self.agent.get_state(self.config(run)).values
            return dict(
                zip(["status", "severity", "day", "source", "decision"], row),
                id=run,
                evidence=state.get("evidence", {}),
                audit=self.db.execute(
                    "SELECT event,value,at FROM events WHERE run=? ORDER BY rowid",
                    (run,),
                ).fetchall(),
            )

    def decide(self, m, run, yes):
        with self.lock:
            updated = self.db.execute(
                "UPDATE jobs SET decision=?,status='queued',due=?,attempts=0 WHERE id=? AND merchant=? AND status='waiting' AND decision IS NULL",
                (yes, time.time(), run, m),
            )
            if not updated.rowcount:
                raise HTTPException(409)
            self.audit(run, "decision", int(yes))

    def tick(self):
        with self.lock:
            row = self.db.execute(
                "SELECT id,snapshot,decision,attempts FROM jobs WHERE status='queued' AND due<=? ORDER BY due LIMIT 1",
                (time.time(),),
            ).fetchone()
            if not row:
                return
            run, raw, decision, attempt = row
            self.db.execute(
                "UPDATE jobs SET status='running',attempts=attempts+1 WHERE id=?",
                (run,),
            )
            try:
                cfg = self.config(run)
                prev = self.agent.get_state(cfg)
                if not prev.values:
                    arg = initial(run, Snapshot.model_validate_json(raw))
                elif prev.next == ("approval",) and decision is not None:
                    arg = Command(resume=bool(decision))
                else:
                    arg = None
                if not prev.values or prev.next:
                    self.agent.invoke(arg, cfg)
                state = self.agent.get_state(cfg)
                status = (
                    "waiting"
                    if state.next
                    else "rejected"
                    if decision == 0
                    else "complete"
                )
                if not state.values.get("evidence", {}).get("report"):
                    raise ValueError()
                if decision == 1 and "ticket" not in state.values["evidence"]:
                    raise ValueError()
            except Exception as exc:
                self.audit(run, "failure." + type(exc).__name__, attempt + 1)
                status = "queued" if attempt < 2 else "failed"
            self.db.execute(
                "UPDATE jobs SET status=?,due=? WHERE id=?",
                (status, time.time() + 2**attempt, run),
            )
            self.audit(run, status, attempt + 1)


def snapshot(f, synthetic):
    z = features(f)
    if z.empty or z.index[-1] != f.ts.max().floor("D"):
        raise ValueError()
    last = f[f.ts.dt.floor("D") == z.index[-1]]
    return Snapshot(
        z=z.iloc[-1].tolist(),
        day=str(z.index[-1].date()),
        count=len(last),
        sales=last.loc[last.status == "success", "amount"].sum(),
        synthetic=synthetic,
    )


def load(req):
    if req.source == "pulse":
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(
            os.environ["PULSE_READ_DSN"], connect_timeout=5, row_factory=dict_row
        ) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL TIME ZONE 'UTC'")
            conn.execute("SET LOCAL statement_timeout='5s'")
            synthetic = conn.execute(
                "SELECT is_synthetic FROM merchants WHERE id=%s", (req.merchant,)
            ).fetchone()["is_synthetic"]
            rows = conn.execute(
                """SELECT id,ts,amount,currency,CASE WHEN is_refund THEN 'refunded' ELSE status END AS status
              FROM transactions WHERE merchant_id=%s AND ts>=CURRENT_DATE-90 AND ts<CURRENT_DATE ORDER BY ts LIMIT 100001""",
                (req.merchant,),
            ).fetchall()
            if len(rows) > 100000:
                raise ValueError()
    elif req.source == "csv":
        from io import StringIO

        rows = pd.read_csv(StringIO(req.csv), dtype={"id": str})
        synthetic = False
    else:
        rows = list(stream(days=161))
        synthetic = True
    frame, quality = clean(rows)
    return snapshot(frame, synthetic), quality


def scan(store, merchant):
    snap, _ = load(Request(merchant=merchant, source="pulse"))
    if max(snap.z) >= 2.5:
        return store.enqueue(merchant, "pulse", snap, 0)


def create(path, merchant, reader, reviewer, worker=True, model=None, poll_seconds=0):
    if min(len(reader), len(reviewer)) < 32 or reader == reviewer:
        raise ValueError("distinct credentials required")
    m = str(uuid.UUID(merchant))
    store = Store(path, model)

    @asynccontextmanager
    async def lifespan(app):
        stop = threading.Event()

        def loop():
            next_scan = 0
            while not stop.wait(0.5):
                try:
                    store.tick()
                    if poll_seconds and time.monotonic() >= next_scan:
                        next_scan = time.monotonic() + max(60, poll_seconds)
                        scan(store, m)
                except Exception as exc:
                    logging.error("worker failure %s", type(exc).__name__)
                    stop.wait(2)

        thread = threading.Thread(target=loop, daemon=True)
        if worker:
            thread.start()
        yield
        stop.set()
        if worker:
            thread.join()
        store.db.close()

    app = FastAPI(lifespan=lifespan)
    app.state.store = store
    buckets = {reader: deque(), reviewer: deque()}
    rate_lock = threading.Lock()

    def auth(authorization: str = Header()):
        for key in buckets:
            if secrets.compare_digest(
                authorization.encode(), ("Bearer " + key).encode()
            ):
                with rate_lock:
                    q = buckets[key]
                    now = time.monotonic()
                    while q and q[0] < now - 60:
                        q.popleft()
                    if len(q) >= 60:
                        raise HTTPException(429)
                    q.append(now)
                return key
        raise HTTPException(401)

    @app.post("/incidents", status_code=202)
    def trigger(req: Request, key=Depends(auth)):
        if key != reader or str(req.merchant) != m:
            raise HTTPException(403)
        try:
            s, q = load(req)
        except Exception:
            raise HTTPException(422, "invalid or unavailable history") from None
        return {"id": store.enqueue(m, req.source, s, req.delay), "quality": q}

    @app.get("/incidents")
    def recent(key=Depends(auth)):
        with store.lock:
            rows = store.db.execute(
                "SELECT id,status,source,day,severity FROM jobs WHERE merchant=? ORDER BY rowid DESC LIMIT 100",
                (m,),
            )
            return [
                dict(zip(["id", "status", "source", "day", "severity"], r))
                for r in rows
            ]

    @app.get("/incidents/{run}")
    def get(run: str, key=Depends(auth)):
        return store.view(m, run)

    @app.post("/incidents/{run}/decision", status_code=202)
    def decision(run: str, body: Decision, key=Depends(auth)):
        if key != reviewer:
            raise HTTPException(403)
        store.decide(m, run, body.approve)
        return {"id": run}

    @app.post("/incidents/{run}/retry", status_code=202)
    def retry(run: str, key=Depends(auth)):
        if key != reader:
            raise HTTPException(403)
        with store.lock:
            if not store.db.execute(
                "UPDATE jobs SET status='queued',attempts=0,due=? WHERE id=? AND merchant=? AND status='failed'",
                (time.time(), run, m),
            ).rowcount:
                raise HTTPException(409)
            store.audit(run, "manual_retry", 1)
        return {"id": run}

    return app


def factory():
    return create(
        os.getenv("DB_PATH", "pulse.sqlite"),
        os.environ["MERCHANT_ID"],
        os.environ["OPERATOR_KEY"],
        os.environ["REVIEWER_KEY"],
        model=gemini if os.getenv("GEMINI_API_KEY") else None,
        poll_seconds=int(os.getenv("PULSE_POLL_SECONDS", "0")),
    )
