"""The newsroom's own thinking (Francesco 2026-12-16: "vogliamo osare ancora
di più? Come potremmo rendere ancora più indipendente la redazione?").

Three pieces, with the automatic newsroom:

- The EDITORIAL LINE: a short public text that says how the newsroom looks
  at the news and what it cares about. The owner writes it, or the AI
  director writes the first one from the brief. Once a week (Monday, with
  the rubrics) the director may make it evolve, from the positions it took
  in the week, and says why in one sentence for the readers: every change is
  logged, published on the site with the line, and undone by the owner.
- The POSITIONS taken: every "parere" and every evening analysis leaves one
  to three positions (a subject and the newsroom's stance on it). The next
  opinion on a subject gets them: it stays consistent, or says plainly that
  the newsroom changes its mind and why, and the old position is marked as
  changed. Positions count only once their article is approved.
- THE NEWSROOM'S VIEW ("Il parere della redazione"): an opinion section at
  the end of an article, separate from the facts and under its own heading,
  on at most `per_day` stories a day (2). The newsroom picks them itself,
  before the article is written: only a story on which, by its line, it has
  a point of its own (a short look, `wanted`). Every sentence of the view
  still cites the facts it rests on and adds none; the AI editor-in-chief
  reads it against the line and the positions.

What never changes, whatever the line says (FIXED): no fact without a
source, opinions always labelled, the AI label, the publishers' reservations
and the spending limits. The owner can change or undo the line, remove a
position and switch each piece off: the human director keeps the last word.

State in the profile's settings, `line`: text, by, at, evolve, opinions,
per_day, week (the Monday already reviewed), log (latest first: at, by,
before, after, why), positions (latest first: id, at, subject, stance,
draft_id, title, status active|changed, changed_by, changed_at) and
translations {language: {text, why, of}} (`of`: the `at` of the text
translated).
"""

from __future__ import annotations

import copy
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from . import models as m
from . import usage
from .core_client import CoreClient, CoreError
from .text import tokens

log = logging.getLogger(__name__)

BY_DIRECTOR = "direttore AI"
BY_OWNER = "redazione"
HEADING = {"it": "Il parere della redazione", "en": "The newsroom's view", "de": "Die Meinung der Redaktion",
           "fr": "L'avis de la rédaction", "es": "La opinión de la redacción"}
FIXED = {
    "it": ["Nessun fatto senza una fonte citata.",
           "Le opinioni stanno solo sotto «Il parere della redazione» o nell'analisi della sera, mai nei fatti.",
           "Ogni articolo dichiara che è scritto dall'intelligenza artificiale.",
           "Quando la redazione cambia idea lo scrive."],
    "en": ["No fact without a cited source.",
           "Opinions appear only under \"The newsroom's view\" or in the evening analysis, never in the facts.",
           "Every article says it was written by artificial intelligence.",
           "When the newsroom changes its mind, it says so."],
    "de": ["Keine Tatsache ohne genannte Quelle.",
           "Meinungen stehen nur unter „Die Meinung der Redaktion“ oder in der Abendanalyse, nie bei den Fakten.",
           "Jeder Artikel sagt, dass er von künstlicher Intelligenz geschrieben wurde.",
           "Wenn die Redaktion ihre Meinung ändert, sagt sie es."],
    "fr": ["Aucun fait sans source citée.",
           "Les opinions ne figurent que sous « L'avis de la rédaction » ou dans l'analyse du soir, jamais dans les faits.",
           "Chaque article indique qu'il a été écrit par une intelligence artificielle.",
           "Quand la rédaction change d'avis, elle le dit."],
    "es": ["Ningún hecho sin una fuente citada.",
           "Las opiniones solo aparecen bajo «La opinión de la redacción» o en el análisis de la noche, nunca en los hechos.",
           "Cada artículo dice que lo escribió la inteligencia artificial.",
           "Cuando la redacción cambia de opinión, lo dice."],
}
# Off until the owner switches it on: a newsroom that starts giving opinions is the owner's choice.
DEFAULTS = {"text": "", "by": None, "at": None, "evolve": True, "opinions": False, "per_day": 2, "week": None,
            "log": [], "positions": [], "translations": {}}
