"""The newsroom's own thinking (Francesco 2026-12-16): an editorial line the
AI director writes and makes evolve saying why, the positions it takes and
keeps, and its view on the few stories a day that deserve one, apart from
the facts."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import respx
from sqlalchemy import insert, select, update

from editor import autopilot as ap, drafts, line, models as m, profile as prof
from editor.core_client import CoreClient

from conftest import set_plan
from github_fake import FakeGitHub
from test_drafts import accepted_proposal, chat
from test_publishing import _send, _target
from test_ui import logged_in

CORE = "http://core.test/v1/llm/chat"
LINE = ("Guardiamo la tecnologia dalla parte di chi la usa: la rete come servizio pubblico, scettici sulle "
        "promesse senza date e senza cifre, attenti a lavoro e privacy. Chiediamo conto degli annunci: "
        "quando un'azienda o un governo promette, torniamo a vedere se ha mantenuto.")


class Core:
    """A model answering chat_json with the values given, one after the other."""

    def __init__(self, *values):
        self.values, self.prompts = list(values), []

    def chat_json(self, system, user, validate, **kw):
        self.prompts.append((system, user))
        return validate(self.values.pop(0)), []


def newsroom(db, tenant, **line_settings):
    pid, cited = accepted_proposal(db, tenant)
    set_plan(db, tenant, autopilot=True)
    with db.tenant(tenant) as s:
        site_id = s.execute(select(m.proposals.c.site_id).where(m.proposals.c.id == pid)).scalar()
        assert ap.save(s, site_id, {**ap.DEFAULTS, "enabled": True})
        assert line.save(s, site_id, line_settings.pop("text", LINE), True, True, line_settings.pop("per_day", 2))
    return site_id, pid, cited


def body(db, tenant, site_id):
    with db.tenant(tenant) as s:
        return prof.approved_profile(s, site_id).body


def another(db, tenant, pid) -> int:
    """A second accepted proposal like `pid`, with the same news."""
    with db.tenant(tenant) as s:
        row = dict(s.execute(select(m.proposals).where(m.proposals.c.id == pid)).one()._mapping)
        cited = list(s.execute(select(m.proposal_citations.c.item_id).where(
            m.proposal_citations.c.proposal_id == pid)).scalars())
        row = {k: v for k, v in row.items() if k not in ("id", "created_at", "updated_at")}
        new = s.execute(insert(m.proposals).values({**row, "title": "Altra notizia sulla fibra", "basis": {}})
                        .returning(m.proposals.c.id)).scalar_one()
        s.execute(insert(m.proposal_citations).values(
            [{"tenant_id": tenant, "proposal_id": new, "item_id": i} for i in cited]))
    return new


def test_the_newsroom_gives_its_view_on_few_stories_a_day(db, tenant):
    site_id, pid, _ = newsroom(db, tenant, per_day=1)
    core = Core({"view": True, "point": "La rete pubblica va misurata sulle case davvero collegate."})
    assert line.wanted(db, tenant, pid, core) == "La rete pubblica va misurata sulle case davvero collegate."
    system, prompt = core.prompts[0]
    assert "Only a few stories a day" in system and "Never for an accident" in system
    assert LINE in prompt and "Views still to give today: 1" in prompt
    with db.tenant(tenant) as s:
        basis = s.execute(select(m.proposals.c.basis).where(m.proposals.c.id == pid)).scalar()
    assert basis["view_on"] == datetime.now(UTC).date().isoformat()
    # Written again, the same point: nothing asked.
    assert line.wanted(db, tenant, pid, Core()) == basis["view_point"]
    # The day's view is given: the next story is not even looked at.
    other = another(db, tenant, pid)
    quiet = Core()
    assert line.wanted(db, tenant, other, quiet) is None and quiet.prompts == []
    # Once that story's article is discarded, its place is free again.
    with db.tenant(tenant) as s:
        s.execute(insert(m.drafts).values(tenant_id=tenant, proposal_id=pid, site_id=site_id, version=1, title="x",
                                          body_md="x", status="rejected", decided_by="test", generated_by="model"))
    assert line.wanted(db, tenant, other, Core({"view": False, "point": None})) is None
    # Off, or without the automatic newsroom: no view.
    with db.tenant(tenant) as s:
        line.save(s, site_id, LINE, True, False, 1)
    assert line.wanted(db, tenant, another(db, tenant, pid), Core()) is None


def _article(cited, opinion):
    return json.dumps({
        "title": "Bari cablata in fibra: la rete è completa", "subtitle": "La rete di Open Fiber copre la città",
        "sections": [{"heading": None, "claims": [
            {"text": "A Bari la rete in fibra fino a casa di Open Fiber è stata completata.", "sources": [cited[0]]},
            {"text": "La copertura riguarda 120.000 unità immobiliari.", "sources": [cited[0]]},
            {"text": "Il cantiere è durato 18 mesi.", "sources": [cited[0]]}]}],
        "opinion": opinion})


def _write(db, tenant, pid, answer):
    asked = []

    def reply(request):
        asked.append(json.loads(request.content)["messages"])
        return chat(answer)

    with respx.mock() as router:
        router.post(CORE).mock(side_effect=reply)
        did = drafts.write_draft(db, tenant, pid, CoreClient("http://core.test", "tok"), None)
    return did, asked


def test_the_view_is_written_apart_from_the_facts_and_its_positions_kept(db, tenant):
    site_id, pid, cited = newsroom(db, tenant)
    with db.tenant(tenant) as s:
        s.execute(update(m.proposals).where(m.proposals.c.id == pid).values(
            basis={"view_on": "2026-12-16", "view_point": "Contano le case collegate, non quelle raggiunte."}))
    did, asked = _write(db, tenant, pid, _article(cited, {
        "claims": [{"text": "Per noi il dato che conta sono le case davvero collegate.", "sources": [cited[0]]},
                   {"text": "Una rete completa vale quanto chi la usa, e lo chiederemo.", "sources": [cited[0]]}],
        "positions": [{"subject": "Fibra a Bari", "stance": "La rete va misurata sulle case collegate.",
                       "changes": None}]}))
    prompt = asked[0][-1]["content"]
    assert "Contano le case collegate" in prompt and LINE in prompt and '"opinion"' in prompt
    with db.tenant(tenant) as s:
        d = s.execute(select(m.drafts).where(m.drafts.c.id == did)).one()
        claims = drafts.stored_claims(s, did)
    assert claims[-1]["section"] == "Il parere della redazione" and claims[0]["section"] is None
    assert "## Il parere della redazione" in d.body_md
    assert d.seo["opinion"]["positions"][0]["subject"] == "Fibra a Bari"
    # The editor-in-chief reads the view as an opinion, against the line.
    check = line.check_lines(body(db, tenant, site_id), d)
    assert LINE in check[0] and "declared opinion" in check[-1]
    assert line.check_lines(body(db, tenant, site_id), SimpleNamespace(seo={}, title=d.title, language="it")) == []
    # Approved, the position becomes the newsroom's.
    assert not line.active(body(db, tenant, site_id))
    assert drafts.decide(db, tenant, did, True, ap.AUTO)
    first = line.active(body(db, tenant, site_id))
    assert [p["stance"] for p in first] == ["La rete va misurata sulle case collegate."]
    assert first[0]["draft_id"] == did

    # The next view on the subject gets it, and says plainly when it changes its mind.
    other = another(db, tenant, pid)
    with db.tenant(tenant) as s:
        s.execute(update(m.proposals).where(m.proposals.c.id == other).values(
            basis={"view_on": "2026-12-17", "view_point": "Ci eravamo sbagliati sulle case collegate."}))
    did2, asked = _write(db, tenant, other, _article(cited, {
        "claims": [{"text": "Avevamo scritto che contavano le case collegate; oggi guardiamo anche la velocità.",
                    "sources": [cited[0]]},
                   {"text": "Una rete completa resta un buon inizio.", "sources": [cited[0]]}],
        "positions": [{"subject": "Fibra a Bari", "stance": "Contano case collegate e velocità reale.",
                       "changes": first[0]["id"]}]}))
    assert f"[{first[0]['id']}]" in asked[0][-1]["content"] and "Fibra a Bari" in asked[0][-1]["content"]
    drafts.decide(db, tenant, did2, True, ap.AUTO)
    st = line.state(body(db, tenant, site_id))
    assert [p["status"] for p in st["positions"]] == ["active", "changed"]
    assert st["positions"][1]["changed_by"] == st["positions"][0]["id"]


def test_a_view_cut_out_leaves_no_position_and_none_without_a_view(db, tenant):
    site_id, pid, cited = newsroom(db, tenant)
    # No view asked: the writer is not told about it, and nothing is kept.
    did, asked = _write(db, tenant, pid, _article(cited, None))
    assert '"opinion"' not in asked[0][-1]["content"]
    drafts.decide(db, tenant, did, True, ap.AUTO)
    assert line.active(body(db, tenant, site_id)) == []
    # A view whose sentences were all cut by the editor-in-chief leaves no position either.
    other = another(db, tenant, pid)
    with db.tenant(tenant) as s:
        s.execute(update(m.proposals).where(m.proposals.c.id == other).values(
            basis={"view_on": "2026-12-16", "view_point": "Contano le case collegate."}))
    did2, _ = _write(db, tenant, other, _article(cited, {
        "claims": [{"text": "Per noi contano le case collegate.", "sources": [cited[0]]},
                   {"text": "Lo chiederemo.", "sources": [cited[0]]}],
        "positions": [{"subject": "Fibra a Bari", "stance": "La rete va misurata sulle case collegate."}]}))
    with db.tenant(tenant) as s:
        s.execute(m.draft_claims.delete().where(m.draft_claims.c.draft_id == did2,
                                                m.draft_claims.c.section == "Il parere della redazione"))
    drafts.decide(db, tenant, did2, True, ap.AUTO)
    assert line.active(body(db, tenant, site_id)) == []


NOW = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)  # a Monday


def test_the_director_writes_the_line_makes_it_evolve_and_the_owner_undoes(db, tenant):
    site_id, _pid, _ = newsroom(db, tenant, text="")
    new = LINE + " Ci interessano le reti pubbliche più dei singoli prodotti."
    core = Core({"change": True, "text": LINE, "why": None})
    entry = line.review(db, tenant, site_id, core, NOW)
    assert entry["by"] == line.BY_DIRECTOR and entry["before"] == "" and entry["after"] == LINE
    assert "(none yet)" in core.prompts[0][1]
    assert line.state(body(db, tenant, site_id))["text"] == LINE
    # Once a week.
    assert line.review(db, tenant, site_id, Core(), NOW + timedelta(hours=3)) is None
    # The next week: changed, with its reason for the readers.
    core = Core({"change": True, "text": new, "why": "Abbiamo scritto spesso di reti pubbliche: ora lo diciamo."})
    entry = line.review(db, tenant, site_id, core, NOW + timedelta(days=7))
    assert entry["why"].startswith("Abbiamo scritto spesso")
    assert line.since(body(db, tenant, site_id), NOW + timedelta(days=6)) == [entry]
    # A week with nothing new: it stays.
    assert line.review(db, tenant, site_id, Core({"change": False}), NOW + timedelta(days=14)) is None
    assert line.state(body(db, tenant, site_id))["text"] == new
    # The owner switches the evolution off: Mondays pass it by; undo brings the line back.
    with db.tenant(tenant) as s:
        line.save(s, site_id, new, False, True, 2)
        assert line.undo(s, site_id)
    assert line.review(db, tenant, site_id, Core(), NOW + timedelta(days=21)) is None
    assert line.state(body(db, tenant, site_id))["text"] == LINE
    # A line too short is refused.
    with db.tenant(tenant) as s:
        try:
            line.save(s, site_id, "breve", True, True, 2)
        except ValueError:
            pass
        else:
            raise AssertionError("a line of five characters was saved")


def test_the_line_goes_out_with_the_articles_on_the_site(db, tenant, monkeypatch):
    from test_publishing import approved_draft

    did, site_id = approved_draft(db, tenant)
    with db.tenant(tenant) as s:
        line.save(s, site_id, LINE, True, True, 2)
    target = _target(db, tenant, site_id, monkeypatch)
    gh = FakeGitHub({"README.md": "sito", "src/data/redazia-line.json": "{}\n"})
    gh.checks["*"] = ["success"]
    _pid, out = _send(db, tenant, did, target, "publish", gh)
    assert out["status"] == "published", out
    doc = json.loads(gh.text("src/data/redazia-line.json"))
    lang = doc["language"]
    assert doc["line"][lang]["text"] == LINE and doc["line"][lang]["fixed"] == line.FIXED[lang]
    assert doc["heading"]["it"] == "Il parere della redazione"


def test_a_repository_without_the_line_file_is_left_as_it_is(db, tenant, monkeypatch):
    from test_publishing import approved_draft

    did, site_id = approved_draft(db, tenant)
    with db.tenant(tenant) as s:
        line.save(s, site_id, LINE, True, True, 2)
    target = _target(db, tenant, site_id, monkeypatch)
    gh = FakeGitHub({"README.md": "sito"})
    gh.checks["*"] = ["success"]
    _pid, out = _send(db, tenant, did, target, "publish", gh)
    assert out["status"] == "published" and "src/data/redazia-line.json" not in gh.files()


def test_the_panel_shows_the_line_and_its_positions(db, tenant):
    site_id, _pid, _ = newsroom(db, tenant)
    c = logged_in(db, tenant, "owner")
    page = c.get("/site?tab=auto").text
    assert "Linea editoriale e parere della redazione" in page and "Ancora nessuna" in page
    r = c.post(f"/ui/sites/{site_id}/line", data={"action": "review"}, follow_redirects=False)
    assert r.status_code == 303
    with db.tenant(tenant) as s:
        jobs = s.execute(select(m.jobs.c.kind, m.jobs.c.args).where(m.jobs.c.kind == "line")).all()
    assert jobs and jobs[0].args["action"] == "review"
    r = c.post(f"/ui/sites/{site_id}/line", data={"action": "save", "text": LINE + " Nuova frase.", "evolve": "1",
                                                  "opinions": "1", "per_day": "3"}, follow_redirects=False)
    assert r.status_code == 303
    st = line.state(body(db, tenant, site_id))
    assert st["text"].endswith("Nuova frase.") and st["per_day"] == 3 and st["by"] == line.BY_OWNER


def test_the_evening_analysis_follows_the_line_and_leaves_its_positions(db, tenant, monkeypatch):
    import re
    import socket

    from editor import evening as ev
    from test_evening import _day
    from test_publishing import public_resolver

    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _dids, _target_id = _day(db, tenant)
    set_plan(db, tenant, autopilot=True)
    with db.tenant(tenant) as s:
        assert ap.save(s, site_id, {**ap.DEFAULTS, "enabled": True})
        assert line.save(s, site_id, LINE, True, True, 2)
        assert ev.save(s, site_id, {"enabled": True, "hour": 21, "min_articles": 3})
    asked = []

    def answer(request):
        msgs = json.loads(request.content)["messages"]
        asked.append(msgs)
        ids = [int(x) for x in re.findall(r"^\[(\d+)\]", msgs[-1]["content"], re.M)]
        return chat(json.dumps({"title": "Bari chiude la rete in fibra", "subtitle": "Tre fasi in un giorno",
                                "sections": [{"heading": None, "claims": [
                                    {"text": "A Bari la rete in fibra è completa.", "sources": ids[:1]},
                                    {"text": "Le fasi del giorno raccontano lo stesso cantiere.", "sources": ids},
                                    {"text": "I lavori sono finiti.", "sources": ids[-1:]}]}],
                                "positions": [{"subject": "Reti pubbliche", "stance": "Una rete finita va giudicata "
                                               "da chi la usa.", "changes": None}]}))

    with respx.mock() as router:
        router.post(CORE).mock(side_effect=answer)
        did = ev.write(db, tenant, site_id, CoreClient("http://core.test", "tok"), datetime.now(UTC), "Europe/Rome")
    assert LINE in asked[0][-1]["content"] and "change its mind" in asked[0][-1]["content"]
    with db.tenant(tenant) as s:
        d = s.execute(select(m.drafts).where(m.drafts.c.id == did)).one()
    assert d.seo["opinion"] == {"evening": True, "positions": [
        {"subject": "Reti pubbliche", "stance": "Una rete finita va giudicata da chi la usa.", "changes": None}]}
    assert "we wrote that" in line.check_lines(body(db, tenant, site_id), d, evening=True)[-1]
    drafts.decide(db, tenant, did, True, ap.AUTO)
    assert [p["subject"] for p in line.active(body(db, tenant, site_id))] == ["Reti pubbliche"]


def test_a_newsroom_without_a_line_gets_one_by_itself_once_a_day(db, tenant):
    from types import SimpleNamespace as NS

    from editor.schedule import Runner

    site_id, _pid, _ = newsroom(db, tenant, text="")
    with db.tenant(tenant) as s:  # the view off, as after the update: the line is written all the same
        line.save(s, site_id, "", True, False, 2)
    runner = NS(db=db, core_for=lambda t: object())
    done = []
    Runner.first_line(runner, tenant, NOW, "Europe/Rome", done)
    Runner.first_line(runner, tenant, NOW + timedelta(hours=1), "Europe/Rome", done)
    with db.tenant(tenant) as s:
        jobs = s.execute(select(m.jobs.c.args).where(m.jobs.c.kind == "line")).scalars().all()
    assert done == ["line"] and [j["action"] for j in jobs] == ["review"]
    # The next day, still without a line, it tries again; once written, never again.
    Runner.first_line(runner, tenant, NOW + timedelta(days=1), "Europe/Rome", done)
    assert done == ["line", "line"]
    with db.tenant(tenant) as s:
        line.save(s, site_id, LINE, True, False, 2)
    Runner.first_line(runner, tenant, NOW + timedelta(days=2), "Europe/Rome", done)
    assert done == ["line", "line"]
    # A model that fails says so instead of "the line stays as it is".
    from editor.core_client import CoreError

    class Broken:
        def chat_json(self, *a, **kw):
            raise CoreError("invalid JSON from model")

    with db.tenant(tenant) as s:
        line.save(s, site_id, "", True, False, 2)
    try:
        line.review(db, tenant, site_id, Broken(), NOW, force=True)
    except CoreError:
        pass
    else:
        raise AssertionError("a failed forced review was silent")
    assert line.review(db, tenant, site_id, Broken(), NOW) is None
