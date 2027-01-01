"""
main.py — FastAPI application: Meta webhook + admin dashboard.
Refactored to use MongoDB (pymongo) instead of SQLAlchemy.
"""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote, urlencode

from bson import ObjectId
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pymongo.database import Database

import models
import services
from database import get_db, get_database

load_dotenv()

import auth

# ---------------------------------------------------------------------------
# Initialization
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Meta Leads Central Hub",
    description="Central que recebe, armazena e distribui leads da Meta para instâncias de CRM dos clientes.",
    version="2.0.0",
)

templates = Jinja2Templates(directory="templates")

META_VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "")
META_APP_SECRET = os.getenv("META_APP_SECRET", "")
META_APP_ID = os.getenv("META_APP_ID", "")

# URL pública do servidor (obrigatória quando o serviço fica atrás de proxy/ngrok)
# Ex: PUBLIC_URL=https://leads.meudominio.com.br
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")

OAUTH_SCOPE = (
    "pages_show_list,pages_read_engagement,pages_manage_metadata,"
    "pages_manage_ads,leads_retrieval,business_management,ads_read"
)


def build_callback_url(request: Request) -> str:
    """
    Retorna a URI de callback completa para o OAuth da Meta.
    Prioridade:
      1. Variável de ambiente PUBLIC_URL (garante HTTPS e domínio correto em produção).
      2. Cabeçalhos de proxy X-Forwarded-Proto e X-Forwarded-Host (apenas quando TRUST_PROXY_HEADERS=true).
      3. URL detectada do request original com HTTPS forçado para domínios públicos.
    """
    if PUBLIC_URL:
        return f"{PUBLIC_URL}/oauth/callback"

    scheme = request.base_url.scheme
    host = request.base_url.netloc

    if auth.TRUST_PROXY_HEADERS:
        fwd_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if fwd_proto in ("http", "https"):
            scheme = fwd_proto
        fwd_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        if auth.is_valid_host_header(fwd_host):
            host = fwd_host

    if not auth.is_valid_host_header(host):
        host = request.base_url.netloc

    if scheme not in ("http", "https"):
        scheme = "https"

    # Se for um domínio público (não localhost/127.0.0.1), força HTTPS para evitar problemas de proxy
    host_only = host.split(":", 1)[0].lower()
    if host_only not in ("localhost", "127.0.0.1"):
        scheme = "https"

    return f"{scheme}://{host}/oauth/callback"


def _build_facebook_oauth_url(app_id: str, redirect_uri: str, state: str) -> str:
    """Builds a properly URL-encoded Facebook OAuth dialog URL with signed state."""
    query = urlencode({
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "scope": OAUTH_SCOPE,
        "response_type": "code",
        "auth_type": "rerequest",
        "state": state,
    })
    return f"https://www.facebook.com/v19.0/dialog/oauth?{query}"


def _ensure_indexes(db: Database):
    """Creates MongoDB indexes on first startup for performance and TTL cleanup."""
    db.leads.create_index("lead_id", unique=True, background=True)
    db.leads.create_index("status", background=True)
    db.leads.create_index("created_at", background=True)
    db.instance_mappings.create_index("form_id", sparse=True, background=True)
    db.instance_mappings.create_index("page_id", sparse=True, background=True)
    db.meta_connections.create_index("page_id", unique=True, background=True)
    db.onboarding_sessions.create_index("session_token", unique=True, background=True)
    db.onboarding_sessions.create_index("expires_at", expireAfterSeconds=0, background=True)


# Create indexes on startup
@app.on_event("startup")
async def startup_event():
    db = get_database()
    _ensure_indexes(db)
    # Also ensure index on review_logs for fast last-record lookup
    db.review_logs.create_index("started_at", background=True)
    logger.info("MongoDB indexes ensured.")

    if not META_VERIFY_TOKEN:
        logger.warning("META_VERIFY_TOKEN não configurado — GET /webhook rejeitará verificações.")
    if not META_APP_SECRET:
        logger.warning("META_APP_SECRET não configurado — validação HMAC de POST /webhook desabilitada (não use em produção).")
    if not auth.is_configured():
        logger.warning("ADMIN_PASSWORD não configurado — login no painel administrativo está bloqueado.")

    # Start the background lead review scheduler (every 6 hours)
    asyncio.create_task(schedule_lead_reviews())