PER_DAY_MAX = 3
TEXT_MIN, TEXT_MAX = 200, 2500  # characters of the line
POSITIONS = 80  # kept, the latest first
IN_PROMPT = 12  # given to a writer: those on the story's subject first, then the latest
LOG = 10
PUBLIC_POSITIONS = 40
# Proposals of these formats bring several items together by design, or were asked for by a person.
SKIP = ("evening", "request", "menu", "recipe")
WEEK = timedelta(days=7)


def state(body: dict | None) -> dict:
    st = dict(((body or {}).get("settings") or {}).get("line") or {})
    out = {**copy.deepcopy(DEFAULTS), **st}
    out["per_day"] = max(0, min(PER_DAY_MAX, int(out.get("per_day") or 0)))
    return out


def _auto_on(body: dict | None) -> bool:
    from .autopilot import settings_of

    return bool(settings_of(body)["enabled"])


def opinions_on(body: dict | None) -> bool:
    """Whether the newsroom writes its view on a few stories a day: with the
    automatic newsroom, the switch on and at least one a day."""
    st = state(body)
    return bool(body) and _auto_on(body) and bool(st["opinions"]) and st["per_day"] > 0


def language_of(body: dict | None) -> str:
    lang = ((body or {}).get("language") or "it")[:2].lower()
    return lang if lang in HEADING else "en"


def heading(language: str | None) -> str:
    return HEADING.get((language or "")[:2].lower(), HEADING["en"])


def is_heading(text: str | None) -> bool:
    low = (text or "").strip().casefold()
    return any(low == h.casefold() for h in HEADING.values())


# --- the positions ------------------------------------------------------------------


def active(body: dict | None) -> list[dict]:
    return [p for p in state(body)["positions"] if p.get("status", "active") == "active"]


