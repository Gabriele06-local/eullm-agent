"""Durable queue of background work, kept in editor.jobs on PostgreSQL and
on SQLite alike.

Work asked from the dashboard (site analysis, source discovery, drafts,
publications) and the hourly tick of every tenant is written as a 'queued'
row before anything runs, so a restart of the dashboard or of the worker
loses nothing: the worker picks it up when it is back.

Fairness: on PostgreSQL a tenant runs two jobs at a time (never two of the same
work, never the tick and a collection together) and, among the tenants with work
waiting, the one served least recently goes first; within a tenant, work a
person asked for comes before the hourly tick. A tenant with fifty drafts
waiting takes at most two worker slots and the others keep going.

A running job refreshes its heartbeat. One whose heartbeat stops (worker
killed, machine restarted) is queued again until max_attempts, then failed.
An error raised by the work itself is not retried: a draft that failed on
the model is not paid for twice, a person asks for it again.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import insert, select, text, update

from . import models as m
from . import progress
from .core_client import transient
from .core_fetch import acting_for
from .quotas import lock
from .repo import ARCHIVE

log = logging.getLogger(__name__)


class Retry(RuntimeError):
    """Raised by a job whose service fails for a while (the image service for
    a cover drawn after the article went out): it runs again by itself later."""


HEARTBEAT_SECONDS = 30
STALE_SECONDS = 300  # no heartbeat for this long: the worker is gone
POLL_SECONDS = 2.0
STOP_GRACE_SECONDS = 20  # on stop, how long the running jobs may take before they go back in the queue
DRAIN_MAX_SECONDS = 900  # on a restart for new settings, how long the running jobs may take
# Jobs that take up again where they were when queued again: a social video
# keeps the video service's job id (videos.make), so a restart for new
# settings does not wait for it and it is not paid twice.
RESUMABLE = {"video"}
# A job stopped by a model provider that is down runs again after 10, 20,
# 30... minutes, up to this many attempts (about 4 hours in all).
RETRY_AFTER = timedelta(minutes=10)
MAX_TRANSIENT_ATTEMPTS = 8
PRIORITY_PERSON = 10  # asked from the dashboard or the API
PRIORITY_TICK = 0

# kind -> fn(tenant, subject, args); raises on failure, may return what it
# produced (shown on the dashboard when the job ends).
Handlers = dict[str, Callable[[str, str, dict], dict | None]]


@dataclass(frozen=True)
class Job:
    id: int
    tenant_id: str
    kind: str
    subject: str
    args: dict
    attempts: int


def enqueue(db, tenant_id: str, kind: str, subject: str, args: dict | None = None,
            priority: int = PRIORITY_PERSON) -> int:
    """Queue a job and return its id. The same work already waiting (same
    kind and subject) is not queued twice: its id is returned instead."""
    with db.tenant(tenant_id) as s:
        lock(s, f"editor-queue:{tenant_id}")
        j = m.jobs.c
        waiting = s.execute(select(j.id).where(j.tenant_id == tenant_id, j.kind == kind, j.subject == subject,
                                               j.status == "queued")).scalars().first()
        if waiting is not None:
            return waiting
        now = datetime.now(UTC)
        return s.execute(insert(m.jobs).values(
            tenant_id=tenant_id, kind=kind, subject=subject, args=args or {}, status="queued", priority=priority,
            started_at=now, run_after=now, attempts=0, max_attempts=3,
        ).returning(j.id)).scalar_one()


def claim(db, worker: str, tenant_id: str | None = None) -> Job | None:
    """The next job to run, marked running; only of `tenant_id` if given."""
    if not db.sqlite:
        with db.engine.begin() as conn:
            r = conn.execute(text("SELECT * FROM editor.claim_job(:w, :stale, :t)"),
                             {"w": worker, "stale": STALE_SECONDS, "t": tenant_id}).first()
        return None if r is None else Job(r.id, r.tenant_id, r.kind, r.subject, r.args or {}, r.attempts)
    # SQLite: one tenant, and BEGIN IMMEDIATE already serialises the claim.
    with db.engine.begin() as conn:
        j = m.jobs.c
        now = datetime.now(UTC)
        busy = conn.execute(select(j.id).where(j.status == "running", j.heartbeat_at.is_not(None),
                                               j.heartbeat_at > now - timedelta(seconds=STALE_SECONDS))).first()
        if busy is not None:
            return None
        q = (select(m.jobs).join(m.tenants, m.tenants.c.tenant_id == m.jobs.c.tenant_id)
             .where(j.status == "queued", j.run_after <= now, m.tenants.c.active.is_(True)))
        if tenant_id is not None:
            q = q.where(j.tenant_id == tenant_id)
        r = conn.execute(q.order_by(j.priority.desc(), j.id).limit(1)).first()
        if r is None:
            return None
        conn.execute(update(m.jobs).where(j.id == r.id).values(
            status="running", started_at=now, heartbeat_at=now, worker=worker, attempts=r.attempts + 1, error=None,
            progress=None))
        return Job(r.id, r.tenant_id, r.kind, r.subject, r.args or {}, r.attempts + 1)


def heartbeat(db, job: Job) -> None:
    with db.tenant(job.tenant_id) as s:
        s.execute(update(m.jobs).where(m.jobs.c.id == job.id, m.jobs.c.status == "running")
                  .values(heartbeat_at=datetime.now(UTC)))


def finish(db, job: Job, error: str | None = None, result: dict | None = None) -> None:
    with db.tenant(job.tenant_id) as s:
        s.execute(update(m.jobs).where(m.jobs.c.id == job.id).values(
            status="failed" if error else "done", error=error, finished_at=datetime.now(UTC), result=result))


def later(db, job: Job, error: str, wait: timedelta) -> None:
    """Queue the job again after `wait`, keeping the reason it waits."""
    with db.tenant(job.tenant_id) as s:
        s.execute(update(m.jobs).where(m.jobs.c.id == job.id).values(
            status="queued", error=error, worker=None, run_after=datetime.now(UTC) + wait,
            max_attempts=max(job.attempts + 1, 3)))


def requeue_stale(db, stale_seconds: int = STALE_SECONDS) -> int:
    """Queue again (or fail, when no attempts are left) the jobs whose worker
    stopped sending heartbeats."""
    if not db.sqlite:
        with db.engine.begin() as conn:
            return conn.execute(text("SELECT editor.requeue_stale(:s)"), {"s": stale_seconds}).scalar_one()
    with db.engine.begin() as conn:
        j = m.jobs.c
        now = datetime.now(UTC)
        stale = conn.execute(select(j.id, j.attempts, j.max_attempts).where(
            j.status == "running", j.heartbeat_at.is_not(None),
            j.heartbeat_at < now - timedelta(seconds=stale_seconds))).all()
        for r in stale:
            again = r.attempts < r.max_attempts
            conn.execute(update(m.jobs).where(j.id == r.id).values(
                status="queued" if again else "failed", run_after=now, worker=None,
                finished_at=None if again else now,
                error="interrupted, queued again" if again else "interrupted: the worker stopped and no attempts are left"))
        return len(stale)


def run(db, job: Job, handlers: Handlers) -> bool:
    """Run one claimed job, refreshing its heartbeat meanwhile; True if it succeeded."""
    fn = handlers.get(job.kind)
    if fn is None:
        finish(db, job, f"no handler for job kind {job.kind!r}")
        return False
    from . import spikes

    if job.kind not in spikes.FREE_KINDS and spikes.paused(db, job.tenant_id):
        # Anomalous spending (spikes.py): the work waits until an operator resumes the newsroom.
        later(db, job, "paused: anomalous spending, waiting for «Riprendi» in /admin", spikes.PAUSE_RETRY)
        return False
    stop = threading.Event()

    def beat():
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                heartbeat(db, job)
            except Exception:
                log.exception("heartbeat of job %s failed", job.id)

    beater = threading.Thread(target=beat, name=f"heartbeat-{job.id}", daemon=True)
    beater.start()
    log.info("%s started for tenant %s (%s), attempt %d", job.kind, job.tenant_id, job.subject, job.attempts)
    started = time.monotonic()
    try:
        with acting_for(job.tenant_id), progress.running(db, job.tenant_id, job.id):
            result = fn(job.tenant_id, job.subject, job.args)
    except Exception as e:
        if (transient(e) or isinstance(e, Retry)) and job.attempts < MAX_TRANSIENT_ATTEMPTS:
            # The model provider is down for a while: the work waits and
            # runs again by itself, nobody has to press anything.
            log.warning("%s for tenant %s (%s) waits for the model: %s", job.kind, job.tenant_id, job.subject, e)
            later(db, job, f"{type(e).__name__}: {e}"[:500], RETRY_AFTER * job.attempts)
            return False
        log.exception("%s failed for tenant %s (%s)", job.kind, job.tenant_id, job.subject)
        finish(db, job, f"{type(e).__name__}: {e}"[:500])
        return False
    finally:
        stop.set()
        beater.join()
    finish(db, job, result=result if isinstance(result, dict) else None)
    log.info("%s done for tenant %s (%s) in %.0fs", job.kind, job.tenant_id, job.subject, time.monotonic() - started)
    return True


def run_next(db, handlers: Handlers, worker: str = "inline", tenant_id: str | None = None) -> bool:
    """Claim and run one job; False when nothing is ready."""
    job = claim(db, worker, tenant_id)
    if job is None:
        return False
    run(db, job, handlers)
    return True


def drain(db, handlers: Handlers, tenant_id: str | None = None, limit: int = 1000) -> int:
    """Run queued jobs, of one tenant if given, until none is ready (tests, `editor tick`)."""
    n = 0
    while n < limit and run_next(db, handlers, tenant_id=tenant_id):
        n += 1
    return n


def active_tenants(db) -> list[str]:
    # On PostgreSQL only active_tenants() reads across tenants.
    q = ("SELECT tenant_id FROM editor.tenants WHERE active ORDER BY tenant_id" if db.sqlite
         else "SELECT * FROM editor.active_tenants()")
    with db.engine.connect() as conn:
        return list(conn.execute(text(q)).scalars())


def enqueue_ticks(db, now: datetime | None = None) -> int:
    """Queue the hourly tick of every active tenant. A tick still waiting from
    the previous hour is not queued twice."""
    hour = (now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0)
    tenants = active_tenants(db)
    if not db.sqlite:  # the shared archive is read first, once for everyone
        enqueue(db, ARCHIVE, "archive", "hourly", {"queued_for": hour.isoformat()}, priority=PRIORITY_TICK + 1)
    for tenant in tenants:
        enqueue(db, tenant, "tick", "hourly", {"queued_for": hour.isoformat()}, priority=PRIORITY_TICK)
    return len(tenants)


def release(db, job: Job) -> None:
    """Back in the queue at once: the worker stops before the job ends. It
    runs again from the start on the next worker, without waiting for its
    heartbeat to grow stale."""
    with db.tenant(job.tenant_id) as s:
        s.execute(update(m.jobs).where(m.jobs.c.id == job.id, m.jobs.c.status == "running").values(
            status="queued", worker=None, run_after=datetime.now(UTC), attempts=max(0, job.attempts - 1),
            error="interrupted by a restart, queued again"))


class Worker:
    """`concurrency` threads that claim and run jobs, plus the clock that
    queues every tenant's tick at the start of each hour. SIGTERM and SIGINT
    stop the claims; the running jobs have STOP_GRACE_SECONDS to finish,
    then go back in the queue and the process exits, so a restart (an
    update) takes seconds, not minutes. A job cut short by a hard kill is
    queued again by requeue_stale."""

    def __init__(self, db, handlers: Handlers, concurrency: int = 1, name: str | None = None, hourly=None,
                 beat=None, every10=None):
        self.db = db
        self.beat = beat  # beat(state): "alive" every minute, for the host's watchdog (updates.heartbeat)
        self.hourly = hourly  # also run at the start of each hour (billing.lifecycle)
        self.every10 = every10  # and every ten minutes (spikes.watch)
        self.handlers = handlers
        self.concurrency = max(1, concurrency)
        self.name = name or f"{socket.gethostname()}:{os.getpid()}"
        self.stopping = threading.Event()
        self.draining = threading.Event()
        self.running: dict[int, Job] = {}

    def drain(self):
        """Take no new job and exit once the running ones have finished (at
        most DRAIN_MAX_SECONDS, then as on a stop): new settings of the
        panel restart the worker without cutting a draft short."""
        if not self.draining.is_set():
            log.info("restart asked: no new jobs, exiting when the running ones finish")
        self.draining.set()
        self._beat()

    def stop(self, *_):
        if not self.stopping.is_set():
            log.info("stopping: no new jobs, waiting for the running ones")
        self.stopping.set()

    def _loop(self, n: int):
        while not self.stopping.is_set() and not self.draining.is_set():
            busy = False
            try:
                job = claim(self.db, f"{self.name}/{n}")
                if job is not None:
                    busy = True
                    self.running[n] = job
                    try:
                        run(self.db, job, self.handlers)
                    finally:
                        self.running.pop(n, None)
            except Exception:
                log.exception("worker loop error")
            if not busy:
                self.stopping.wait(POLL_SECONDS)

    def _beat(self):
        if self.beat is None:
            return
        try:
            self.beat("stopping" if self.stopping.is_set() else "draining" if self.draining.is_set() else "running")
        except Exception:
            log.exception("heartbeat not written")

    def _clock(self):
        last_hour = last_ten = None
        while not self.stopping.is_set():
            self._beat()
            ten = datetime.now(UTC).replace(second=0, microsecond=0)
            ten = ten.replace(minute=ten.minute - ten.minute % 10)
            if self.every10 is not None and ten != last_ten:
                last_ten = ten
                try:
                    self.every10()
                except Exception:
                    log.exception("ten-minute task failed")
            try:
                requeue_stale(self.db)
                hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
                if hour != last_hour:
                    if self.hourly is not None:
                        try:
                            self.hourly()
                        except Exception:
                            log.exception("hourly task failed")
                    log.info("queued the tick of %d tenants", enqueue_ticks(self.db, hour))
                    last_hour = hour
            except Exception:
                log.exception("clock error")
            self.stopping.wait(60)

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        if self.db.sqlite:
            # The only worker of the file: what is "running" was cut short by its last stop.
            requeue_stale(self.db, 0)
        threads = [threading.Thread(target=self._clock, name="clock", daemon=True)]
        threads += [threading.Thread(target=self._loop, args=(n,), name=f"worker-{n}") for n in range(self.concurrency)]
        for t in threads:
            t.start()
        log.info("worker %s running with %d slots", self.name, self.concurrency)
        workers = threads[1:]
        drain_since = None
        while not self.stopping.wait(1):
            if self.draining.is_set():
                drain_since = drain_since or time.monotonic()
                left = list(self.running.values())
                if not any(t.is_alive() for t in workers) or time.monotonic() - drain_since > DRAIN_MAX_SECONDS \
                        or (left and all(j.kind in RESUMABLE for j in left)):
                    self.stop()
        self._beat()
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        for t in workers:
            t.join(max(0, deadline - time.monotonic()))
        left = list(self.running.values())
        for job in left:
            try:
                release(self.db, job)
                log.info("%s for tenant %s queued again: the worker is stopping", job.kind, job.tenant_id)
            except Exception:
                log.exception("job %s not released", job.id)
        if left:
            os._exit(0)  # the threads still inside a job would hold the process: their jobs are queued already