async def schedule_lead_reviews():
    """
    Background coroutine that runs the lead review job every 6 hours.
    Wrapped in a try/except so any failure never crashes the main server.
    """
    INTERVAL_SECONDS = 6 * 60 * 60  # 6 hours
    # Small initial delay to let the server fully start
    await asyncio.sleep(30)
    while True:
        try:
            logger.info("[LeadReview] Background scheduler triggered.")
            db = get_database()
            results = await asyncio.to_thread(
                services.review_and_recover_leads,
                db,
                6,
                "auto",
            )
            logger.info(f"[LeadReview] Scheduler done: {results}")
        except Exception as e:
            logger.error(f"[LeadReview] Scheduler error (non-fatal): {e}")
        await asyncio.sleep(INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def verify_meta_signature(payload_body: bytes, signature_header: Optional[str]) -> bool:
    """Validates the HMAC-SHA256 signature sent by Meta."""
    if not META_APP_SECRET:
        logger.warning("META_APP_SECRET não configurado — aceitando webhook sem assinatura (modo dev).")
        return True
    if not signature_header:
        return False
    expected = "sha256=" + hmac.new(
        META_APP_SECRET.encode("utf-8"), payload_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _parse_object_id(raw_id: str, label: str = "registro") -> ObjectId:
    """Validates and parses a MongoDB ObjectId, returning 400 on malformed input."""
    if not ObjectId.is_valid(raw_id):
        raise HTTPException(status_code=400, detail=f"ID de {label} inválido.")
    return ObjectId(raw_id)


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _render_safe_error_html(
    title: str,
    paragraphs: list[str],
    *,
    back_url: Optional[str] = None,
    back_label: Optional[str] = None,
    status_code: int = 400,
) -> HTMLResponse:
    """Renders an escaped HTML error page immune to reflected XSS."""
    escaped_title = html.escape(title)
    body_parts = [f"<h2>{escaped_title}</h2>"]
    for text in paragraphs:
        body_parts.append(f"<p>{html.escape(text)}</p>")
    if back_url and back_label:
        safe_href = html.escape(auth.safe_next_url(back_url), quote=True)
        body_parts.append(f"<p><a href='{safe_href}'>{html.escape(back_label)}</a></p>")
    content = (
        "<!DOCTYPE html><html lang='pt-BR'><head><meta charset='UTF-8'>"
        f"<title>{escaped_title}</title>"
        "<style>body{font-family:Inter,system-ui,sans-serif;background:#0d0f17;color:#e2e8f0;"
        "max-width:640px;margin:48px auto;padding:0 20px;line-height:1.6;}a{color:#4f7fff;}</style>"
        "</head><body>" + "".join(body_parts) + "</body></html>"
    )
    return HTMLResponse(content=content, status_code=status_code)


async def require_csrf(request: Request, csrf_token: str = Form(default="")):
    """FastAPI dependency validating the session-bound CSRF token on admin POST routes."""
    submitted = csrf_token or request.headers.get("x-csrf-token", "")
    if not auth.verify_session_csrf(request, submitted):
        raise HTTPException(
            status_code=403,
            detail="Token CSRF inválido ou expirado. Recarregue a página e tente novamente.",
        )


def _apply_security_headers(request: Request, response) -> None:
    """Attaches standard defensive HTTP headers to every response."""
    path = request.url.path
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")

    if path in ("/docs", "/redoc") or path.startswith("/docs/"):
        csp = "frame-ancestors 'none'; base-uri 'self'"
    else:
        csp = (
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "script-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
    response.headers.setdefault("Content-Security-Policy", csp)

    if auth.is_https_request(request):
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )

    if (
        path in PROTECTED_EXACT_PATHS
        or path.startswith(PROTECTED_PREFIXES)
        or path in ("/login", "/logout", "/oauth/callback")
        or path.startswith("/onboard/")
    ):
        response.headers.setdefault("Cache-Control", "no-store")


# ---------------------------------------------------------------------------
# Autenticação do Painel (Login / Logout)
# ---------------------------------------------------------------------------

PROTECTED_EXACT_PATHS = {"/", "/docs", "/redoc", "/openapi.json"}
PROTECTED_PREFIXES = ("/mappings", "/leads/", "/admin/", "/connections/", "/api/leads", "/docs/")


@app.middleware("http")
async def require_login_middleware(request: Request, call_next):
    """Protects dashboard, admin, docs and /api/leads routes and attaches security headers."""
    path = request.url.path
    session_cookie = request.cookies.get(auth.COOKIE_NAME)
    current_user = auth.verify_session_token(session_cookie)
    request.state.user = current_user
    request.state.csrf_token = auth.csrf_for_session(session_cookie) if current_user else ""

    is_protected = (
        path in PROTECTED_EXACT_PATHS
        or path.startswith(PROTECTED_PREFIXES)
    )
    if is_protected and not current_user:
        if path.startswith("/api/") or path == "/openapi.json":
            response = JSONResponse(
                status_code=401,
                content={"detail": "Não autenticado."},
            )
            _apply_security_headers(request, response)
            return response

        next_target = path
        if request.url.query:
            next_target = f"{path}?{request.url.query}"
        login_url = f"/login?next={quote(next_target, safe='/')}"
        response = RedirectResponse(url=login_url, status_code=303)
        _apply_security_headers(request, response)
        return response

    response = await call_next(request)
    _apply_security_headers(request, response)
    return response


@app.get("/login", response_class=HTMLResponse, tags=["Auth"])
async def login_page(request: Request, next: str = Query("/")):
    """Renders the admin login page with a double-submit CSRF token."""
    target = auth.safe_next_url(next)
    if auth.get_current_user(request):
        return RedirectResponse(url=target, status_code=303)

    existing_csrf = request.cookies.get(auth.LOGIN_CSRF_COOKIE)
    login_csrf = (
        existing_csrf
        if auth.verify_login_csrf(existing_csrf, existing_csrf)
        else auth.create_login_csrf_token()
    )

    response = templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "next_url": target,
            "error": None,
            "username": "",
            "configured": auth.is_configured(),
            "csrf_token": login_csrf,
        },
    )
    response.set_cookie(
        key=auth.LOGIN_CSRF_COOKIE,
        value=login_csrf,
        max_age=3600,
        httponly=True,
        samesite="lax",
        secure=auth.is_https_request(request),
    )
    return response


