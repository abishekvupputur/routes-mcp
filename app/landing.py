"""Landing page for browsers at /mcp — what Authentik's "Routes MCP" tile opens.

Server info, how to connect, and a
card per tool with its parameters. Only for signed-in users: a browser opening
/mcp (Accept: text/html, no bearer token) goes through an Authentik login (OIDC
code flow + PKCE, same OAuth client as the MCP proxy) and gets a signed session
cookie. Who may use the app is decided in Authentik (its policies on the Routes
MCP application); anyone Authentik lets through gets the page. MCP clients send a bearer token or ask for JSON/SSE, so their
requests pass straight through to FastMCP. "/" redirects to /mcp, and
/mcp?format=json (with a session) returns the raw status.
"""

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .common import http

VERSION = (Path(__file__).parent.parent / "VERSION").read_text().strip()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
CALLBACK_PATH = "/landing/callback"
SESSION_COOKIE, FLOW_COOKIE = "routes_mcp_session", "routes_mcp_login"
SESSION_TTL = 8 * 3600
_oidc: dict = {}
APIS = "Routes · Places · Weather · DWD · MVG/MVV · Transitous"


def _type_label(prop: dict) -> str:
    """Readable type for a JSON-schema property ('string', 'DRIVE | WALK', 'string[]')."""
    options = [o for o in prop.get("anyOf", [prop]) if o.get("type") != "null"]
    labels = []
    for o in options:
        if "enum" in o:
            labels.append(" | ".join(map(str, o["enum"])))
        elif o.get("type") == "array":
            items = o.get("items", {})
            labels.append(f"({' | '.join(map(str, items['enum']))})[]" if "enum" in items
                          else f"{items.get('type', 'any')}[]")
        else:
            labels.append({"integer": "number"}.get(o.get("type"), o.get("type", "any")))
    return " | ".join(labels)


async def _tool_summaries(mcp: FastMCP) -> list[dict]:
    out = []
    for tool in await mcp.list_tools():
        schema = tool.parameters or {}
        required = set(schema.get("required", []))
        out.append({
            "name": tool.name,
            # Like the old page: the description up to the EXAMPLES section.
            "description": (tool.description or "").split("EXAMPLES:")[0].strip(),
            "params": [{
                "name": name,
                "type": _type_label(prop),
                "required": name in required,
                "description": (prop.get("description") or "").split("\n")[0],
            } for name, prop in schema.get("properties", {}).items()],
        })
    return out


def _render(tools: list[dict], public_url: str) -> str:
    e = html.escape
    cards = []
    for t in tools:
        rows = "".join(
            f'<div class="param"><span class="param-name">{e(p["name"])}'
            f'{"<sup class=param-required>*</sup>" if p["required"] else ""}</span>'
            f'<span class="param-type">{e(p["type"])}</span>'
            f'<span class="param-desc">{e(p["description"])}</span></div>'
            for p in t["params"]
        )
        params = (f'<div class="params-label">Parameters <span style="color:#1e3a5f">(*required)</span></div>'
                  f'<div class="params">{rows}</div>') if rows else ""
        cards.append(
            f'<div class="tool-card"><div class="tool-header"><span class="tool-name">{e(t["name"])}</span></div>'
            f'<div class="tool-desc">{e(t["description"])}</div>{params}</div>'
        )
    mcp_url = e(public_url.rstrip("/") + "/mcp")
    return PAGE.format(version=VERSION, count=len(tools), apis=e(APIS), mcp_url=mcp_url, tools="".join(cards))


# ── Browser session: signed cookies, keyed off the server's JWT signing key ────

def _key() -> bytes:
    return hashlib.sha256(("landing:" + os.environ["JWT_SIGNING_KEY"]).encode()).digest()


def _sign(data: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
    return body + "." + hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()


def _unsign(value: str | None) -> dict | None:
    """The cookie's payload if the signature is valid and it hasn't expired."""
    if not value or "." not in value:
        return None
    body, sig = value.rsplit(".", 1)
    if not hmac.compare_digest(sig, hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body))
    except ValueError:
        return None
    return data if data.get("exp", 0) > time.time() else None


def _set_cookie(resp: Response, name: str, value: str, max_age: int) -> None:
    resp.set_cookie(name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="lax")


# ── OIDC login against Authentik ───────────────────────────────────────────────

# Cloudflare challenges the default "python-httpx" User-Agent coming from this
# server's data-center IP, so calls to Authentik identify themselves.
IDP_HEADERS = {"User-Agent": f"routes-mcp/{VERSION} (+{PUBLIC_URL})"}


async def _oidc_config() -> dict:
    if not _oidc:
        resp = await http.get(os.environ["OIDC_CONFIG_URL"], headers=IDP_HEADERS)
        resp.raise_for_status()
        _oidc.update(resp.json())
    return _oidc


async def _start_login() -> Response:
    cfg = await _oidc_config()
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    resp = RedirectResponse(cfg["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code",
        "client_id": os.environ["OIDC_CLIENT_ID"],
        "redirect_uri": PUBLIC_URL + CALLBACK_PATH,
        "scope": "openid email profile",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }), status_code=302)
    _set_cookie(resp, FLOW_COOKIE, _sign({"state": state, "verifier": verifier, "exp": time.time() + 600}), 600)
    return resp


