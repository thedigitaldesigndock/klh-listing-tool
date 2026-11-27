"""
FastAPI application factory for the KLH dashboard.

`create_app()` builds and returns a FastAPI instance with:

    GET  /                        → static index.html shell
    GET  /static/*                → JS / CSS / icons
    GET  /api/health              → liveness probe ({"status":"ok"})
    GET  /api/products            → full 22-product catalog
    GET  /api/config              → ONE/ and TWO/ folder paths + flags
    GET  /api/template-preview/*  → static mockup preview thumbnails
    GET  /api/match               → pair ONE/ + TWO/, return report
    POST /api/mockup              → render one mockup (synchronous)
    GET  /api/mockup-image/*      → serve rendered mockup back
    POST /api/list                → verify / schedule / submit listing

The PresetsBundle is loaded ONCE at startup and stashed on
`app.state.bundle`. The config (~/.klh/config.yaml) is re-read on each
workflow call so Nicky can edit it without a restart, but it's cheap
(a few dozen lines of YAML) so that's fine.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from pipeline import presets as pp
from pipeline import config as pcfg

from dashboard.ads_panel import register_ads_routes
from dashboard.catalog import build_catalog
from dashboard.custom_mugs import register_custom_mugs_routes
from dashboard.cron_health import register_cron_health_routes
from dashboard.team_review import register_team_review_routes
from dashboard.workflow import (
    TRAY_COOKIE,
    new_tray_id,
    register_workflow_routes,
    tray_dirs,
    tray_id_from_request,
)


STATIC_DIR    = Path(__file__).resolve().parent / "static"
REPO_ROOT     = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "templates"


def _compute_static_version() -> str:
    """
    Return a short token used to cache-bust /static/style.css and
    /static/app.js. Prefer the current git short-sha (auto-changes on
    every deploy). Fall back to a server-start timestamp if git is
    unavailable so even a non-git checkout still busts old caches at
    each restart.
    """
    import subprocess, time
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL, timeout=2,
        ).decode().strip()
        if out:
            return out
    except Exception:
        pass
    return str(int(time.time()))

# Only these filenames can be fetched via /api/template-preview/<id>.
# We deliberately restrict to the preview JPEG so the route can't be
# abused to walk out of templates/ or leak spec.yaml / source.json.
_ALLOWED_PREVIEW_NAME = "preview.jpg"


def create_app() -> FastAPI:
    """Build the FastAPI app. Called from dashboard.server at boot."""
    app = FastAPI(
        title="KLH Listing Dashboard",
        version="0.1.0",
        docs_url="/api/docs",
        redoc_url=None,
    )

    # Preload the presets bundle ONCE at app-construction time. Parsing
    # three YAML files is ~1ms, so there's no reason to defer it behind
    # a lifespan handler — doing it eagerly also means TestClient can
    # hit the endpoints without entering a lifespan context.
    app.state.bundle = pp.load()

    # --- Static assets (JS/CSS/icons live under /static). -------------- #
    if STATIC_DIR.exists():
        app.mount(
            "/static",
            StaticFiles(directory=str(STATIC_DIR)),
            name="static",
        )

    # --- Routes -------------------------------------------------------- #

    # Cache-bust static assets by appending the current git short-sha
    # to the <link>/<script> URLs in index.html. Computed once at app
    # construction (cheap) and reused for every response.
    _static_version = _compute_static_version()

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> HTMLResponse:
        """Serve the SPA shell with cache-busting versioned asset URLs.

        Send no-cache on the HTML itself so browsers always fetch a
        fresh copy that references the current ?v= asset URLs. Without
        this the browser can keep serving an old index.html for hours,
        which means clicks on UI built by the new JS go nowhere — the
        old JS is still bound to old DOM that's no longer there.
        """
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        v = _static_version
        html = html.replace("/static/style.css", f"/static/style.css?v={v}")
        html = html.replace("/static/app.js",    f"/static/app.js?v={v}")
        resp = HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma":        "no-cache",
                "Expires":       "0",
            },
        )
        # Give this browser its own scan tray (see dashboard.workflow).
        # Only the page load hands one out, never an API call, so a page
        # that was already open keeps its current folders until reloaded
        # and parallel API calls can't race each other into two trays.
        if tray_id_from_request(request) is None:
            resp.set_cookie(
                TRAY_COOKIE,
                new_tray_id(),
                max_age=400 * 24 * 3600,   # browsers cap cookies at 400 days
                path="/",
                httponly=True,
                samesite="lax",
            )
        return resp

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/version")
    def api_version() -> JSONResponse:
        """Git short-hash + commit date of the running checkout. Used by
        the nav bar to confirm an update.bat run on Kim/Nicky's PC
        actually picked up the latest code without us guessing."""
        import subprocess
        try:
            sha = subprocess.check_output(
                ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
                stderr=subprocess.DEVNULL, timeout=2,
            ).decode().strip()
            date = subprocess.check_output(
                ["git", "-C", str(REPO_ROOT), "log", "-1", "--format=%cd",
                 "--date=format:%Y-%m-%d %H:%M"],
                stderr=subprocess.DEVNULL, timeout=2,
            ).decode().strip()
            subject = subprocess.check_output(
                ["git", "-C", str(REPO_ROOT), "log", "-1", "--format=%s"],
                stderr=subprocess.DEVNULL, timeout=2,
            ).decode().strip()
        except Exception as e:
            return JSONResponse({"sha": "?", "date": "?", "subject": str(e)})
        return JSONResponse({
            "sha":     sha,
            "date":    date,
            "subject": subject,
        })

    @app.get("/api/products")
    def api_products() -> JSONResponse:
        """Return the full 22-product catalog + tile layout."""
        # Rebuild each call so edits to products.yaml in dev show up on
        # a browser refresh without a server bounce. It's a few-ms pure-
        # python loop — no reason to cache.
        bundle = app.state.bundle
        return JSONResponse(build_catalog(bundle))

    @app.get("/api/template-preview/{template_id}")
    def api_template_preview(template_id: str, variant: str = "") -> FileResponse:
        """
        Serve <repo_root>/templates/<template_id>/preview.jpg (or
        preview_cdef.jpg when ?variant=cdef is passed).

        Locked down to allowed filenames so this route can't be abused
        to read spec.yaml, source.json, or walk out of the templates
        tree. Template IDs come from products.yaml and are slugs like
        "16x12-c-mount" — we reject anything with a slash or a leading
        dot as a belt-and-braces check.
        """
        if "/" in template_id or "\\" in template_id or template_id.startswith("."):
            raise HTTPException(status_code=400, detail="invalid template id")
        # Choose the filename based on the variant query param.
        filename = "preview_cdef.jpg" if variant == "cdef" else _ALLOWED_PREVIEW_NAME
        preview_path = TEMPLATES_DIR / template_id / filename
        # Resolve and confirm it's still inside TEMPLATES_DIR.
        try:
            resolved = preview_path.resolve(strict=True)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="preview not found")
        if TEMPLATES_DIR.resolve() not in resolved.parents:
            raise HTTPException(status_code=400, detail="invalid template id")
        return FileResponse(resolved, media_type="image/jpeg")

    @app.get("/api/config")
    def api_config(request: Request) -> JSONResponse:
        """
        Return ONE/ and TWO/ paths with existence flags so the dashboard
        can show a red banner if the folders are missing.

        Shape:
            {
              "one": {"path": "/Users/nicky/Desktop/ONE", "exists": true},
              "two": {"path": "/Users/nicky/Desktop/TWO", "exists": true},
              "ok":  true
            }
        """
        try:
            cfg = pcfg.load()
        except pcfg.ConfigError as e:
            return JSONResponse(
                {"ok": False, "error": str(e)},
                status_code=500,
            )

        tray = tray_dirs(cfg, request)
        one_path = tray.picture_dir   # "ONE" = picture_dir in config
        two_path = tray.card_dir      # "TWO" = card_dir in config

        def _info(p: Path) -> dict[str, Any]:
            return {
                "path":   str(p) if p else None,
                "exists": bool(p and p.exists()),
            }

        one = _info(one_path)
        two = _info(two_path)
        return JSONResponse({
            "ok":  one["exists"] and two["exists"],
            "one": one,
            "two": two,
        })

    # --- Workflow routes (/api/match, /api/mockup, /api/list) --------- #
    register_workflow_routes(app)
    register_team_review_routes(app)
    register_ads_routes(app)
    register_cron_health_routes(app)
    register_custom_mugs_routes(app)

    return app


# Module-level app instance for `uvicorn dashboard.app:app` invocation.
# dashboard.server uses the factory directly, so this is just a
# convenience for devs running uvicorn by hand.
app = create_app()
