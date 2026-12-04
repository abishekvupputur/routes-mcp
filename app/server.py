"""Routes MCP — FastMCP server.

Auth: every request needs a token from your OIDC provider (tested with Authentik), either
  * interactive (Claude etc.): OIDCProxy runs the MCP OAuth flow (dynamic client
    registration, PKCE, token exchange) in front of the provider's login; or
  * machine (optional, e.g. RavensPort): a client_credentials token, checked by a JWT
    verifier (signature, issuer, audience).

Environment:
  PUBLIC_URL                 where the server is reached, e.g. https://routes.example.com
  OIDC_CONFIG_URL            the provider's .well-known/openid-configuration
  OIDC_CLIENT_ID / _SECRET   OAuth2 client credentials
  JWT_SIGNING_KEY            signs the tokens this server hands to MCP clients
  STORAGE_ENCRYPTION_KEY     Fernet key encrypting stored client registrations/tokens
  ROUTES_API                 Google Maps Platform API key
  TRANSITOUS_CONTACT         contact address sent to Transitous (default: PUBLIC_URL)
  RAVENSPORT_ISSUER          optional: issuer of client_credentials tokens (Authentik: ends in /)
  RAVENSPORT_CLIENT_ID       their audience
  MCP_AUTH_DISABLED=1        local testing only, never set in production
"""

import os

import uvicorn
from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.server.auth import MultiAuth
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from fastmcp.server.auth.providers.jwt import JWTVerifier
from key_value.aio.stores.disk import DiskStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from starlette.middleware import Middleware

from . import dwd, google, landing, mvg, transitous


def build_auth() -> MultiAuth | None:
    """Login through the OIDC provider for interactive clients (Claude), plus, if configured,
    client-credentials tokens, verified directly against the provider's signing keys."""
    if os.environ.get("MCP_AUTH_DISABLED") == "1":
        return None
    verifiers = []
    if issuer := os.environ.get("RAVENSPORT_ISSUER"):
        verifiers.append(JWTVerifier(
            jwks_uri=f"{issuer}jwks/",
            issuer=issuer,
            audience=os.environ["RAVENSPORT_CLIENT_ID"],
            algorithm="RS256",
        ))
    return MultiAuth(server=build_oidc_proxy(), verifiers=verifiers)


class AuthentikProxy(OIDCProxy):
    """Authentik only issues refresh tokens for offline_access, which MCP clients don't
    ask for. Without one, Claude's token dies after an hour and the connector drops, so
    ask for it upstream at login and on every refresh."""

    def _prepare_scopes_for_upstream_refresh(self, scopes: list[str]) -> list[str]:
        return scopes if "offline_access" in scopes else [*scopes, "offline_access"]


def build_oidc_proxy() -> OIDCProxy:
    return AuthentikProxy(
        config_url=os.environ["OIDC_CONFIG_URL"],
        client_id=os.environ["OIDC_CLIENT_ID"],
        client_secret=os.environ["OIDC_CLIENT_SECRET"],
        base_url=os.environ["PUBLIC_URL"],
        required_scopes=["openid", "profile", "email"],
        extra_authorize_params={"scope": "openid profile email offline_access"},
        jwt_signing_key=os.environ["JWT_SIGNING_KEY"],
        client_storage=FernetEncryptionWrapper(
            key_value=DiskStore(directory="/data/oauth"),
            fernet=Fernet(os.environ["STORAGE_ENCRYPTION_KEY"]),
        ),
    )


mcp = FastMCP(name="routes-mcp", auth=build_auth())
for module in (google, dwd, mvg, transitous):
    module.register(mcp)

# Browsers opening /mcp get the login-protected landing page; MCP traffic passes through.
app = mcp.http_app(middleware=[Middleware(landing.LandingGate, mcp=mcp)])


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