@app.post("/login", response_class=HTMLResponse, tags=["Auth"])
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
    csrf_token: str = Form(""),
):
    """Validates pre-login CSRF, rate limit and credentials, then issues an HttpOnly session cookie."""
    target = auth.safe_next_url(next)
    client_ip = auth.get_client_ip(request)
    cookie_csrf = request.cookies.get(auth.LOGIN_CSRF_COOKIE)

    def _render_login_error(error_msg: str, status_code: int, retry_after: Optional[int] = None):
        fresh_csrf = (
            cookie_csrf
            if auth.verify_login_csrf(cookie_csrf, cookie_csrf)
            else auth.create_login_csrf_token()
        )
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
        resp = templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "next_url": target,
                "error": error_msg,
                "username": username,
                "configured": auth.is_configured(),
                "csrf_token": fresh_csrf,
            },
            status_code=status_code,
            headers=headers,
        )
        resp.set_cookie(
            key=auth.LOGIN_CSRF_COOKIE,
            value=fresh_csrf,
            max_age=3600,
            httponly=True,
            samesite="lax",
            secure=auth.is_https_request(request),
        )
        return resp

    if not auth.verify_login_csrf(cookie_csrf, csrf_token):
        return _render_login_error("Sessão do formulário expirada. Recarregue e tente novamente.", 403)

    allowed, retry_after = auth.check_login_rate_limit(client_ip)
    if not allowed:
        logger.warning(f"Rate limit de login atingido para IP {client_ip}.")
        return _render_login_error(
            f"Muitas tentativas de login falhas. Aguarde {retry_after} segundo(s) e tente novamente.",
            429,
            retry_after=retry_after,
        )

    if not auth.verify_credentials(username, password):
        if auth.is_configured():
            auth.record_failed_login(client_ip)
            error_msg = "Usuário ou senha inválidos."
        else:
            error_msg = "Login desabilitado: configure ADMIN_PASSWORD no arquivo .env."
        return _render_login_error(error_msg, 401)

    auth.clear_login_failures(client_ip)
    token = auth.create_session_token(username.strip())
    response = RedirectResponse(url=target, status_code=303)
    response.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        max_age=auth.SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=auth.is_https_request(request),
    )
    response.delete_cookie(key=auth.LOGIN_CSRF_COOKIE)
    logger.info(f"Login realizado com sucesso para usuário '{username.strip()}'.")
    return response


@app.post("/logout", tags=["Auth"])
async def logout(request: Request, csrf_token: str = Form(default="")):
    """Clears the session cookie (requiring valid CSRF when logged in) and redirects to /login."""
    if auth.get_current_user(request):
        submitted = csrf_token or request.headers.get("x-csrf-token", "")
        if not auth.verify_session_csrf(request, submitted):
            raise HTTPException(status_code=403, detail="Token CSRF inválido.")
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(key=auth.COOKIE_NAME)
    return response


# ---------------------------------------------------------------------------
# Webhook Meta
# ---------------------------------------------------------------------------

