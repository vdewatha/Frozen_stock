"""The sign-in check judges the path the router serves, whatever the Host header says."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from types import SimpleNamespace

from app.core.security import AuthenticationMiddleware


@pytest.fixture
def client():
    configuration = SimpleNamespace(
        production_identity_required=True, auth_mode="clerk_gateway", allow_anonymous_viewer=False,
        internal_auth_secret=SecretStr("s" * 40), validate_production_configuration=lambda: [])
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, configuration=configuration)
    app.get("/api/strategies")(lambda: "private")
    app.get("/api/health")(lambda: "ok")
    return TestClient(app)


@pytest.mark.parametrize("host", ["example.test", "example.test/api/health?", "example.test/api/health#",
                                  "example.test/api/auth/config?x=", "user@example.test/api/ready?"])
def test_no_host_header_opens_a_page_that_needs_sign_in(client, host):
    assert client.get("/api/strategies", headers={"host": host}).status_code == 401


def test_open_status_pages_stay_open(client):
    assert client.get("/api/health", headers={"host": "example.test/api/strategies?"}).status_code == 200
