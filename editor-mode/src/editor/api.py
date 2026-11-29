"""Dashboard and JSON API of Editor Mode (FastAPI).

Every route resolves the caller's token to a tenant and works inside that
tenant's scope, so row level security applies to every query. Roles:
viewer reads, editor decides proposals and gives feedback, owner also adds
sites, approves profiles and manages sources. The HTML pages are a thin
server-rendered layer over the same functions; a richer frontend can use
the JSON routes.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, select, text
from sqlalchemy.exc import IntegrityError

from . import accounts, auth, console, delivery, drafts, i18n, jobs, models as m, profile as prof, proposals as props, publishing, queue, quotas, readers, repo, slowlog, translate as tr, trials, ui, vault
from .briefing import TEMPLATES as _BRIEF_TEMPLATES

_STATIC_DIR = Path(__file__).parent / "static"
_STATIC = {name: (kind, (_STATIC_DIR / name).read_bytes())
           for name, kind in (("redazia-logo.webp", "image/webp"), ("redazia-icon.png", "image/png"),
                                       ("redazia-mail.png", "image/png"),
                                       ("feedback.js", "text/javascript; charset=utf-8"))}
# The dashboard's typefaces, served from here so that every computer and phone
# sees the same letters (SIL Open Font License, static/FONTS-OFL.txt).
FONTS = ("ibm-plex-sans-latin-400-normal", "ibm-plex-sans-latin-500-normal", "ibm-plex-sans-latin-600-normal",
         "ibm-plex-mono-latin-400-normal", "ibm-plex-mono-latin-500-normal", "source-serif-4-latin-400-normal",
         "source-serif-4-latin-400-italic", "source-serif-4-latin-600-normal")
_STATIC |= {f"{name}.woff2": ("font/woff2", (_STATIC_DIR / f"{name}.woff2").read_bytes()) for name in FONTS}

DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
COOKIE = "editor_token"
# Addresses that change the session on a plain GET (api.same_site_switches).
SWITCHES = ("/admin/enter/", "/newsroom", "/switch")


class SiteIn(BaseModel):
    domain: str = Field(..., max_length=253)


class DecisionIn(BaseModel):
    accept: bool
    note: str | None = Field(None, max_length=1000)


class FeedbackIn(BaseModel):
    target: str = Field(..., pattern="^(proposal|topic|source|draft)$")
    target_id: int
    verdict: str = Field(..., pattern="^(up|down|already_covered|off_topic)$")
    note: str | None = Field(None, max_length=1000)


class TargetIn(BaseModel):
    site_id: int
    kind: str = Field(..., pattern="^(wordpress|webhook|telegram_channel|github)$")
    name: str = Field(..., max_length=100)
    config: dict = {}
    # The secret's short name. Its value is either given here (stored
    # encrypted, never returned) or set by the operator in the environment
    # variable EDITOR_SECRET_<TENANT>__<NAME>.
    secret_env: str | None = Field(None, pattern="^[A-Z0-9]+(_[A-Z0-9]+)*$", max_length=40)
    secret: str | None = Field(None, min_length=1, max_length=4096)


class SecretIn(BaseModel):
    value: str = Field(..., min_length=1, max_length=4096)


class TranslationIn(BaseModel):
    language: str = Field(..., min_length=2, max_length=5)


class LanguagesIn(BaseModel):
    languages: list[str] = Field(default_factory=list, max_length=10)


class PublicationIn(BaseModel):
    target_id: int
    mode: str = Field("draft", pattern="^(draft|publish)$")


class SourceStatusIn(BaseModel):
    status: str = Field(..., pattern="^(active|suspended|rejected)$")
    reason: str | None = Field(None, max_length=300)


def normalise_domain(value: str) -> str:
    d = value.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0].removeprefix("www.")
    if not DOMAIN.match(d):
        raise HTTPException(400, "not a valid domain name")
    return d


def create_app(db, core=None, admin=None, mail=None, public_url: str = "", gateway=None, imager=None,
               updates_dir: str = "", videomaker=None) -> FastAPI:
    """admin: the owner connection, for accounts and the operator (by
    default the database's own `admin_url`, else `db`); mail: (to,
    subject, text) -> None, for invites (None: links are shown instead);
    public_url: the address people open, for the links in invites;
    gateway: online payments (gateway.Mollie), None for bank transfers;
    imager: the cover images service (images.Imager), None for no images;
    updates_dir: the folder shared with the host for updates (updates.py);
    videomaker: the social videos service (videos.OpenRouterVideo), None for none."""
    app = FastAPI(title="EuLLM Agent · Editor Mode", docs_url=None, redoc_url=None)
    if admin is None:
        from .db import Database
        admin = getattr(db, "_admin", None)
        if admin is None:
            url = getattr(db, "admin_url", None)
            admin = db._admin = Database.from_url(url) if url else db

    @app.get("/static/{name}", include_in_schema=False)
    def static(name: str):
        # Only the files shipped with the package, never a path.
        if name not in _STATIC:
            raise HTTPException(404)
        # The fonts never change under the same name: a year in the browser's cache.
        age = 31536000 if name.endswith(".woff2") else 86400
        return Response(_STATIC[name][1], media_type=_STATIC[name][0],
                        headers={"Cache-Control": f"public, max-age={age}"})
    pages = Jinja2Templates(env=_BRIEF_TEMPLATES)
    i18n.install(pages.env)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        # No page inside another site's frame, no guessing of content types,
        # no full addresses sent to the sites a page links to; over HTTPS the
        # browser keeps to HTTPS. Scripts and styles of the pages are inline.
        resp = await call_next(request)
        h = resp.headers
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        h.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self' data: https:; "
                     "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                     "frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
        if request.url.scheme == "https":
            h.setdefault("Strict-Transport-Security", "max-age=31536000")
        return resp

    @app.middleware("http")
    async def same_site_switches(request: Request, call_next):
        # These addresses change the session with a plain link (another
        # newsroom, another site): opened from another site they go to the
        # home page instead, so a page elsewhere cannot move you around.
        if (request.method == "GET" and request.headers.get("sec-fetch-site") == "cross-site"
                and request.url.path.startswith(SWITCHES)):
            return RedirectResponse("/", status_code=303)
        return await call_next(request)

    slowlog.watch(db.engine)
    slowlog.watch(admin.engine)

    @app.middleware("http")
    async def slow_pages(request: Request, call_next):
        # The pages that take long write why in the log (editor/slowlog.py).
        token, started = slowlog.start(), time.perf_counter()
        try:
            return await call_next(request)
        finally:
            slowlog.finish(token, started, f"{request.method} {request.url.path}")

    @app.middleware("http")
    async def language(request: Request, call_next):
        # Every page, notice and error of this request in the chosen language.
        token = i18n.use(i18n.pick(request.cookies.get(i18n.COOKIE), request.headers.get("accept-language")))
        try:
            return await call_next(request)
        finally:
            i18n._current.reset(token)

    @app.get("/lang", include_in_schema=False)
    def set_language(l: str, back: str = "/"):
        resp = RedirectResponse(ui.safe_path(back), status_code=303)
        if l in i18n.LANGS:
            resp.set_cookie(i18n.COOKIE, l, httponly=True, samesite="lax", max_age=365 * 86400)
        return resp

    def caller(request: Request) -> auth.Caller:
        header = request.headers.get("authorization", "")
        token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else request.cookies.get(COOKIE)
        c = auth.resolve(db, token, admin)
        if c is None:
            raise HTTPException(401, "missing or invalid token")
        if request.method not in ("GET", "HEAD") and not header and request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
            raise HTTPException(403, "cross-site request refused")
        return c

    def need(role: str):
        def dep(c: auth.Caller = Depends(caller)) -> auth.Caller:
            if not c.can(role):
                raise HTTPException(403, f"{role} role required")
            return c
        return dep

    def site_or_404(s, site_id: int):
        row = s.execute(select(m.sites).where(m.sites.c.id == site_id)).first()
        if row is None:
            raise HTTPException(404, "site not found")
        return row

    # Background work is queued, never run in this process: the worker runs
    # it (work.py), and a restart of the dashboard loses nothing.
    def register_site(tenant: str, domain: str) -> int:
        """The site, in the newsroom from now on, before anything is read from it.
        Raises quotas.QuotaExceeded when the plan has no room for a new site,
        trials.TrialUsed for a site that had its free trial in another newsroom."""
        with db.tenant(tenant) as s:
            known = s.execute(select(m.sites.c.id).where(m.sites.c.domain == domain)).scalar() is not None
        if not known and admin is not None:
            trials.check_domain(admin, tenant, domain)
        with db.tenant(tenant) as s:
            return repo.add_site(s, tenant, domain)

    def run_analysis(tenant: str, domain: str):
        register_site(tenant, domain)
        queue.enqueue(db, tenant, "analysis", domain)

    def run_discovery(tenant: str, site_id: int, urls: list[str] | None = None, by: str = ""):
        with db.tenant(tenant) as s:  # named by its domain on the pages that list the work
            domain = s.execute(select(m.sites.c.domain).where(m.sites.c.id == site_id)).scalar()
        args = {"site_id": site_id} | ({"urls": urls, "by": by} if urls is not None else {})
        queue.enqueue(db, tenant, "discovery", domain or f"site {site_id}", args)

    def run_draft(tenant: str, proposal_id: int):
        queue.enqueue(db, tenant, "draft", f"proposal {proposal_id}", {"proposal_id": proposal_id})

    def run_translation(tenant: str, draft_id: int, language: str):
        with db.tenant(tenant) as s:
            site_id = s.execute(select(m.drafts.c.site_id).where(m.drafts.c.id == draft_id)).scalar()
        queue.enqueue(db, tenant, "translate", f"draft {draft_id} {language}",
                      {"draft_id": draft_id, "language": language, "site_id": site_id})

    def run_image(tenant: str, draft_id: int):
        with db.tenant(tenant) as s:
            site_id = s.execute(select(m.drafts.c.site_id).where(m.drafts.c.id == draft_id)).scalar()
        queue.enqueue(db, tenant, "image", f"draft {draft_id}", {"draft_id": draft_id, "site_id": site_id})

    def run_video_ideas(tenant: str, site_id: int, draft_id: int | None = None, topic_id: int | None = None):
        subject = f"draft {draft_id}" if draft_id else f"topic {topic_id} site {site_id}"
        queue.enqueue(db, tenant, "video_ideas", subject,
                      {"site_id": site_id, "draft_id": draft_id, "topic_id": topic_id})

    def run_video(tenant: str, site_id: int, video_id: int, scenes: int | None = None):
        queue.enqueue(db, tenant, "video", f"video {video_id}",
                      {"site_id": site_id, "video_id": video_id, **({"scenes": scenes} if scenes else {})})

    def run_video_language(tenant: str, site_id: int, video_id: int, language: str):
        queue.enqueue(db, tenant, "video_language", f"video {video_id} {language}",
                      {"site_id": site_id, "video_id": video_id, "language": language})

    def run_delivery(tenant: str, draft_id: int) -> bool:
        """Email the approved article to the newsroom's email recipients, if it has any."""
        with db.tenant(tenant) as s:
            if not delivery.email_recipients(s):
                return False
            site_id = s.execute(select(m.drafts.c.site_id).where(m.drafts.c.id == draft_id)).scalar()
        queue.enqueue(db, tenant, "deliver", f"draft {draft_id}", {"draft_id": draft_id, "site_id": site_id})
        return True

    def run_translations(tenant: str, draft_id: int) -> list[str]:
        """Translate an approved article into the site's other languages it is
        not in yet; returns them. Needs a model."""
        if core is None:
            return []
        with db.tenant(tenant) as s:
            todo = tr.missing(s, draft_id)
        for language in todo:
            run_translation(tenant, draft_id, language)
        return todo

    def run_proposals(tenant: str, site_id: int, since: datetime, manual: bool = False):
        queue.enqueue(db, tenant, "proposals", f"site {site_id}",
                      {"site_id": site_id, "since": since.isoformat(), "manual": manual})

    def run_collect(tenant: str):
        queue.enqueue(db, tenant, "collect", "now")

    def run_titles(tenant: str, site_id: int, topic_id: int):
        queue.enqueue(db, tenant, "titles", f"topic {topic_id}", {"site_id": site_id, "topic_id": topic_id})

    def run_publication(tenant: str, pub_id: int):
        queue.enqueue(db, tenant, "publish", f"publication {pub_id}", {"publication_id": pub_id})

    # --- JSON -------------------------------------------------------------

    @app.get("/api/jobs")
    def list_jobs(c: auth.Caller = Depends(caller)):
        """Latest background work and how it ended."""
        with db.tenant(c.tenant_id) as s:
            return {"jobs": jobs.recent(s, 50)}

    @app.get("/api/health")
    def health():
        from importlib import metadata
        # The version lets the console see when an update has finished.
        return {"status": "ok", "version": metadata.version("eullm-editor-mode")}

    @app.get("/api/sites")
    def list_sites(c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            out = []
            for site in s.execute(select(m.sites).order_by(m.sites.c.domain)).all():
                p = m.editorial_profiles
                versions = s.execute(select(p.c.version, p.c.status, p.c.origin).where(p.c.site_id == site.id)
                                     .order_by(p.c.version)).all()
                last = s.execute(select(m.site_analyses.c.status, m.site_analyses.c.problems, m.site_analyses.c.started_at)
                                 .where(m.site_analyses.c.site_id == site.id).order_by(m.site_analyses.c.id.desc()).limit(1)).first()
                out.append({"id": site.id, "domain": site.domain, "name": site.name, "language": site.language,
                            "profiles": [dict(v._mapping) for v in versions],
                            "last_analysis": dict(last._mapping) if last else None})
        return {"sites": out}

    @app.post("/api/sites", status_code=202)
    def add_site(body: SiteIn, c: auth.Caller = Depends(need("owner"))):
        domain = normalise_domain(body.domain)
        try:
            run_analysis(c.tenant_id, domain)
        except quotas.QuotaExceeded as e:
            raise HTTPException(409, str(e)) from None
        except trials.TrialUsed:
            raise HTTPException(409, f"{domain} already had its free trial in another newsroom: "
                                     "choose a plan to work on it") from None
        return {"domain": domain, "status": "analysis started"}

    @app.post("/api/sites/{site_id}/review", status_code=202)
    def review_site(site_id: int, c: auth.Caller = Depends(need("owner"))):
        with db.tenant(c.tenant_id) as s:
            site = site_or_404(s, site_id)
        run_analysis(c.tenant_id, site.domain)
        return {"domain": site.domain, "status": "review started"}

    @app.get("/api/sites/{site_id}/profiles")
    def profiles(site_id: int, c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            site_or_404(s, site_id)
            p = m.editorial_profiles
            rows = s.execute(select(p).where(p.c.site_id == site_id).order_by(p.c.version.desc())).all()
        return {"profiles": [{k: v for k, v in r._mapping.items() if k != "tenant_id"} for r in rows]}

    @app.post("/api/sites/{site_id}/profiles/{version}/approve")
    def approve(site_id: int, version: int, c: auth.Caller = Depends(need("owner"))):
        with db.tenant(c.tenant_id) as s:
            site_or_404(s, site_id)
            if not prof.approve(s, site_id, version, c.name):
                raise HTTPException(404, "version not found")
        # Sources follow the approved line only, so look for them now.
        run_discovery(c.tenant_id, site_id)
        return {"approved": version}

    @app.put("/api/sites/{site_id}/profile")
    def edit_profile(site_id: int, body: dict, c: auth.Caller = Depends(need("owner"))):
        try:
            body = prof.validate_edit(body)
        except ValueError as e:
            raise HTTPException(400, f"invalid profile: {e}") from None
        with db.tenant(c.tenant_id) as s:
            site = site_or_404(s, site_id)
            body["domain"] = site.domain
            pid = prof.edit(s, c.tenant_id, site_id, body)
            version = s.execute(select(m.editorial_profiles.c.version).where(m.editorial_profiles.c.id == pid)).scalar()
        return {"draft_version": version}

    @app.get("/api/sites/{site_id}/sources")
    def list_sources(site_id: int, c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            site_or_404(s, site_id)
            rows = s.execute(select(m.sources).where(m.sources.c.site_id == site_id).order_by(m.sources.c.score.desc().nulls_last())).all()
        keep = ("id", "kind", "name", "url", "status", "origin", "score", "evaluation", "evidence", "status_reason", "last_item_at")
        return {"sources": [{k: r._mapping[k] for k in keep} for r in rows]}

    @app.post("/api/sources/{source_id}/status")
    def source_status(source_id: int, body: SourceStatusIn, c: auth.Caller = Depends(need("owner"))):
        with db.tenant(c.tenant_id) as s:
            if s.execute(select(m.sources.c.id).where(m.sources.c.id == source_id, repo.own())).scalar() is None:
                raise HTTPException(404, "source not found")
            repo.set_source_status(s, source_id, body.status, body.reason or f"set by {c.name}", by=c.name)
        return {"status": body.status}

    @app.get("/api/proposals")
    def list_proposals(status: str = "proposed", c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            rows = s.execute(select(m.proposals, m.sites.c.domain).join(m.sites, m.sites.c.id == m.proposals.c.site_id)
                             .where(m.proposals.c.status == status).order_by(m.proposals.c.created_at.desc()).limit(200)).all()
            out = []
            for r in rows:
                cites = s.execute(select(m.source_items.c.id, m.source_items.c.title, m.source_items.c.url)
                                  .join(m.proposal_citations, m.proposal_citations.c.item_id == m.source_items.c.id)
                                  .where(m.proposal_citations.c.proposal_id == r.id)).all()
                d = {k: v for k, v in r._mapping.items() if k != "tenant_id"}
                d["citations"] = [dict(x._mapping) for x in cites]
                out.append(d)
        return {"proposals": out}

    @app.post("/api/proposals/{proposal_id}/decision")
    def decision(proposal_id: int, body: DecisionIn, c: auth.Caller = Depends(need("editor"))):
        if not props.decide(db, c.tenant_id, proposal_id, body.accept, c.name, body.note):
            raise HTTPException(409, "proposal not found or already decided")
        return {"status": "accepted" if body.accept else "rejected"}

    @app.post("/api/proposals/{proposal_id}/draft", status_code=202)
    def request_draft(proposal_id: int, c: auth.Caller = Depends(need("editor"))):
        if core is None:
            raise HTTPException(503, "no Core configured: drafts need a model")
        with db.tenant(c.tenant_id) as s:
            st = s.execute(select(m.proposals.c.status).where(m.proposals.c.id == proposal_id)).scalar()
        if st not in ("accepted", "drafted"):
            raise HTTPException(409, "accept the proposal first")
        run_draft(c.tenant_id, proposal_id)
        return {"status": "writing"}

    @app.get("/api/drafts")
    def list_drafts(status: str | None = None, c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            q = select(m.drafts.c.id, m.drafts.c.proposal_id, m.drafts.c.version, m.drafts.c.title, m.drafts.c.status,
                       m.drafts.c.created_at).order_by(m.drafts.c.created_at.desc()).limit(200)
            if status:
                q = q.where(m.drafts.c.status == status)
            return {"drafts": [dict(r._mapping) for r in s.execute(q).all()]}

    @app.get("/api/drafts/{draft_id}")
    def get_draft(draft_id: int, c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            d = s.execute(select(m.drafts).where(m.drafts.c.id == draft_id)).first()
            if d is None:
                raise HTTPException(404, "draft not found")
            claims = drafts.stored_claims(s, draft_id)
        out = {k: v for k, v in d._mapping.items() if k != "tenant_id"}
        out["claims"] = [{k: c[k] for k in ("ordinal", "section", "text", "sources")} for c in claims]
        return out

    @app.post("/api/drafts/{draft_id}/decision")
    def draft_decision(draft_id: int, body: DecisionIn, c: auth.Caller = Depends(need("editor"))):
        if not drafts.decide(db, c.tenant_id, draft_id, body.accept, c.name):
            raise HTTPException(409, "draft not found or already decided")
        out = {"status": "approved" if body.accept else "rejected"}
        if body.accept and (todo := run_translations(c.tenant_id, draft_id)):
            out["translating"] = todo
        if body.accept and run_delivery(c.tenant_id, draft_id):
            out["emailing"] = True
        return out

    @app.get("/api/drafts/{draft_id}/package")
    def draft_package(draft_id: int, c: auth.Caller = Depends(caller)):
        """The article as a ZIP: page, text for the CMS, Markdown, cover image, search fields."""
        with db.tenant(c.tenant_id) as s:
            a = delivery.article(s, draft_id, public_url)
        if a is None:
            raise HTTPException(404, "draft not found")
        name, data = delivery.package(a)
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/api/sites/{site_id}/feed")
    def site_feed(site_id: int, renew: bool = False, c: auth.Caller = Depends(need("owner"))):
        """The addresses of the site's feed of approved articles; `renew` changes them."""
        try:
            token = delivery.feed_token(db, c.tenant_id, site_id, renew)
        except LookupError:
            raise HTTPException(404, "site not found") from None
        base = public_url.rstrip("/")
        return {"json": f"{base}/feeds/{token}.json", "rss": f"{base}/feeds/{token}.rss"}

    @app.post("/api/drafts/{draft_id}/translations", status_code=202)
    def request_translation(draft_id: int, body: TranslationIn, c: auth.Caller = Depends(need("editor"))):
        """Translate a draft into one more language; it counts as one article of the plan."""
        if core is None:
            raise HTTPException(409, "no model configured")
        language = body.language.strip().lower()[:2]
        with db.tenant(c.tenant_id) as s:
            d = s.execute(select(m.drafts.c.site_id, m.drafts.c.translation_of)
                          .where(m.drafts.c.id == draft_id)).first()
            if d is None:
                raise HTTPException(404, "draft not found")
            if language not in tr.site_languages(s, d.site_id):
                raise HTTPException(409, "add the language to the site first (PUT /api/sites/{id}/languages)")
        run_translation(c.tenant_id, d.translation_of or draft_id, language)
        return {"status": "translating", "language": language}

    @app.put("/api/sites/{site_id}/languages")
    def put_languages(site_id: int, body: LanguagesIn, c: auth.Caller = Depends(need("owner"))):
        """The languages the site's approved articles are translated into."""
        try:
            return {"languages": tr.set_languages(db, c.tenant_id, site_id, body.languages)}
        except LookupError:
            raise HTTPException(404, "site not found") from None
        except tr.LanguageError as e:
            raise HTTPException(422, str(e)) from None

    @app.get("/api/export")
    def get_export(c: auth.Caller = Depends(need("owner"))):
        """Every row of the tenant, credentials left out."""
        return ui.export_response(db, c.tenant_id, as_zip=False)

    @app.get("/api/usage")
    def get_usage(c: auth.Caller = Depends(need("owner"))):
        from . import quotas
        with db.tenant(c.tenant_id) as s:
            u = quotas.usage(s)
        if u is None:
            raise HTTPException(404, "tenant not found")
        return {"plan": u.plan.get("plan"), "usage": {
            what: {"used": u.used.get(used), "limit": u.plan.get(limit)} for what, (limit, used) in quotas.LIMITS.items()}}

    @app.get("/api/targets")
    def list_targets(c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            rows = s.execute(select(m.publish_targets).order_by(m.publish_targets.c.id)).all()
        return {"targets": [{k: v for k, v in r._mapping.items() if k != "tenant_id"} for r in rows]}

    @app.post("/api/targets", status_code=201)
    def add_target(body: TargetIn, c: auth.Caller = Depends(need("owner"))):
        with db.tenant(c.tenant_id) as s:
            site_or_404(s, body.site_id)
        if body.secret is not None and body.secret_env is None:
            raise HTTPException(400, "a secret needs a name (secret_env)")
        try:
            if body.secret is not None:
                vault.put(db, c.tenant_id, body.secret_env, body.secret)
            tid = publishing.add_target(db, c.tenant_id, body.site_id, body.kind, body.name, body.config, body.secret_env)
        except (publishing.PublishError, vault.VaultError) as e:
            raise HTTPException(400, str(e)) from None
        return {"id": tid}

    @app.get("/api/secrets")
    def list_secrets(c: auth.Caller = Depends(need("owner"))):
        """Names of the stored secrets; values are never returned."""
        with db.tenant(c.tenant_id) as s:
            return {"secrets": sorted(vault.stored(s))}

    @app.put("/api/secrets/{name}")
    def put_secret(name: str, body: SecretIn, c: auth.Caller = Depends(need("owner"))):
        try:
            vault.put(db, c.tenant_id, name, body.value)
        except vault.VaultError as e:
            raise HTTPException(400, str(e)) from None
        return {"stored": name}

    @app.delete("/api/secrets/{name}")
    def delete_secret(name: str, c: auth.Caller = Depends(need("owner"))):
        if not vault.remove(db, c.tenant_id, name):
            raise HTTPException(404, "no such secret")
        return {"deleted": name}

    @app.post("/api/drafts/{draft_id}/publications", status_code=201)
    def request_publication(draft_id: int, body: PublicationIn, c: auth.Caller = Depends(need("editor"))):
        try:
            pid = publishing.request(db, c.tenant_id, draft_id, body.target_id, body.mode, c.name)
        except publishing.PublishError as e:
            raise HTTPException(409, str(e)) from None
        except IntegrityError:
            raise HTTPException(409, "already requested") from None
        return {"id": pid, "status": "pending_approval"}

    @app.get("/api/publications")
    def list_publications(status: str | None = None, c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            q = select(m.publications.c.id, m.publications.c.draft_id, m.publications.c.target_id, m.publications.c.mode,
                       m.publications.c.status, m.publications.c.requested_by, m.publications.c.decided_by,
                       m.publications.c.external_url, m.publications.c.error).order_by(m.publications.c.id.desc())
            if status:
                q = q.where(m.publications.c.status == status)
            return {"publications": [dict(r._mapping) for r in s.execute(q).all()]}

    @app.post("/api/publications/{pub_id}/decision")
    def decide_publication(pub_id: int, body: DecisionIn, c: auth.Caller = Depends(need("owner"))):
        if not publishing.decide(db, c.tenant_id, pub_id, body.accept, c.name, body.note):
            raise HTTPException(409, "publication not found or already decided")
        if body.accept:
            run_publication(c.tenant_id, pub_id)
        return {"status": "approved" if body.accept else "rejected"}

    @app.post("/api/feedback", status_code=201)
    def feedback(body: FeedbackIn, c: auth.Caller = Depends(need("editor"))):
        with db.tenant(c.tenant_id) as s:
            props.record_feedback(s, c.tenant_id, body.target, body.target_id, body.verdict, c.name, body.note)
        return {"recorded": True}

    @app.get("/api/topics")
    def topics(site_id: int | None = None, c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            q = text("""
                WITH followed AS (
                    SELECT f.id AS source_id FROM editor.sources f
                     WHERE f.status = 'active' AND f.shared IS NOT TRUE
                       AND (CAST(:site AS bigint) IS NULL OR f.site_id = :site OR f.site_id IS NULL)
                    UNION
                    SELECT f.archive_id FROM editor.sources f
                     WHERE f.status = 'active' AND f.shared IS NOT TRUE AND f.archive_id IS NOT NULL
                       AND (CAST(:site AS bigint) IS NULL OR f.site_id = :site OR f.site_id IS NULL))
                SELECT t.id, t.label, t.keywords, t.labelled_by,
                       (SELECT score FROM editor.trend_scores ts WHERE ts.topic_id = t.id ORDER BY computed_at DESC LIMIT 1) AS hype,
                       (SELECT score FROM editor.opportunity_scores o WHERE o.topic_id = t.id
                          AND (CAST(:site AS bigint) IS NULL OR o.site_id = :site) ORDER BY computed_at DESC LIMIT 1) AS opportunity,
                       (SELECT count(*) FROM editor.topic_items ti WHERE ti.topic_id = t.id) AS items
                FROM editor.topics t WHERE t.updated_at > :since
                  -- Topics of the archive with news from a source the newsroom (or the site) follows.
                  AND EXISTS (SELECT 1 FROM editor.topic_items ti JOIN editor.source_items si ON si.id = ti.item_id
                              WHERE ti.topic_id = t.id AND si.source_id IN (SELECT source_id FROM followed))
                ORDER BY hype DESC NULLS LAST LIMIT 100""").bindparams(
                bindparam("since", type_=m.topics.c.updated_at.type)).columns(keywords=m.topics.c.keywords.type)
            rows = s.execute(q, {"site": site_id, "since": datetime.now(UTC) - timedelta(days=7)}).all()
        return {"topics": [dict(r._mapping) for r in rows]}

    @app.get("/api/briefings/{day}")
    def get_briefing(day: date, c: auth.Caller = Depends(caller)):
        with db.tenant(c.tenant_id) as s:
            b = s.execute(select(m.briefings).where(m.briefings.c.briefing_date == day)).first()
        if b is None:
            raise HTTPException(404, "no briefing for that day")
        return {"date": day.isoformat(), "markdown": b.body_md, "sent_email_at": b.sent_email_at,
                "sent_telegram_at": b.sent_telegram_at}

    # --- HTML -------------------------------------------------------------

    ui.register(app, SimpleNamespace(db=db, admin=admin, pages=pages, need=need, core=core, mail=mail,
                                     public_url=public_url,
                                     add_site=register_site, run_analysis=run_analysis, run_discovery=run_discovery, run_draft=run_draft,
                                     run_proposals=run_proposals, run_titles=run_titles, run_collect=run_collect,
                                     run_publication=run_publication, run_translation=run_translation,
                                     run_translations=run_translations, run_image=run_image, imager=imager,
                                     run_video_ideas=run_video_ideas, run_video=run_video, run_video_language=run_video_language,
                                     videomaker=videomaker,
                                     run_delivery=run_delivery, gateway=gateway))
    readers.register(app, db, admin, pages, mail, public_url)
    console.register(app, SimpleNamespace(db=db, admin=admin, pages=pages, core=core, mail=mail,
                                          public_url=public_url, gateway=gateway, updates_dir=updates_dir,
                                          videomaker=videomaker, imager=imager))

    @app.exception_handler(HTTPException)
    def errors(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/") or request.headers.get("authorization"):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        if exc.status_code == 401:
            return RedirectResponse("/login", status_code=303)
        return pages.TemplateResponse(request, "error.html.j2", {"status": exc.status_code, "detail": exc.detail},
                                      status_code=exc.status_code)

    return app


def default_app() -> FastAPI:
    from . import runtime

    from . import gateway

    st = runtime.settings()
    from . import appsettings, images, videos

    # A change in /admin › Impostazioni restarts the dashboard with the new values.
    appsettings.watch(runtime.admin_database(), appsettings.restart_self)
    return create_app(runtime.database(), runtime.core(), runtime.admin_database(),
                      accounts.smtp_mailer(st), st.public_url, gateway.from_settings(st), images.from_settings(st),
                      st.updates_dir, videos.from_settings(st))