@app.get("/webhook", tags=["Webhook"])
async def webhook_verify(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    """Webhook verification endpoint required by Meta."""
    if (
        META_VERIFY_TOKEN
        and hub_mode == "subscribe"
        and hub_verify_token is not None
        and hmac.compare_digest(hub_verify_token, META_VERIFY_TOKEN)
    ):
        logger.info("Webhook verified successfully by Meta.")
        return PlainTextResponse(content=hub_challenge or "")
    logger.warning("Invalid verification attempt.")
    raise HTTPException(status_code=403, detail="Verificação inválida.")


@app.post("/webhook", tags=["Webhook"])
async def webhook_receive(request: Request, db: Database = Depends(get_db)):
    """Receives lead events from Meta and processes them."""
    body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")

    if not verify_meta_signature(body, signature):
        logger.warning("Invalid or missing webhook signature.")
        raise HTTPException(status_code=403, detail="Assinatura inválida.")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Payload JSON inválido.")

    logger.info(f"Webhook received: {json.dumps(payload)[:300]}")

    for entry in payload.get("entry", []):
        page_id = entry.get("id")
        for change in entry.get("changes", []):
            if change.get("field") != "leadgen":
                continue
            value = change.get("value", {})
            lead_gen_id = value.get("leadgen_id")
            form_id = value.get("form_id")

            if not lead_gen_id:
                continue

            # Reconstruct clean, single-lead raw webhook event payload for perfect signature mirroring
            single_lead_payload = {
                "object": payload.get("object", "page"),
                "entry": [
                    {
                        "id": page_id,
                        "time": entry.get("time", int(datetime.utcnow().timestamp())),
                        "changes": [
                            {
                                "field": "leadgen",
                                "value": value
                            }
                        ]
                    }
                ]
            }

            try:
                services.process_lead_event(
                    db=db,
                    lead_gen_id=str(lead_gen_id),
                    form_id=str(form_id) if form_id else None,
                    page_id=str(page_id) if page_id else None,
                    raw_payload=single_lead_payload,
                )
            except Exception as e:
                logger.error(f"Error processing lead_gen_id={lead_gen_id}: {e}")

    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Dashboard — Leads
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse, tags=["Dashboard"])
async def dashboard_leads(
    request: Request,
    db: Database = Depends(get_db),
    page: int = Query(1, ge=1),
    status: str = Query(""),
    search: str = Query(""),
):
    """Main dashboard listing all received leads."""
    per_page = 20
    query_filter = {}

    if status:
        query_filter["status"] = status
    if search:
        safe_pattern = re.escape(search.strip()[:100])
        if safe_pattern:
            query_filter["$or"] = [
                {"lead_id": {"$regex": safe_pattern, "$options": "i"}},
                {"form_id": {"$regex": safe_pattern, "$options": "i"}},
                {"page_id": {"$regex": safe_pattern, "$options": "i"}},
            ]

    total = db.leads.count_documents(query_filter)
    raw_leads = list(
        db.leads.find(query_filter)
        .sort("created_at", -1)
        .skip((page - 1) * per_page)
        .limit(per_page)
    )

    leads_display = []
    for doc in raw_leads:
        lead = models.Lead(doc)
        leads_display.append({
            "id": lead.id,
            "lead_id": lead.lead_id,
            "form_id": lead.form_id,
            "page_id": lead.page_id,
            "status": lead.status,
            "forwarded_to": lead.forwarded_to,
            "fields": lead.get_fields(),
            "created_at": lead.created_at,
            "error_message": lead.error_message,
        })

    stats = {
        "total": db.leads.count_documents({}),
        "forwarded": db.leads.count_documents({"status": "forwarded"}),
        "failed": db.leads.count_documents({"status": "failed"}),
        "skipped": db.leads.count_documents({"status": "skipped"}),
        "received": db.leads.count_documents({"status": "received"}),
    }

    # Fetch last review log for status bar display
    last_review_doc = db.review_logs.find_one(sort=[("started_at", -1)])
    last_review = None
    if last_review_doc:
        last_review = {
            "started_at": last_review_doc.get("started_at"),
            "trigger": last_review_doc.get("trigger", "auto"),
            "recovered_leads": last_review_doc.get("recovered_leads", 0),
            "skipped_duplicates": last_review_doc.get("skipped_duplicates", 0),
            "errors": last_review_doc.get("errors", 0),
            "status": last_review_doc.get("status", "ok"),
        }

    # Read one-time review result from query params (after manual trigger redirect)
    review_result = None
    recovered_param = request.query_params.get("review_recovered")
    if recovered_param is not None:
        try:
            review_result = {
                "recovered_leads": int(recovered_param),
                "skipped_duplicates": int(request.query_params.get("review_duplicates", 0)),
                "leads_found_in_meta": int(request.query_params.get("review_found", 0)),
                "errors": int(request.query_params.get("review_errors", 0)),
            }
        except ValueError:
            review_result = None

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "leads": leads_display,
            "stats": stats,
            "page": page,
            "total": total,
            "per_page": per_page,
            "status_filter": status,
            "search": search,
            "total_pages": max(1, (total + per_page - 1) // per_page),
            "last_review": last_review,
            "review_result": review_result,
        },
    )


@app.post("/leads/{lead_id}/retry", tags=["Dashboard"], dependencies=[Depends(require_csrf)])
async def retry_lead(lead_id: str, db: Database = Depends(get_db)):
    """Reprocesses a lead with failed or skipped status."""
    oid = _parse_object_id(lead_id, "lead")
    doc = db.leads.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Lead não encontrado.")

    raw_payload = doc.get("raw_payload", {})
    db.leads.update_one(
        {"_id": oid},
        {"$set": {"status": "received", "error_message": None, "updated_at": datetime.utcnow()}}
    )
    lead = models.Lead(doc)

    services.process_lead_event(
        db=db,
        lead_gen_id=lead.lead_id,
        form_id=lead.form_id,
        page_id=lead.page_id,
        raw_payload=raw_payload,
    )
    return RedirectResponse(url="/", status_code=303)


@app.post("/admin/review-leads", tags=["Dashboard"], dependencies=[Depends(require_csrf)])
async def manual_review_leads(
    db: Database = Depends(get_db),
    hours: int = Form(24, ge=1, le=168),
):
    """
    Manually triggers the lead review & recovery job from the dashboard.
    Redirects back to / with the result summary as query parameters.
    """
    try:
        results = await asyncio.to_thread(
            services.review_and_recover_leads,
            db,
            hours,
            "manual",
        )
    except Exception as e:
        logger.error(f"Manual review error: {e}")
        results = {"recovered_leads": 0, "skipped_duplicates": 0, "leads_found_in_meta": 0, "errors": 1}

    redirect_url = (
        f"/?review_recovered={results.get('recovered_leads', 0)}"
        f"&review_duplicates={results.get('skipped_duplicates', 0)}"
        f"&review_found={results.get('leads_found_in_meta', 0)}"
        f"&review_errors={results.get('errors', 0)}"
    )
    return RedirectResponse(url=redirect_url, status_code=303)