async def _finish_login(request: Request) -> Response:
    params = request.query_params
    if params.get("error"):
        return PlainTextResponse(f"Login failed: {params.get('error_description') or params['error']}", 403)
    flow = _unsign(request.cookies.get(FLOW_COOKIE))
    if not flow or not hmac.compare_digest(flow["state"], params.get("state", "")):
        return PlainTextResponse("Login expired or invalid — open Routes MCP from Authentik again.", 400)

    cfg = await _oidc_config()
    token = await http.post(cfg["token_endpoint"], data={
        "grant_type": "authorization_code",
        "code": params.get("code", ""),
        "redirect_uri": PUBLIC_URL + CALLBACK_PATH,
        "code_verifier": flow["verifier"],
    }, auth=(os.environ["OIDC_CLIENT_ID"], os.environ["OIDC_CLIENT_SECRET"]), headers=IDP_HEADERS)
    if token.status_code != 200:
        return PlainTextResponse("Login failed (token exchange).", 403)
    info = await http.get(cfg["userinfo_endpoint"],
                          headers={**IDP_HEADERS, "Authorization": f"Bearer {token.json()['access_token']}"})
    if info.status_code != 200:
        return PlainTextResponse("Login failed (user info).", 403)
    email = (info.json().get("email") or "").lower()

    resp = RedirectResponse("/mcp", status_code=302)
    _set_cookie(resp, SESSION_COOKIE, _sign({"email": email, "exp": time.time() + SESSION_TTL}), SESSION_TTL)
    resp.delete_cookie(FLOW_COOKIE, path="/")
    return resp


# ── Middleware in front of FastMCP ─────────────────────────────────────────────

def _is_browser(request: Request) -> bool:
    return "authorization" not in request.headers and "text/html" in request.headers.get("accept", "")


class LandingGate:
    """Serves the login-protected landing page to browsers on GET /mcp and passes
    everything else (MCP traffic, OAuth endpoints, metadata) through untouched."""

    def __init__(self, app: ASGIApp, mcp: FastMCP) -> None:
        self.app, self.mcp = app, mcp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        path, method = scope["path"], scope["method"]

        if path == "/" and method in ("GET", "HEAD"):
            response = RedirectResponse("/mcp", status_code=302)
        elif path == CALLBACK_PATH:
            response = await _finish_login(request)
        elif path == "/mcp" and method == "GET" and _is_browser(request):
            if _unsign(request.cookies.get(SESSION_COOKIE)):
                response = await self._page(request)
            else:
                response = await _start_login()
        else:
            return await self.app(scope, receive, send)
        await response(scope, receive, send)

    async def _page(self, request: Request) -> Response:
        tools = await _tool_summaries(self.mcp)
        if request.query_params.get("format") == "json":
            response = JSONResponse({
                "server": "routes-mcp", "version": VERSION, "status": "ok",
                "auth": "oauth",
                "tools": [t["name"] for t in tools],
            })
        else:
            response = HTMLResponse(_render(tools, PUBLIC_URL))
        response.headers["Cache-Control"] = "no-store"
        return response


PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Routes MCP</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>📍</text></svg>">
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
           background: #0f1117; color: #e2e8f0; min-height: 100vh; padding: 2rem 1rem; }}
    .container {{ max-width: 860px; margin: 0 auto; }}
    .header {{ display: flex; align-items: center; gap: 1rem; margin-bottom: 2rem;
              padding-bottom: 1.5rem; border-bottom: 1px solid #1e2433; }}
    .header-icon {{ font-size: 2.5rem; line-height: 1; }}
    .header-title {{ font-size: 1.5rem; font-weight: 700; color: #f8fafc; }}
    .header-sub {{ font-size: 0.875rem; color: #64748b; margin-top: 0.2rem; }}
    .status {{ margin-left: auto; display: flex; align-items: center; gap: 0.5rem; background: #0d2318;
              border: 1px solid #16623a; border-radius: 9999px; padding: 0.35rem 0.9rem;
              font-size: 0.8rem; color: #4ade80; font-weight: 500; }}
    .status-dot {{ width: 8px; height: 8px; border-radius: 50%; background: #4ade80;
                  box-shadow: 0 0 6px #4ade80; animation: pulse 2s infinite; }}
    @keyframes pulse {{ 0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.4; }} }}
    .meta {{ display: flex; gap: 1.5rem; margin-bottom: 2rem; flex-wrap: wrap; }}
    .meta-item {{ font-size: 0.8rem; color: #64748b; }}
    .meta-item span {{ color: #94a3b8; font-weight: 500; }}
    .section-heading {{ font-size: 0.75rem; font-weight: 600; text-transform: uppercase;
                       letter-spacing: 0.1em; color: #475569; margin-bottom: 1rem; }}
    .connect {{ background: #161b27; border: 1px solid #1e2a3a; border-radius: 10px;
               padding: 1.25rem 1.5rem; margin-bottom: 2.5rem; font-size: 0.85rem;
               color: #94a3b8; line-height: 1.7; }}
    .connect b {{ color: #e2e8f0; font-weight: 600; }}
    .connect ol {{ margin: 0.5rem 0 0.75rem 1.25rem; }}
    .url-row {{ display: flex; gap: 0.5rem; align-items: center; margin: 0.25rem 0 0.75rem; flex-wrap: wrap; }}
    code, .url {{ font-family: 'SF Mono', 'Cascadia Code', 'Fira Code', Consolas, monospace; font-size: 0.82rem;
                 color: #60a5fa; background: #0c1929; border: 1px solid #1e3a5f; border-radius: 6px;
                 padding: 0.15rem 0.5rem; }}
    .url {{ padding: 0.35rem 0.7rem; }}
    button {{ font: inherit; font-size: 0.75rem; color: #94a3b8; background: #1e2433; border: 1px solid #2d3748;
             border-radius: 6px; padding: 0.3rem 0.7rem; cursor: pointer; }}
    button:hover {{ color: #e2e8f0; border-color: #2d4a6e; }}
    .tools {{ display: flex; flex-direction: column; gap: 1rem; }}
    .tool-card {{ background: #161b27; border: 1px solid #1e2a3a; border-radius: 10px;
                 padding: 1.25rem 1.5rem; transition: border-color 0.15s; }}
    .tool-card:hover {{ border-color: #2d4a6e; }}
    .tool-header {{ display: flex; align-items: center; gap: 0.75rem; margin-bottom: 0.75rem; }}
    .tool-name {{ font-family: 'SF Mono', 'Cascadia Code', 'Fira Code', Consolas, monospace; font-size: 0.9rem;
                 font-weight: 600; color: #60a5fa; background: #0c1929; border: 1px solid #1e3a5f;
                 border-radius: 6px; padding: 0.2rem 0.6rem; }}
    .tool-desc {{ font-size: 0.85rem; color: #94a3b8; line-height: 1.6; margin-bottom: 0.875rem; white-space: pre-line; }}
    .params-label {{ font-size: 0.7rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em;
                    color: #334155; margin-bottom: 0.5rem; }}
    .params {{ display: flex; flex-direction: column; gap: 0.35rem; }}
    .param {{ display: grid; grid-template-columns: auto auto 1fr; gap: 0.5rem 0.75rem; align-items: baseline; font-size: 0.8rem; }}
    .param-name {{ font-family: 'SF Mono', 'Cascadia Code', Consolas, monospace; color: #c084fc; white-space: nowrap; }}
    .param-type {{ color: #f59e0b; font-size: 0.72rem; }}
    .param-required {{ color: #ef4444; font-size: 0.65rem; vertical-align: super; }}
    .param-desc {{ color: #475569; line-height: 1.4; }}
    @media (max-width: 600px) {{ .param {{ grid-template-columns: 1fr; gap: 0.1rem; }} .status {{ display: none; }} }}
    .footer {{ margin-top: 3rem; padding-top: 1.5rem; border-top: 1px solid #1e2433; font-size: 0.75rem;
              color: #334155; text-align: center; }}
    .footer a {{ color: #475569; }}
  </style>
</head>
<body>
<div class="container">

  <div class="header">
    <div class="header-icon">📍</div>
    <div>
      <div class="header-title">Routes MCP</div>
      <div class="header-sub">Model Context Protocol server · FastMCP</div>
    </div>
    <div class="status"><div class="status-dot"></div>Online</div>
  </div>

  <div class="meta">
    <div class="meta-item">Version <span>{version}</span></div>
    <div class="meta-item">Transport <span>Streamable HTTP</span></div>
    <div class="meta-item">Auth <span>OAuth</span></div>
    <div class="meta-item">Tools <span>{count}</span></div>
    <div class="meta-item">APIs <span>{apis}</span></div>
  </div>

  <div class="section-heading">Connect</div>
  <div class="connect">
    <b>Server URL</b>
    <div class="url-row"><span class="url" id="mcp-url">{mcp_url}</span>
      <button onclick="navigator.clipboard.writeText(document.getElementById('mcp-url').textContent);this.textContent='Copied'">Copy</button></div>
    <b>Claude (web, desktop, mobile)</b>
    <ol>
      <li>Settings → Connectors → <b>Add custom connector</b></li>
      <li>Name <code>Routes</code>, URL as above. Leave OAuth client ID/secret empty</li>
      <li>Connect → approve → <b>sign in</b></li>
    </ol>
    <b>Claude Code</b>
    <div class="url-row"><code>claude mcp add --transport http routes {mcp_url}</code></div>
    Then <code>/mcp</code> → routes → Authenticate. Any MCP client with OAuth support works the same way.
  </div>

  <div class="section-heading">Available Tools</div>
  <div class="tools">{tools}</div>

  <div class="footer">
    MCP endpoint {mcp_url} (OAuth required) · <a href="?format=json">/mcp?format=json</a> for raw status
  </div>
</div>
</body>
</html>
"""
