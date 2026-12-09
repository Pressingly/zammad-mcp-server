"""FOSS-891: platform mode against an OIDC issuer (the central broker), and real emails without a synthetic domain."""

from __future__ import annotations

import pytest
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration, OIDCProxy
from fastmcp.server.auth.providers.jwt import RSAKeyPair

from zammad_mcp import platform
from zammad_mcp.config import ConfigError
from zammad_mcp.platform import http as platform_http
from zammad_mcp.platform.identity import Identity
from zammad_mcp.platform.issuer import IssuerTokenVerifier, ZammadIssuerProvider
from zammad_mcp.platform.settings import PlatformSettings

ISSUER = "https://broker.example.test"
CLIENT = "fd-00000000-0000-4000-8000-000000000001"
ENV = {
    "MCP_BASE_URL": "https://zammad-mcp.example.test",
    "OIDC_ISSUER_URL": ISSUER + "/",
    "OIDC_CLIENT_ID": CLIENT,
    "MCP_JWT_SIGNING_KEY": "k" * 64,
    "ZAMMAD_INTERNAL_BASE_URL": "http://zammad-nginx.foss-app-zammad.svc:8080",
    "ZAMMAD_REAL_EMAILS_ONLY": "true",
    "MCP_ALLOWED_CLIENT_REDIRECT_URIS": "https://claude.ai/api/mcp/auth_callback",
}


@pytest.fixture
def discovered(monkeypatch) -> list[str]:
    seen: list[str] = []

    def fake(self, config_url, *args, **kwargs):
        seen.append(str(config_url))
        return OIDCConfiguration(
            strict=False,
            issuer=ISSUER,
            authorization_endpoint=f"{ISSUER}/authorize",
            token_endpoint=f"{ISSUER}/token",
            jwks_uri=f"{ISSUER}/.well-known/jwks.json",
        )

    monkeypatch.setattr(OIDCProxy, "get_oidc_configuration", fake)
    return seen


def test_the_issuer_turns_platform_mode_on():
    assert platform.enabled({"OIDC_ISSUER_URL": ISSUER}) is True
    assert platform.enabled({"OIDC_ISSUER_URL": " "}) is False


def test_settings_read_the_issuer_without_cognito_or_a_domain():
    settings = PlatformSettings.from_env(ENV)
    assert settings.issuer_url == ISSUER
    assert settings.user_pool_id == ""
    assert settings.default_email_domain == ""


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"COGNITO_USER_POOL_ID": "ap-southeast-1_test"}, "both set"),
        ({"OIDC_ISSUER_URL": "http://broker.example.test"}, "https origin"),
        ({"OIDC_CLIENT_SECRET": "s" * 32}, "public client"),
        ({"MCP_JWT_SIGNING_KEY": ""}, "MCP_JWT_SIGNING_KEY"),
        ({"ZAMMAD_REAL_EMAILS_ONLY": ""}, "DEFAULT_EMAIL_DOMAIN"),
        ({"DEFAULT_EMAIL_DOMAIN": "askii.ai"}, "choose one"),
    ],
)
def test_issuer_settings_refusals(overrides, message):
    with pytest.raises(ConfigError, match=message):
        PlatformSettings.from_env({**ENV, **overrides})


def test_real_emails_only_also_works_with_cognito():
    env = {k: v for k, v in ENV.items() if k != "OIDC_ISSUER_URL"}
    env.update(COGNITO_USER_POOL_ID="ap-southeast-1_test", COGNITO_AWS_REGION="ap-southeast-1")
    assert PlatformSettings.from_env(env).default_email_domain == ""


@pytest.mark.parametrize(
    ("email", "synthetic"),
    [("ada@example.test", False), ("ada", True), ("ada@", True), ("@example.test", True)],
)
def test_without_a_domain_only_real_addresses_pass(email, synthetic):
    claims = {"cognito:username": "ada"}
    assert Identity(email=email, claims=claims).is_synthetic("") is synthetic


def test_provider_discovers_from_the_issuer_and_redeems_as_a_public_client(discovered):
    provider = platform_http.build_cognito_provider(PlatformSettings.from_env(ENV), None)
    assert isinstance(provider, ZammadIssuerProvider)
    assert discovered == [f"{ISSUER}/.well-known/openid-configuration"]
    assert provider._upstream_authorization_endpoint == f"{ISSUER}/authorize"
    assert provider._upstream_token_endpoint == f"{ISSUER}/token"
    client = provider._create_upstream_oauth_client()
    assert client.client_id == CLIENT
    assert client.client_secret is None
    assert client.token_endpoint_auth_method == "none"
    verifier = provider._token_validator
    assert isinstance(verifier, IssuerTokenVerifier)
    assert verifier.audience == CLIENT
    assert verifier.issuer == ISSUER


KEYS = RSAKeyPair.generate()


def _verifier() -> IssuerTokenVerifier:
    return IssuerTokenVerifier(
        issuer=ISSUER, client_id=CLIENT, public_key=KEYS.public_key, algorithm="RS256", required_scopes=["openid"]
    )


def _token(**overrides) -> str:
    claims = {"token_use": "access", "email": "ada@example.test", "cognito:username": "ada"}
    audience = overrides.pop("audience", CLIENT)
    issuer = overrides.pop("issuer", ISSUER)
    claims.update(overrides)
    return KEYS.create_token(subject="sub-1", issuer=issuer, audience=audience, additional_claims=claims)


async def test_verifier_accepts_the_issuers_access_token_in_the_cognito_shape():
    verified = await _verifier().verify_token(_token())
    assert verified is not None
    assert verified.scopes == ["openid"]
    assert verified.claims == {"sub": "sub-1", "username": "ada", "cognito:groups": []}


@pytest.mark.parametrize(
    "overrides",
    [
        {"audience": "fd-00000000-0000-4000-8000-000000000002"},
        {"issuer": "https://other.example.test"},
        {"token_use": "id"},
        {"token_use": None},
    ],
)
async def test_verifier_refuses_another_audience_issuer_or_an_id_token(overrides):
    assert await _verifier().verify_token(_token(**overrides)) is None
