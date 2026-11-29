"""The spending rules (Francesco, 2026-11-28: "non un tetto ... dobbiamo
rilevare i picchi anomali"): an hour far above the newsroom's usual pauses
its automatic work until «Riprendi»; videos people ask for are told, not
paused; one video at a time; no unlimited videos for a customer's newsroom; an
update keeps the article's first date; the evening analysis has a title of
its own."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import insert, select

from editor import billing, evening, models as m, publishing, queue, spikes, videos
from editor.db import Database

from conftest import set_plan
from test_videos import with_ideas


def spend(db, tenant, purpose, cost, at):
    with db.tenant(tenant) as s:
        s.execute(insert(m.llm_usage).values(tenant_id=tenant, purpose=purpose, model="x", cost=cost, at=at))


def usual(db, tenant, now):
    for h in range(2, 7 * 24, 6):  # about 0.10 $ an hour over the week
        spend(db, tenant, "draft", 0.6, now - timedelta(hours=h))


def test_an_anomalous_hour_pauses_the_automatic_work_until_resume(db, tenant):
    now = datetime.now(UTC)
    usual(db, tenant, now)
    admin = Database.from_url(db.admin_url)
    try:
        assert spikes.watch(db, admin, now=now) == []  # an ordinary hour
        spend(db, tenant, "draft", 3.0, now - timedelta(minutes=20))
        spend(db, tenant, "image", 1.5, now - timedelta(minutes=10))
        sent = []
        found = spikes.watch(db, admin, mail=lambda *a: sent.append(a), now=now)
        mine = [x for x in found if x["tenant_id"] == tenant]
        assert mine and mine[0]["paused"] and mine[0]["hour"] > 4 and list(mine[0]["by"])[0] == "draft"
        assert spikes.paused(db, tenant)
        assert spikes.watch(db, admin, now=now + timedelta(minutes=10)) == []  # told once

        # Automatic work waits, publishing goes on.
        ran = []
        handlers = {"auto": lambda *a: ran.append("auto") or {}, "publish": lambda *a: ran.append("publish") or {}}
        queue.enqueue(db, tenant, "auto", "site 1", {})
        queue.enqueue(db, tenant, "publish", "publication 1", {})
        while queue.run_next(db, handlers, tenant_id=tenant):
            pass
        assert ran == ["publish"]
        with db.tenant(tenant) as s:
            held = s.execute(select(m.jobs.c.status, m.jobs.c.error).where(m.jobs.c.kind == "auto")).one()
        assert held.status == "queued" and "Riprendi" in held.error

        assert any(r.tenant_id == tenant for r in spikes.spikes(admin))
        spikes.resume(admin, tenant, now=now)
        assert not spikes.paused(db, tenant)
        # The hour already spent is not counted again.
        assert spikes.watch(db, admin, now=now + timedelta(minutes=70)) == []
    finally:
        admin.engine.dispose()


def test_videos_people_asked_for_are_told_not_paused(db, tenant):
    now = datetime.now(UTC)
    usual(db, tenant, now)
    spend(db, tenant, "video", 6.0, now - timedelta(minutes=5))
    admin = Database.from_url(db.admin_url)
    try:
        found = [x for x in spikes.watch(db, admin, now=now) if x["tenant_id"] == tenant]
        assert found and not found[0]["paused"] and not spikes.paused(db, tenant)
    finally:
        admin.engine.dispose()


def test_one_video_at_a_time(db, tenant):
    _, ids = with_ideas(db, tenant)
    with db.tenant(tenant) as s:
        assert videos.busy(s, ids[0]) is None
        s.execute(m.videos.update().where(m.videos.c.id == ids[0]).values(status="making"))
    with db.tenant(tenant) as s:
        assert videos.busy(s, ids[1]) == "one"
        assert videos.busy(s, ids[0]) is None  # the same video asked again


def test_a_customer_newsroom_without_a_number_pays_videos_in_credits(db, tenant):
    with db.tenant(tenant) as s:
        assert videos.allowance(s)["included"] is None  # the operator's own newsroom: no limit
    admin = Database.from_url(db.admin_url)
    try:
        with admin.engine.begin() as conn:
            cid, _ = billing.upsert_customer(conn, {"kind": "company", "name": "Cliente", "email": "c@example.com"})
    finally:
        admin.engine.dispose()
    set_plan(db, tenant, customer_id=cid)
    with db.tenant(tenant) as s:
        assert videos.allowance(s) == {"included": 0, "used": 0, "left": 0}


def test_the_margin_of_the_credits():
    class Maker:
        seconds = 10

        def fit_seconds(self, s):
            return s

        def scene_seconds(self, s, n):
            return s // n

        def cost(self, s):
            return 0.05 * s

    # 100 credits at 1 cent: 1 € for a clip of 0.50 $ (and a voice when ffmpeg is there).
    x = videos.margin(Maker(), 100, 0.01, 10)
    assert 1.8 < x <= 2.0
    assert videos.margin(Maker(), 100, None, 10) is None


def test_an_update_keeps_the_first_date():
    first = "2026-11-28T07:03:10+00:00"
    pub = SimpleNamespace(payload={"jsonld": [{"datePublished": first, "dateModified": first}]},
                          published_at=datetime(2026, 11, 28, 7, 3, tzinfo=UTC))
    payload = {"jsonld": [{"datePublished": "2026-11-28T21:36:19+00:00", "dateModified": "x"}]}
    publishing.keep_date(payload, pub)
    assert payload["jsonld"][0]["datePublished"] == first and payload["jsonld"][0]["dateModified"] != "x"


def test_the_evening_analysis_has_a_title_of_its_own():
    piece = evening.PIECE["it"]
    assert evening.named("OpenAI contro Apple: la controcausa", piece) == \
        "Il Punto della Sera · OpenAI contro Apple: la controcausa"
    assert evening.named("Il Punto della Sera del 6 novembre", piece) == "Il Punto della Sera del 6 novembre"