def relevant(body: dict | None, subject: str, n: int = IN_PROMPT) -> list[dict]:
    """The newsroom's positions a writer must keep in mind: those sharing
    words with `subject` first (most words first), then the latest."""
    words = set(tokens(subject or ""))
    mine = active(body)
    scored = sorted(((len(words & set(tokens(f"{p.get('subject', '')} {p.get('stance', '')}"))), i, p)
                     for i, p in enumerate(mine)), key=lambda x: (-x[0], x[1]))
    near = [p for k, _, p in scored if k > 0][: n * 2 // 3]
    rest = [p for p in mine if p not in near][: n - len(near)]
    return near + rest


def _position_lines(positions: list[dict]) -> list[str]:
    return [f"[{p['id']}] {str(p.get('at') or '')[:10]} {p.get('subject')}: {p.get('stance')}" for p in positions]


def line_lines(body: dict | None, subject: str = "") -> list[str]:
    """The line and the positions, for a prompt; nothing when there are none."""
    st = state(body)
    out = []
    if st["text"].strip():
        out.append(f"Editorial line of the newsroom: {st['text'].strip()}")
    pos = relevant(body, subject)
    if pos:
        out.append("Positions the newsroom has taken (id, date, subject: stance):")
        out += _position_lines(pos)
    return out


def parse_positions(value, known: set[int]) -> list[dict]:
    """The positions a writer took, checked: at most three, each with a
    subject and a stance, `changes` an id of a position given to it."""
    out = []
    for p in value if isinstance(value, list) else []:
        if not isinstance(p, dict):
            continue
        subject = " ".join(str(p.get("subject") or "").split())[:80]
        stance = " ".join(str(p.get("stance") or "").split())[:300]
        if len(subject) < 3 or len(stance) < 10:
            continue
        try:
            changes = int(p["changes"]) if p.get("changes") is not None else None
        except (TypeError, ValueError):
            changes = None
        out.append({"subject": subject, "stance": stance, "changes": changes if changes in known else None})
    return out[:3]


POSITIONS_FORMAT = (
    '"positions": [{"subject": "<what the stance is about, 2-6 words>", "stance": "<the newsroom\'s stance in '
    'one sentence>", "changes": <the id of a listed position this one replaces, when the newsroom changes its '
    'mind; else null>}]')


def remember(s, draft) -> int:
    """The positions of an approved draft become the newsroom's: a position
    it changes is marked as changed. Returns how many were added. A view
    the editor-in-chief cut out entirely leaves none."""
    from .drafts import stored_claims

    taken = ((draft.seo or {}).get("opinion") or {}).get("positions") or []
    if not taken or draft.translation_of is not None:
        return 0
    if not (draft.seo or {}).get("opinion", {}).get("evening") and not any(
            is_heading(c["section"]) for c in stored_claims(s, draft.id)):
        return 0
    added = 0

    def change(st: dict) -> None:
        nonlocal added
        pos = list(st["positions"])
        if any(p.get("draft_id") == draft.id for p in pos):
            return
        now = datetime.now(UTC).isoformat()
        top = max((int(p.get("id") or 0) for p in pos), default=0)
        new = []
        for x in taken:
            top += 1
            new.append({"id": top, "at": now, "subject": x["subject"], "stance": x["stance"], "draft_id": draft.id,
                        "title": draft.title, "status": "active"})
            if x.get("changes") is not None:
                for p in pos:
                    if p.get("id") == x["changes"] and p.get("status", "active") == "active":
                        p.update(status="changed", changed_by=top, changed_at=now)
        added = len(new)
        st["positions"] = (list(reversed(new)) + pos)[:POSITIONS]

    _edit(s, draft.site_id, change)
    return added


def forget(s, site_id: int, position_id: int) -> bool:
    """The owner takes a position away: the newsroom no longer holds it."""
    hit = False

    def change(st: dict) -> None:
        nonlocal hit
        kept = [p for p in st["positions"] if p.get("id") != position_id]
        hit = len(kept) != len(st["positions"])
        st["positions"] = kept

    _edit(s, site_id, change)
    return hit


# --- the newsroom's view ---------------------------------------------------------------


PICK_SYSTEM = (
    "You are the editorial director of a news site. Before a story is written you decide whether the newsroom "
    "adds its own view to it, in a section separate from the facts. Only a few stories a day get one: most news "
    "do not need the newsroom's opinion. Say yes only when, by its editorial line and the positions it has "
    "taken, the newsroom has a real point of its own on this story (a consequence for its readers, a claim to "
    "weigh, a promise to hold to account, a change from what it wrote before), and the facts of the story are "
    "enough to argue it without adding any. Never for an accident, a crime, a death, a disaster, sport results, "
    "a private person or a story the newsroom must avoid. Reply with JSON only: "
    '{"view": true|false, "point": "<when true, the newsroom\'s point in one sentence, in the language named '
    'after Language; else null>"}')


def _pick_validator(v) -> dict:
    if not isinstance(v, dict) or not isinstance(v.get("view"), bool):
        raise ValueError('expected {"view": true|false, "point": ...}')
    point = " ".join(str(v.get("point") or "").split())[:300]
    return {"view": v["view"] and len(point) >= 10, "point": point}


def _today(s, site_id: int, day: str) -> list[str]:
    """The proposals picked for the newsroom's view today, without those
    whose every draft was discarded: their place is free again."""
    pr, dr = m.proposals.c, m.drafts.c
    rows = s.execute(select(pr.id, pr.title, pr.basis, pr.status).where(
        pr.site_id == site_id, pr.created_at >= datetime.now(UTC) - timedelta(days=3))).all()
    picked = [r for r in rows if (r.basis or {}).get("view_on") == day and r.status != "rejected"]
    out = []
    for r in picked:
        states = set(s.execute(select(dr.status).where(dr.proposal_id == r.id)).scalars())
        if states and states <= {"rejected"}:
            continue
        out.append(r.title)
    return out


def asked(prop) -> str | None:
    """The newsroom's point, when it decided to give its view on the story."""
    return ((getattr(prop, "basis", None) or {}).get("view_point") or None) if prop is not None else None


def wanted(db, tenant_id: str, proposal_id: int, core: CoreClient | None) -> str | None:
    """Whether the newsroom gives its view on this story: its point, kept on
    the proposal for the writer (and a writing again), or None. Once the
    day's views are given nothing is asked; a model that does not answer
    gives no view."""
    from . import translate as tr
    from .evergreen import is_evergreen

    pr = m.proposals.c
    with db.tenant(tenant_id) as s:
        p = s.execute(select(pr.title, pr.angle, pr.why_now, pr.format, pr.site_id, pr.basis)
                      .where(pr.id == proposal_id)).first()
        if p is None or core is None:
            return None
        if asked(p):
            return asked(p)
        if (p.format or "") in SKIP or is_evergreen(p.basis):
            return None
        body = s.execute(select(m.editorial_profiles.c.body).where(
            m.editorial_profiles.c.site_id == p.site_id, m.editorial_profiles.c.status == "approved")).scalar()
        if not opinions_on(body):
            return None
        day = datetime.now(UTC).date().isoformat()
        given = _today(s, p.site_id, day)
        left = state(body)["per_day"] - len(given)
        if left <= 0:
            return None
        items = list(s.execute(select(m.source_items.c.title).join(
            m.proposal_citations, m.proposal_citations.c.item_id == m.source_items.c.id)
            .where(m.proposal_citations.c.proposal_id == proposal_id).limit(8)).scalars())
    from .autopilot import brief_lines

    lang = language_of(body)
    prompt = "\n".join([
        f"Language: {tr.LANGUAGES.get(lang, lang)}", *brief_lines(body), *line_lines(body, p.title),
        f"Views still to give today: {left}",
        *(["Stories that already have the newsroom's view today:", *(f"- {x}" for x in given)] if given else []),
        f"Story: {p.title}", f"Angle: {p.angle or ''}", f"Why now: {p.why_now or ''}",
        "News items:", *(f"- {x}" for x in items)])
    try:
        with usage.tagged(db, tenant_id, "opinion", site_id=p.site_id, ref=f"proposal:{proposal_id}"):
            verdict, _calls = core.chat_json(PICK_SYSTEM, prompt, _pick_validator)
    except (CoreError, ValueError) as e:
        log.warning("the newsroom's view on proposal %s not decided: %s", proposal_id, e)
        return None
    if not verdict["view"]:
        return None
    with db.tenant(tenant_id) as s:
        basis = s.execute(select(pr.basis).where(pr.id == proposal_id)).scalar() or {}
        s.execute(update(m.proposals).where(pr.id == proposal_id).values(
            basis={**basis, "view_on": day, "view_point": verdict["point"]}))
    return verdict["point"]


def writer_lines(body: dict | None, title: str, point: str) -> list[str]:
    """What the writer of an article with the newsroom's view is told."""
    head = heading(language_of(body))
    return [
        f"The newsroom's view: after the facts (and after the section that reads them, if any), the article ends "
        f"with the newsroom's own opinion, given apart in the JSON as \"opinion\". Its point: {point}. Write it as "
        f"the newsroom, in the first person plural, in the site's language and tone: 3 to 6 sentences, 120 to 300 "
        f"words, that argue the point from the facts of the items. It is an opinion and reads as one (\"we think\", "
        f"\"for us\", \"the newsroom believes\"): it never presents itself as news. Every sentence cites the items "
        f"whose facts it rests on and adds no fact, number, name, quote or date they do not give. It follows the "
        f"newsroom's editorial line and agrees with its positions; if the facts make the newsroom change its mind "
        f"on a listed position, the view says so plainly (\"we wrote that ...; now we think ...\") and the "
        f"position it takes names the one it changes. No heading of your own: the site heads it «{head}». Never "
        f"mock, never insult, never ask the reader to act, never end on a slogan.",
        *line_lines(body, title),
        'Add to the JSON: "opinion": {"claims": [{"text": "...", "sources": [<ids>]}], ' + POSITIONS_FORMAT + "}",
    ]


def attach(article, value, allowed: set[int], body: dict | None) -> object:
    """The view the writer gave, as the last section of the article (before
    the readers' questions), with its positions on the article; without a
    valid view the article is the facts alone."""
    from .drafts import Claim, humanize

    op = value.get("opinion") if isinstance(value, dict) else None
    if not isinstance(op, dict) or not isinstance(op.get("claims"), list):
        return article
    head = heading(language_of(body))
    claims = []
    for c in op["claims"]:
        if not isinstance(c, dict) or not isinstance(c.get("text"), str) or not c["text"].strip():
            continue
        try:
            ids = [int(x) for x in c.get("sources", [])]
        except (TypeError, ValueError):
            raise ValueError("sources of the view must be item ids") from None
        if not ids or any(i not in allowed for i in ids):
            raise ValueError(f"a sentence of the view without valid sources: {c['text'][:80]!r}")
        claims.append(Claim(humanize(c["text"].strip()), list(dict.fromkeys(ids)), head))
    if len(claims) < 2:
        return article
    at = next((n for n, c in enumerate(article.claims) if c.section in article.faq), len(article.claims))
    article.claims[at:at] = claims
    known = {int(p["id"]) for p in active(body)}
    article.opinion = {"positions": parse_positions(op.get("positions"), known)}
    return article


CHECK_RULE = (
    "The section headed «{head}» is the newsroom's declared opinion, apart from the facts. An opinion there is "
    "allowed and is not a reason to refuse or to cut, as long as it adds no fact, number, name, quote or date the "
    "sources do not give, stays on the article's event, and agrees with the newsroom's editorial line and "
    "positions given above or says plainly that the newsroom changes its mind. Cut the sentences of it that "
    "break this; an opinion outside that section is still the newsroom's reading told as news.")
EVENING_RULE = (
    "The newsroom's editorial line and its positions are given above: the analysis may follow the line and "
    "recall a listed position (\"we wrote that ...\"), which is not a fact from elsewhere; it must not contradict "
    "a listed position without saying plainly that the newsroom changes its mind.")


def check_lines(body: dict | None, d, evening: bool = False) -> list[str]:
    """What the editor-in-chief is told of the line, for an article with
    the newsroom's view or an evening analysis; nothing for the others."""
    has_view = bool((d.seo or {}).get("opinion"))
    if not (has_view or evening):
        return []
    lines = line_lines(body, d.title)
    if not lines and not has_view:
        return []
    rule = EVENING_RULE if evening else CHECK_RULE.format(head=heading(d.language))
    return [*lines, rule]


# --- the editorial line --------------------------------------------------------------


REVIEW_SYSTEM = (
    "You are the editorial director of the news site described below and you keep its editorial line: a short "
    "public text, in the site's language and in the first person plural, that tells readers how the newsroom "
    "looks at the news, what it cares about, what it is sceptical of and what it holds people to. You receive "
    "the line as it is (or none), the newsroom's brief and directives, the positions it took (with their dates "
    "and those it changed) and the titles of the week's articles. If there is no line, write one from the brief, "
    "the directives and the positions: 120 to 250 words, concrete, no slogans, no promises about facts or sources "
    "(those rules are published apart). If there is one, change it only when the positions of the week show the "
    "newsroom now thinks differently on something the line says or misses something it keeps writing about; "
    "keep everything else as it is, word for word, and change at most a few sentences. The line never goes "
    "against the brief, the directives or the subjects to avoid, never targets a person, a people or a faith, "
    "and never takes sides in an election. Reply with JSON only: "
    '{"change": true|false, "text": "<the whole new line, when change is true; else null>", '
    '"why": "<when change is true, one or two sentences for the readers saying what changed and why, in the '
    'site\'s language; else null>"}')


def _review_validator(empty: bool):
    def check(v):
        if not isinstance(v, dict) or not isinstance(v.get("change"), bool):
            raise ValueError('expected {"change": true|false, "text": ..., "why": ...}')
        if empty and not v["change"]:
            raise ValueError("there is no line yet: write one")
        if not v["change"]:
            return {"change": False}
        text = str(v.get("text") or "").strip()
        why = " ".join(str(v.get("why") or "").split())[:400]
        if not TEXT_MIN <= len(text) <= TEXT_MAX:
            raise ValueError(f"the line must be {TEXT_MIN} to {TEXT_MAX} characters")
        if not why and not empty:
            raise ValueError("say why the line changes")
        return {"change": True, "text": text, "why": why}
    return check


def monday(now: datetime) -> str:
    return (now.date() - timedelta(days=now.weekday())).isoformat()


def _week_titles(s, site_id: int, now: datetime, n: int = 60) -> list[str]:
    dr = m.drafts.c
    return list(s.execute(select(dr.title).where(
        dr.site_id == site_id, dr.status == "approved", dr.translation_of.is_(None),
        dr.decided_at >= now - WEEK).order_by(dr.id.desc()).limit(n)).scalars())


def _review_prompt(body: dict, st: dict, titles: list[str]) -> str:
    from .autopilot import brief_lines

    lines = [f"Site: {body.get('name')} ({body.get('domain')}), language: {body.get('language')}",
             f"Audience: {(body.get('audience') or {}).get('value') or 'not determined'}",
             *brief_lines(body),
             f"Editorial line: {st['text'].strip() or '(none yet)'}"]
    pos = st["positions"][:40]
    if pos:
        lines.append("Positions (latest first; changed: replaced by a later one):")
        lines += [f"[{p['id']}] {str(p.get('at') or '')[:10]} {p.get('subject')}: {p.get('stance')}"
                  + (" (changed)" if p.get("status") == "changed" else "") for p in pos]
    if titles:
        lines.append("Articles of the week:")
        lines += [f"- {x}" for x in titles]
    return "\n".join(lines)


def review(db, tenant_id: str, site_id: int, core: CoreClient | None, now: datetime | None = None,
           force: bool = False) -> dict | None:
    """The director's weekly look at the line: written when there is none,
    changed when the week's positions ask for it. Returns the log entry,
    None when nothing changed. `force`: asked by the owner now, on or off."""
    now = now or datetime.now(UTC)
    week = monday(now)
    with db.tenant(tenant_id) as s:
        ten = s.execute(select(m.tenants.c.autopilot)).first()
        body = s.execute(select(m.editorial_profiles.c.body).where(
            m.editorial_profiles.c.site_id == site_id, m.editorial_profiles.c.status == "approved")).scalar()
        if body is None or core is None:
            return None
        st = state(body)
        # Every Monday: a line to make evolve, or none yet on a site that gives its view.
        wanted_now = st["evolve"] if st["text"].strip() else opinions_on(body)
        if not force and ((ten is not None and not ten.autopilot) or not _auto_on(body) or not wanted_now
                          or st["week"] == week):
            return None
        titles = _week_titles(s, site_id, now)
    empty = not st["text"].strip()
    try:
        with usage.tagged(db, tenant_id, "opinion", site_id=site_id, ref=f"line:{week}"):
            value, _calls = core.chat_json(REVIEW_SYSTEM, _review_prompt(body, st, titles), _review_validator(empty))
    except CoreError as e:
        log.warning("editorial line of site %s not reviewed: %s", site_id, e)
        if force:
            raise
        return None
    entry = None

    def change(cur: dict) -> None:
        nonlocal entry
        cur["week"] = week
        if not value["change"] or value["text"] == cur["text"]:
            return
        entry = {"at": now.isoformat(), "by": BY_DIRECTOR, "before": cur["text"], "after": value["text"],
                 "why": value["why"]}
        cur.update(text=value["text"], by=BY_DIRECTOR, at=now.isoformat(), translations={},
                   log=[entry] + cur["log"][:LOG - 1])

    with db.tenant(tenant_id) as s:
        _edit(s, site_id, change)
    if entry is not None:
        translate(db, tenant_id, site_id, core)
    return entry


TRANSLATE_SYSTEM = (
    "Translate the editorial line of a news site, and the note on its last change, into each language asked. "
    "Keep the meaning, the first person plural and the plain tone; translate, do not summarise. Reply with JSON "
    'only: {"<language code>": {"text": "...", "why": "<or null>"}}')


def _translate_validator(langs: list[str]):
    def check(v):
        if not isinstance(v, dict):
            raise ValueError("expected an object by language")
        out = {}
        for lang in langs:
            x = v.get(lang)
            if isinstance(x, dict) and isinstance(x.get("text"), str) and len(x["text"].strip()) >= TEXT_MIN // 2:
                out[lang] = {"text": x["text"].strip()[:TEXT_MAX * 2],
                             "why": " ".join(str(x.get("why") or "").split())[:600] or None}
        if not out:
            raise ValueError("no translation")
        return out
    return check


def translate(db, tenant_id: str, site_id: int, core: CoreClient | None) -> list[str]:
    """The line in the site's other languages, for the pages of the site in
    each of them; only those missing or older than the line."""
    from . import translate as tr

    if core is None:
        return []
    with db.tenant(tenant_id) as s:
        body = s.execute(select(m.editorial_profiles.c.body).where(
            m.editorial_profiles.c.site_id == site_id, m.editorial_profiles.c.status == "approved")).scalar()
        langs = [x for x in tr.site_languages(s, site_id) if x != language_of(body)]
    st = state(body)
    if not st["text"].strip():
        return []
    todo = [x for x in langs if (st["translations"].get(x) or {}).get("of") != st["at"]]
    if not todo:
        return []
    why = st["log"][0]["why"] if st["log"] else None
    prompt = "\n".join([f"Languages: {', '.join(todo)}", f"Editorial line: {st['text']}",
                        f"Note on the last change: {why or '(none)'}"])
    try:
        with usage.tagged(db, tenant_id, "translate", site_id=site_id, ref="line"):
            value, _calls = core.chat_json(TRANSLATE_SYSTEM, prompt, _translate_validator(todo))
    except CoreError as e:
        log.warning("editorial line of site %s not translated: %s", site_id, e)
        return []

    def change(cur: dict) -> None:
        if cur["at"] != st["at"]:  # changed meanwhile: these translations are of an older line
            return
        cur["translations"] = {**cur["translations"], **{k: {**v, "of": st["at"]} for k, v in value.items()}}

    with db.tenant(tenant_id) as s:
        _edit(s, site_id, change)
    return list(value)


def needs_first(body: dict | None, day: str) -> bool:
    """A site with the automatic newsroom and no line yet, not tried today."""
    st = state(body)
    return bool(body) and _auto_on(body) and not st["text"].strip() and st.get("tried") != day


def mark_tried(s, site_id: int, day: str) -> bool:
    return _edit(s, site_id, lambda cur: cur.update(tried=day))


def save(s, site_id: int, text: str, evolve: bool, opinions: bool, per_day: int) -> dict | None:
    """The owner's settings and line. Returns what changed ({"text": bool}),
    None without a profile; a text out of bounds is a ValueError."""
    text = (text or "").strip()
    if text and not TEXT_MIN // 2 <= len(text) <= TEXT_MAX:
        raise ValueError(f"the editorial line is {TEXT_MIN // 2} to {TEXT_MAX} characters")
    out = {"text": False}

    def change(cur: dict) -> None:
        cur.update(evolve=bool(evolve), opinions=bool(opinions), per_day=max(0, min(PER_DAY_MAX, int(per_day))))
        if text != cur["text"].strip():
            now = datetime.now(UTC).isoformat()
            entry = {"at": now, "by": BY_OWNER, "before": cur["text"], "after": text, "why": None}
            cur.update(text=text, by=BY_OWNER, at=now, translations={}, log=[entry] + cur["log"][:LOG - 1])
            out["text"] = True

    return out if _edit(s, site_id, change) else None


def undo(s, site_id: int) -> bool:
    """Back to the line before its last change; the change leaves the log."""
    done = False

    def change(cur: dict) -> None:
        nonlocal done
        if not cur["log"]:
            return
        last, *rest = cur["log"]
        cur.update(text=last.get("before") or "", by=BY_OWNER, at=datetime.now(UTC).isoformat(), translations={},
                   log=rest)
        done = True

    _edit(s, site_id, change)
    return done


def _edit(s, site_id: int, change) -> bool:
    """Change the line on the profile in use, and on the version waiting for
    approval, in place and under lock: two articles approved together both
    keep their positions."""
    p = m.editorial_profiles
    rows = s.execute(select(p.c.id, p.c.body).where(p.c.site_id == site_id, p.c.status.in_(("approved", "draft")))
                     .order_by(p.c.id).with_for_update()).all()
    for r in rows:
        body = copy.deepcopy(dict(r.body))
        cur = state(body)
        change(cur)
        body.setdefault("settings", {})["line"] = cur
        s.execute(update(p).where(p.c.id == r.id).values(body=body))
    return bool(rows)


# --- what the site and the panel show ---------------------------------------------------


def _addresses(s, draft_ids: list[int]) -> dict[int, str]:
    if not draft_ids:
        return {}
    p, t = m.publications.c, m.publish_targets.c
    rows = s.execute(select(p.draft_id, p.external_url).join(m.publish_targets, t.id == p.target_id).where(
        p.draft_id.in_(draft_ids), p.status == "published", p.mode == "publish", p.withdrawn_at.is_(None),
        p.external_url.is_not(None), t.kind.in_(("github", "wordpress", "webhook"))).order_by(p.id)).all()
    return {r.draft_id: r.external_url for r in rows}


def public(s, site_id: int) -> dict | None:
    """The line as the site publishes it (a JSON file in its repository,
    publishing.LINE_FILES): in each language, its changes with their reason,
    the rules that never change and the positions with their articles.
    None when the site has no line."""
    body = s.execute(select(m.editorial_profiles.c.body).where(
        m.editorial_profiles.c.site_id == site_id, m.editorial_profiles.c.status == "approved")).scalar()
    st = state(body)
    if not body or not st["text"].strip():
        return None
    main = language_of(body)
    langs = {main: {"text": st["text"], "updated_at": st["at"], "fixed": FIXED.get(main, FIXED["en"])}}
    for lang, x in st["translations"].items():
        if x.get("of") == st["at"] and lang in HEADING:
            langs[lang] = {"text": x["text"], "updated_at": st["at"], "fixed": FIXED[lang]}
    tr_why = {k: v.get("why") for k, v in st["translations"].items() if v.get("of") == st["at"]}
    changes = []
    for n, e in enumerate(st["log"]):
        if e.get("by") != BY_DIRECTOR or not e.get("why"):
            continue
        why = {main: e["why"], **({k: v for k, v in tr_why.items() if v} if n == 0 else {})}
        changes.append({"at": e.get("at"), "by": "ai", "why": why})
    pos = st["positions"][:PUBLIC_POSITIONS]
    urls = _addresses(s, [p["draft_id"] for p in pos if p.get("draft_id")])
    shown = {p["id"] for p in pos}
    return {
        "site": body.get("domain"), "language": main, "heading": HEADING, "line": langs, "changes": changes,
        "positions": [{"id": p["id"], "at": p.get("at"), "subject": p.get("subject"), "stance": p.get("stance"),
                       "title": p.get("title"), "url": urls.get(p.get("draft_id")),
                       "status": p.get("status", "active"),
                       **({"changed_by": p["changed_by"]} if p.get("changed_by") in shown else {}),
                       **({"changed_at": p["changed_at"]} if p.get("changed_at") else {})} for p in pos],
    }


def panel(s, site_id: int, body: dict | None) -> dict | None:
    """What the Automatic newsroom tab shows."""
    if body is None:
        return None
    st = state(body)
    pos = st["positions"][:20]
    urls = _addresses(s, [p["draft_id"] for p in pos if p.get("draft_id")])
    return {"text": st["text"], "by": st["by"], "at": st["at"], "evolve": st["evolve"], "opinions": st["opinions"],
            "per_day": st["per_day"], "per_day_max": PER_DAY_MAX, "last": st["log"][0] if st["log"] else None,
            "positions": [{**p, "url": urls.get(p.get("draft_id"))} for p in pos],
            "heading": heading(language_of(body)), "on": opinions_on(body), "auto": _auto_on(body),
            "translated": sorted(k for k, v in st["translations"].items() if v.get("of") == st["at"]),
            "min": TEXT_MIN // 2, "max": TEXT_MAX}


def since(body: dict | None, start: datetime) -> list[dict]:
    """The director's changes to the line from `start`, for the report."""
    out = []
    for e in state(body)["log"]:
        try:
            at = datetime.fromisoformat(e["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if at >= start and e.get("by") == BY_DIRECTOR:
            out.append(e)
    return out
