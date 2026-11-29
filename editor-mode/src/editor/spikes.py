"""Anomalous spending (Francesco, 2026-11-28: "non un tetto perchè se poi i
clienti aumentano ... invece dobbiamo rilevare i picchi anomali").

Every ten minutes the worker compares, newsroom by newsroom, what was spent
in the last hour (every model call, cover, clip and voice in llm_usage)
with the usual hourly spending of the last seven days. No fixed cap: the
usual grows with the newsroom. A spike is an hour that costs more than
FACTOR times the usual and more than FLOOR_USD (so that a newsroom that
usually spends nothing is not stopped by one article).

On a spike:
- the newsroom's automatic work that spends (articles, translations,
  covers, video ideas, the evening analysis...) waits: its jobs are queued
  again every PAUSE_RETRY until an operator presses «Riprendi» in /admin;
  publishing, updates of published articles and the hourly tick go on;
- a spike made of social videos only, asked by people and paid in credits,
  does not stop anything: it is told, not paused;
- the operators get an email and /admin shows the newsroom in red with the
  numbers and the steps that spent the most.

«Riprendi» clears the pause; the hour already spent is not counted again
(the window starts from the resume)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update

from . import models as m

log = logging.getLogger(__name__)

WINDOW = timedelta(hours=1)
BASE_DAYS = 7
FACTOR = 3.0
FLOOR_USD = 2.0
PAUSE_RETRY = timedelta(minutes=30)
PEOPLE = ("video", "video_voice")  # asked by a person and paid in credits: told, never paused
FREE_KINDS = {"publish", "change", "tick"}  # they spend nothing on models: never held


def measure(db, tenant_id: str, now: datetime | None = None, since: datetime | None = None) -> dict:
    """What the newsroom spent in the last hour (from `since` when later),
    by step, and its usual hourly spending of the last BASE_DAYS days."""
    now = now or datetime.now(UTC)
    start = max(now - WINDOW, since) if since else now - WINDOW
    u = m.llm_usage.c
    with db.tenant(tenant_id) as s:
        by = {p: float(c or 0) for p, c in s.execute(
            select(u.purpose, func.sum(u.cost)).where(u.at >= start, u.at <= now).group_by(u.purpose)).all()}
        before = float(s.execute(select(func.coalesce(func.sum(u.cost), 0)).where(
            u.at >= now - timedelta(days=BASE_DAYS), u.at < now - WINDOW)).scalar() or 0)
    hours = BASE_DAYS * 24 - 1
    return {"hour": round(sum(by.values()), 4), "usual": round(before / hours, 4),
            "by": dict(sorted(((k, round(v, 4)) for k, v in by.items() if v), key=lambda x: -x[1]))}


def is_spike(x: dict) -> bool:
    return x["hour"] > max(FACTOR * x["usual"], FLOOR_USD)


def only_people(x: dict) -> bool:
    """The hour without the videos people asked for is not a spike."""
    rest = x["hour"] - sum(v for k, v in x["by"].items() if k in PEOPLE)
    return not rest > max(FACTOR * x["usual"], FLOOR_USD)


def watch(db, admin, mail=None, public_url: str = "", now: datetime | None = None) -> list[dict]:
    """Run every ten minutes by the worker. Returns the spikes found."""
    from . import accounts
    from .queue import active_tenants
    from .repo import ARCHIVE

    now = now or datetime.now(UTC)
    tn = m.tenants
    with admin.engine.connect() as conn:
        rows = {r.tenant_id: r for r in conn.execute(select(
            tn.c.tenant_id, tn.c.name, tn.c.spend_paused_at, tn.c.spend_resumed_at, tn.c.spend_told_at)).all()}
    found = []
    for tid in [*active_tenants(db), *([] if db.sqlite else [ARCHIVE])]:
        r = rows.get(tid)
        if r is None or r.spend_paused_at is not None:
            continue
        if r.spend_told_at is not None and now - _aware(r.spend_told_at) < WINDOW:
            continue  # told within the hour: once is enough
        x = measure(db, tid, now, _aware(r.spend_resumed_at) if r.spend_resumed_at else None)
        if not is_spike(x):
            continue
        pause = not only_people(x)
        found.append({"tenant_id": tid, "name": r.name, "paused": pause, **x})
        with admin.engine.begin() as conn:
            conn.execute(update(tn).where(tn.c.tenant_id == tid).values(
                spend_told_at=now, spend_spike={**x, "at": now.isoformat(), "paused": pause},
                **({"spend_paused_at": now} if pause else {})))
        log.warning("spending spike in %s: %.2f USD in the last hour, usually %.2f (%s)", tid, x["hour"],
                    x["usual"], "paused" if pause else "told")
        if mail is None:
            continue
        link = f"{public_url.rstrip('/')}/admin/newsrooms/{tid}" if public_url else f"/admin/newsrooms/{tid}"
        steps = ", ".join(f"{k} {v:.2f} $" for k, v in list(x["by"].items())[:5])
        body = (f"Spesa anomala nella redazione {r.name} ({tid}): {x['hour']:.2f} $ nell'ultima ora, di solito "
                f"{x['usual']:.2f} $ l'ora.\nPassi che hanno speso di più: {steps}.\n\n"
                + ("Il lavoro automatico che spende (articoli, traduzioni, copertine, idee video) è in pausa "
                   "finché non premi «Riprendi» nella pagina della redazione:" if pause else
                   "Sono video chiesti dalle persone e pagati in crediti: nulla è stato fermato. Controlla qui:")
                + f"\n\n{link}\n")
        for op in accounts.operators(admin):
            try:
                mail(op.email, f"Redazia: spesa anomala in {r.name}", body)
            except Exception:
                log.exception("spike email to %s not sent", op.email)
    return found


def _aware(x: datetime) -> datetime:
    return x if x.tzinfo else x.replace(tzinfo=UTC)


def paused(db, tenant_id: str) -> bool:
    """Is the newsroom's automatic spending paused by a spike?"""
    with db.tenant(tenant_id) as s:
        return s.execute(select(m.tenants.c.spend_paused_at).where(m.tenants.c.tenant_id == tenant_id)).scalar() \
            is not None


def resume(admin, tenant_id: str, now: datetime | None = None) -> None:
    """«Riprendi» in /admin: the automatic work goes on; the spike is not counted again."""
    with admin.engine.begin() as conn:
        conn.execute(update(m.tenants).where(m.tenants.c.tenant_id == tenant_id).values(
            spend_paused_at=None, spend_resumed_at=now or datetime.now(UTC)))


def spikes(admin, days: int = 2) -> list:
    """The newsrooms paused, or told of a spike in the last `days` days, for /admin."""
    tn = m.tenants
    since = datetime.now(UTC) - timedelta(days=days)
    with admin.engine.connect() as conn:
        return conn.execute(select(tn.c.tenant_id, tn.c.name, tn.c.spend_paused_at, tn.c.spend_spike,
                                   tn.c.spend_told_at).where(
            (tn.c.spend_paused_at.is_not(None)) | (tn.c.spend_told_at >= since)).order_by(tn.c.name)).all()