# ---------------------------------------------------------------------------
# Dashboard — Instance Mappings
# ---------------------------------------------------------------------------

@app.get("/mappings", response_class=HTMLResponse, tags=["Mappings"])
async def list_mappings(request: Request, db: Database = Depends(get_db)):
    """Lists instance mappings and active Meta page connections."""
    mappings = []
    for doc in db.instance_mappings.find().sort("client_name", 1):
        m = models.InstanceMapping(doc)
        m.onboard_path = f"/onboard/{auth.create_onboard_token(m.id)}"
        mappings.append(m)

    connections = [
        models.MetaConnection(doc)
        for doc in db.meta_connections.find().sort("page_name", 1)
    ]

    app_id = META_APP_ID
    admin_oauth_url = ""
    admin_oauth_state = None
    if app_id:
        redirect_uri = build_callback_url(request)
        current_user = getattr(request.state, "user", None) or auth.get_current_user(request) or "admin"
        admin_oauth_state = auth.create_oauth_state("admin", current_user)
        admin_oauth_url = _build_facebook_oauth_url(app_id, redirect_uri, admin_oauth_state)

    response = templates.TemplateResponse(
        request=request,
        name="mappings.html",
        context={
            "mappings": mappings,
            "connections": connections,
            "app_id": app_id,
            "admin_oauth_url": admin_oauth_url,
            "onboard_ttl_hours": auth.ONBOARD_LINK_TTL_HOURS,
        },
    )
    if admin_oauth_state:
        response.set_cookie(
            key=auth.OAUTH_STATE_COOKIE,
            value=admin_oauth_state,
            max_age=auth.OAUTH_STATE_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=auth.is_https_request(request),
        )
    return response


@app.post("/mappings/create", tags=["Mappings"], dependencies=[Depends(require_csrf)])
async def create_mapping(
    db: Database = Depends(get_db),
    client_name: str = Form(...),
    form_id: str = Form(""),
    page_id: str = Form(""),
    crm_url: str = Form(...),
    crm_auth_token: str = Form(""),
    crm_payload_type: str = Form("raw"),
):
    """Creates a new CRM instance mapping."""
    try:
        validated_url = auth.validate_crm_url(crm_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    payload_type = crm_payload_type.strip()
    if payload_type not in ("raw", "resolved"):
        raise HTTPException(status_code=400, detail="Formato de envio ao CRM inválido.")

    now = datetime.utcnow()
    db.instance_mappings.insert_one({
        "client_name": client_name.strip(),
        "form_id": form_id.strip() or None,
        "page_id": page_id.strip() or None,
        "crm_url": validated_url,
        "crm_auth_token": crm_auth_token.strip() or None,
        "crm_payload_type": payload_type,
        "active": True,
        "created_at": now,
        "updated_at": now,
    })
    return RedirectResponse(url="/mappings", status_code=303)


@app.post("/mappings/{mapping_id}/toggle", tags=["Mappings"], dependencies=[Depends(require_csrf)])
async def toggle_mapping(mapping_id: str, db: Database = Depends(get_db)):
    """Activates or deactivates a mapping."""
    oid = _parse_object_id(mapping_id, "mapeamento")
    doc = db.instance_mappings.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Mapeamento não encontrado.")
    db.instance_mappings.update_one(
        {"_id": oid},
        {"$set": {"active": not doc.get("active", True), "updated_at": datetime.utcnow()}}
    )
    return RedirectResponse(url="/mappings", status_code=303)


@app.post("/mappings/{mapping_id}/delete", tags=["Mappings"], dependencies=[Depends(require_csrf)])
async def delete_mapping(mapping_id: str, db: Database = Depends(get_db)):
    """Removes a mapping."""
    oid = _parse_object_id(mapping_id, "mapeamento")
    result = db.instance_mappings.delete_one({"_id": oid})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Mapeamento não encontrado.")
    return RedirectResponse(url="/mappings", status_code=303)


# ---------------------------------------------------------------------------
# Dashboard — OAuth 2.0 (Facebook Login)
# ---------------------------------------------------------------------------

@app.get("/oauth/callback", tags=["OAuth"])
async def oauth_callback(
    request: Request,
    code: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    error_description: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    db: Database = Depends(get_db)
):
    """
    Receives the Facebook Login return.
    Requires a signed anti-CSRF `state` matching the browser's OAuth state cookie:
    - flow == 'onboard' → client onboarding flow (stores tokens server-side, renders page selector).
    - flow == 'admin'   → authenticated admin flow (connects all pages, redirects to /mappings).
    """
    redirect_uri = build_callback_url(request)
    logger.info(
        f"OAuth callback recebido. redirect_uri={redirect_uri} | "
        f"state={'presente' if state else 'ausente'} | code={'presente' if code else 'ausente'} | error={error}"
    )

    state_cookie = request.cookies.get(auth.OAUTH_STATE_COOKIE)
    parsed_state = auth.verify_oauth_state(state)
    if (
        not state
        or not parsed_state
        or not state_cookie
        or not hmac.compare_digest(state, state_cookie)
    ):
        logger.warning("OAuth callback rejeitado: state ausente, expirado ou incompatível com cookie.")
        resp = _render_safe_error_html(
            "Sessão de autorização inválida ou expirada",
            [
                "Não foi possível validar a origem desta autorização OAuth.",
                "Inicie o processo novamente a partir do link de conexão.",
            ],
            status_code=400,
        )
        resp.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
        return resp

    flow, subject = parsed_state

    # Validate flow-specific authorization
    mapping_doc = None
    if flow == "admin":
        current_user = auth.get_current_user(request)
        if not current_user or not hmac.compare_digest(current_user, subject):
            logger.warning("Tentativa não autenticada no fluxo OAuth de administrador.")
            resp = _render_safe_error_html(
                "Acesso não autorizado",
                ["Você precisa estar autenticado no painel administrativo para conectar páginas."],
                back_url="/login",
                back_label="Ir para Login",
                status_code=403,
            )
            resp.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
            return resp
        back_url = "/mappings"
        back_label = "Voltar para Mapeamentos"
    else:
        if ObjectId.is_valid(subject):
            mapping_doc = db.instance_mappings.find_one({"_id": ObjectId(subject)})
        if not mapping_doc:
            resp = _render_safe_error_html(
                "Erro: Mapeamento não encontrado",
                ["O link de onboarding é inválido ou o mapeamento foi removido."],
                status_code=404,
            )
            resp.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
            return resp
        back_url = f"/onboard/{auth.create_onboard_token(subject, ttl_hours=1)}"
        back_label = "Voltar para Integração"

    if error:
        error_msg = f"{error}: {error_description}" if error_description else error
        logger.error(f"Erro OAuth da Meta: {error_msg}")
        resp = _render_safe_error_html(
            "Erro de autorização da Meta",
            [f"Erro: {error_msg}"],
            back_url=back_url,
            back_label=back_label,
            status_code=400,
        )
        resp.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
        return resp

    if not code:
        resp = _render_safe_error_html(
            "Código de autorização ausente",
            ["A Meta não retornou o código de autorização OAuth."],
            back_url=back_url,
            back_label=back_label,
            status_code=400,
        )
        resp.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
        return resp

    user_token = services.exchange_code_for_user_token(code, redirect_uri)
    if not user_token:
        logger.error(f"Falha ao trocar o code pelo token. redirect_uri utilizado: {redirect_uri}")
        resp = _render_safe_error_html(
            "Erro: Falha ao obter token de acesso",
            [
                "A troca do código de autorização falhou. O motivo mais comum é um redirect_uri incompatível.",
                f"redirect_uri utilizado nesta chamada: {redirect_uri}",
                "Verifique se esse endereço está cadastrado exatamente igual nas Configurações do App Meta → Produtos → Facebook Login → URIs de redirecionamento OAuth válidos.",
                "Se estiver rodando atrás de um proxy/ngrok, configure PUBLIC_URL no seu .env.",
            ],
            back_url=back_url,
            back_label=back_label,
            status_code=400,
        )
        resp.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
        return resp

    pages = services.fetch_user_pages(user_token)
    logger.info(f"OAuth: {len(pages)} página(s) retornada(s) pela Meta para este usuário.")

    # ── CLIENT FLOW: store tokens server-side, expose only id & name to HTML ──
    if flow == "onboard":
        client_name = mapping_doc.get("client_name", "seu cliente")
        valid_pages = [
            {
                "id": str(p["id"]),
                "name": str(p.get("name", "")),
                "access_token": str(p["access_token"]),
            }
            for p in pages
            if p.get("id") and p.get("access_token")
        ]

        session_token = secrets.token_urlsafe(32)
        binding_secret = auth.create_onboard_binding()
        now = datetime.utcnow()

        if valid_pages:
            db.onboarding_sessions.insert_one({
                "session_token": session_token,
                "binding_hash": _hash_secret(binding_secret),
                "mapping_id": subject,
                "user_access_token": user_token,
                "pages": valid_pages,
                "created_at": now,
                "expires_at": now + timedelta(minutes=auth.ONBOARD_SESSION_TTL_MINUTES),
            })

        public_pages = [{"id": p["id"], "name": p["name"]} for p in valid_pages]
        response = templates.TemplateResponse(
            request=request,
            name="select_page.html",
            context={
                "client_name": client_name,
                "onboarding_token": session_token,
                "pages": public_pages,
            },
        )
        response.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
        if valid_pages:
            response.set_cookie(
                key=auth.ONBOARD_BINDING_COOKIE,
                value=binding_secret,
                max_age=auth.ONBOARD_SESSION_TTL_MINUTES * 60,
                httponly=True,
                samesite="lax",
                secure=auth.is_https_request(request),
            )
        return response

    # ── ADMIN FLOW: connect all pages automatically ──
    if not pages:
        logger.warning(
            "OAuth admin: nenhuma página retornada pela Meta. Verifique se o usuário é administrador de alguma Página do Facebook."
        )
        resp = _render_safe_error_html(
            "Nenhuma página encontrada",
            [
                "A autenticação foi bem-sucedida, mas a Meta não retornou nenhuma Página do Facebook para este usuário.",
                "Verifique se o usuário é administrador de alguma Página, se a permissão pages_show_list foi concedida e se o usuário é testador caso o App esteja em desenvolvimento.",
            ],
            back_url="/mappings",
            back_label="Voltar para Mapeamentos",
            status_code=200,
        )
        resp.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
        return resp

    connected_count = 0
    failed_pages = []
    now = datetime.utcnow()
    for page in pages:
        page_id = page["id"]
        page_name = page["name"]
        page_token = page["access_token"]

        subscribed = services.subscribe_page_to_app(page_id, page_token)
        if not subscribed:
            logger.warning(f"Falha ao inscrever webhook para página {page_name} ({page_id}).")
            failed_pages.append(page_name)

        db.meta_connections.update_one(
            {"page_id": page_id},
            {"$set": {
                "page_id": page_id,
                "page_name": page_name,
                "page_access_token": page_token,
                "user_access_token": user_token,
                "connected_by": "Admin Central",
                "active": True,
                "updated_at": now,
            }, "$setOnInsert": {"created_at": now}},
            upsert=True
        )
        connected_count += 1
        logger.info(f"Página conectada: {page_name} ({page_id}) | webhook_ok={page_name not in failed_pages}")

    response = RedirectResponse(url=f"/mappings?oauth_success={connected_count}", status_code=303)
    response.delete_cookie(key=auth.OAUTH_STATE_COOKIE)
    return response


# ---------------------------------------------------------------------------
# Client Onboarding
# ---------------------------------------------------------------------------

@app.get("/onboard/{mapping_token}", response_class=HTMLResponse, tags=["Onboarding"])
async def onboard_landing(
    request: Request,
    mapping_token: str,
    db: Database = Depends(get_db)
):
    """Personalized landing page for the client to start Facebook Login via a signed expiring link."""
    mapping_id = auth.verify_onboard_token(mapping_token)
    doc = None
    if mapping_id and ObjectId.is_valid(mapping_id):
        doc = db.instance_mappings.find_one({"_id": ObjectId(mapping_id)})

    if not doc:
        return _render_safe_error_html(
            "Link inválido ou expirado",
            ["Este link de onboarding não é válido ou já expirou. Solicite um novo link ao administrador."],
            status_code=404,
        )

    app_id = META_APP_ID
    oauth_url = ""
    client_oauth_state = None
    if app_id:
        redirect_uri = build_callback_url(request)
        client_oauth_state = auth.create_oauth_state("onboard", mapping_id)
        oauth_url = _build_facebook_oauth_url(app_id, redirect_uri, client_oauth_state)

    response = templates.TemplateResponse(
        request=request,
        name="onboard_landing.html",
        context={
            "client_name": doc.get("client_name", ""),
            "app_id": app_id,
            "oauth_url": oauth_url,
        },
    )
    if client_oauth_state:
        response.set_cookie(
            key=auth.OAUTH_STATE_COOKIE,
            value=client_oauth_state,
            max_age=auth.OAUTH_STATE_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=auth.is_https_request(request),
        )
    return response


@app.post("/onboard/complete", tags=["Onboarding"])
async def onboard_complete(
    request: Request,
    onboarding_token: str = Form(...),
    page_id: str = Form(...),
    db: Database = Depends(get_db)
):
    """
    Completes client onboarding using the server-side OAuth session:
    - Verifies the one-time onboarding session token and browser-binding cookie.
    - Ensures the selected page_id belongs to the authorized pages from Meta.
    - Registers webhook on the selected page and links page_id to the client's InstanceMapping.
    """
    binding_cookie = request.cookies.get(auth.ONBOARD_BINDING_COOKIE)
    if not binding_cookie:
        return _render_safe_error_html(
            "Sessão expirada",
            ["Sua sessão de conexão expirou ou foi aberta em outro navegador. Inicie novamente pelo link de onboarding."],
            status_code=400,
        )

    now = datetime.utcnow()
    session_doc = db.onboarding_sessions.find_one({
        "session_token": onboarding_token,
        "expires_at": {"$gt": now},
    })
    if not session_doc or not hmac.compare_digest(
        _hash_secret(binding_cookie),
        session_doc.get("binding_hash", ""),
    ):
        resp = _render_safe_error_html(
            "Sessão de onboarding inválida ou expirada",
            ["Esta sessão já expirou ou já foi utilizada. Solicite ou abra novamente o link de onboarding."],
            status_code=400,
        )
        resp.delete_cookie(key=auth.ONBOARD_BINDING_COOKIE)
        return resp

    selected_page = next(
        (p for p in session_doc.get("pages", []) if str(p.get("id")) == str(page_id)),
        None,
    )
    if not selected_page:
        return _render_safe_error_html(
            "Página inválida",
            ["A página selecionada não pertence à autorização atual."],
            status_code=400,
        )

    # Atomically consume the one-time session to prevent replay
    consumed = db.onboarding_sessions.find_one_and_delete({"_id": session_doc["_id"]})
    if not consumed:
        resp = _render_safe_error_html(
            "Sessão já utilizada",
            ["Esta sessão de conexão já foi concluída."],
            status_code=400,
        )
        resp.delete_cookie(key=auth.ONBOARD_BINDING_COOKIE)
        return resp

    mapping_id = consumed["mapping_id"]
    doc = db.instance_mappings.find_one({"_id": ObjectId(mapping_id)}) if ObjectId.is_valid(mapping_id) else None
    if not doc:
        resp = _render_safe_error_html(
            "Mapeamento não encontrado",
            ["O mapeamento associado a este onboarding não existe mais."],
            status_code=404,
        )
        resp.delete_cookie(key=auth.ONBOARD_BINDING_COOKIE)
        return resp

    client_name = doc.get("client_name", "")
    page_name = selected_page["name"]
    page_access_token = selected_page["access_token"]
    user_access_token = consumed["user_access_token"]

    subscribed = services.subscribe_page_to_app(page_id, page_access_token)
    if not subscribed:
        logger.warning(f"Onboarding {client_name}: could not subscribe webhook for page {page_name}.")

    db.meta_connections.update_one(
        {"page_id": page_id},
        {"$set": {
            "page_id": page_id,
            "page_name": page_name,
            "page_access_token": page_access_token,
            "user_access_token": user_access_token,
            "connected_by": client_name,
            "active": True,
            "updated_at": now,
        }, "$setOnInsert": {"created_at": now}},
        upsert=True
    )

    db.instance_mappings.update_one(
        {"_id": ObjectId(mapping_id)},
        {"$set": {"page_id": page_id, "updated_at": now}}
    )

    logger.info(f"Onboarding complete: client={client_name}, page={page_name} ({page_id}), mapping_id={mapping_id}")

    response = templates.TemplateResponse(
        request=request,
        name="onboard_success.html",
        context={
            "client_name": client_name,
            "page_name": page_name,
            "page_id": page_id,
        },
    )
    response.delete_cookie(key=auth.ONBOARD_BINDING_COOKIE)
    return response


@app.post("/connections/{connection_id}/toggle", tags=["Mappings"], dependencies=[Depends(require_csrf)])
async def toggle_connection(connection_id: str, db: Database = Depends(get_db)):
    """Activates or deactivates a page connection."""
    doc = db.meta_connections.find_one({"page_id": connection_id})
    if not doc and ObjectId.is_valid(connection_id):
        doc = db.meta_connections.find_one({"_id": ObjectId(connection_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Conexão não encontrada.")
    db.meta_connections.update_one(
        {"_id": doc["_id"]},
        {"$set": {"active": not doc.get("active", True), "updated_at": datetime.utcnow()}}
    )
    return RedirectResponse(url="/mappings", status_code=303)


@app.post("/connections/{connection_id}/delete", tags=["Mappings"], dependencies=[Depends(require_csrf)])
async def delete_connection(connection_id: str, db: Database = Depends(get_db)):
    """Removes a page connection."""
    result = db.meta_connections.delete_one({"page_id": connection_id})
    if result.deleted_count == 0 and ObjectId.is_valid(connection_id):
        result = db.meta_connections.delete_one({"_id": ObjectId(connection_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Conexão não encontrada.")
    return RedirectResponse(url="/mappings", status_code=303)


# ---------------------------------------------------------------------------
# REST API (for external integrations)
# ---------------------------------------------------------------------------

@app.get("/api/leads", tags=["API"])
async def api_list_leads(
    db: Database = Depends(get_db),
    status: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """REST API to list leads."""
    query_filter = {}
    if status:
        query_filter["status"] = status

    total = db.leads.count_documents(query_filter)
    raw_leads = list(
        db.leads.find(query_filter)
        .sort("created_at", -1)
        .skip(offset)
        .limit(limit)
    )

    return {
        "total": total,
        "results": [
            {
                "id": str(doc.get("_id")),
                "lead_id": doc.get("lead_id"),
                "form_id": doc.get("form_id"),
                "page_id": doc.get("page_id"),
                "status": doc.get("status"),
                "forwarded_to": doc.get("forwarded_to"),
                "fields": doc.get("fields_json", {}),
                "created_at": doc.get("created_at").isoformat() if doc.get("created_at") else None,
            }
            for doc in raw_leads
        ],
    }


@app.get("/api/leads/{lead_id}", tags=["API"])
async def api_get_lead(lead_id: str, db: Database = Depends(get_db)):
    """Returns a specific lead by its Meta lead_id."""
    doc = db.leads.find_one({"lead_id": lead_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Lead não encontrado.")
    lead = models.Lead(doc)
    return {
        "id": lead.id,
        "lead_id": lead.lead_id,
        "form_id": lead.form_id,
        "page_id": lead.page_id,
        "ad_id": lead.ad_id,
        "ad_name": lead.ad_name,
        "adset_id": lead.adset_id,
        "adset_name": lead.adset_name,
        "campaign_id": lead.campaign_id,
        "campaign_name": lead.campaign_name,
        "platform": lead.platform,
        "status": lead.status,
        "forwarded_to": lead.forwarded_to,
        "forward_response": lead.forward_response,
        "error_message": lead.error_message,
        "fields": lead.get_fields(),
        "raw_payload": doc.get("raw_payload"),
        "created_at": lead.created_at.isoformat() if lead.created_at else None,
        "updated_at": lead.updated_at.isoformat() if lead.updated_at else None,
    }
