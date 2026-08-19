"""Secret resolution, with Infisical stubbed at the HTTP boundary."""

import json

import pytest

from tokenpulse.core.secrets import SecretResolver, parse_env_file


INFISICAL = {
    "enabled": True,
    "api_url": "http://infisical.test:8080",
    "project_id": "proj-123",
    "env": "prod",
    "path": "/",
    "client_id_secret": "INFISICAL_CLIENT_ID",
    "client_secret_secret": "INFISICAL_CLIENT_SECRET",
}


def write_secrets(tmp_path, body):
    path = tmp_path / "secrets.env"
    path.write_text(body, encoding="utf-8")
    return path


class FakeAPI:
    """Records requests and answers login + single-secret reads."""

    def __init__(self, secrets, expires_in=2592000, fail_first_read=None):
        self.secrets = secrets
        self.expires_in = expires_in
        # HTTP status the first read should fail with, or None for no failure.
        self.fail_first_read = fail_first_read
        self.calls = []
        self.logins = 0

    def __call__(self, path, payload=None, token=None):
        self.calls.append(path)
        if path.startswith("/api/v1/auth"):
            self.logins += 1
            if payload.get("clientId") != "cid" or payload.get("clientSecret") != "csec":
                return 401, None
            return 200, {"accessToken": "tok-%d" % self.logins,
                         "expiresIn": self.expires_in}
        if self.fail_first_read is not None:
            status, self.fail_first_read = self.fail_first_read, None
            return status, None
        name = path.split("/api/v3/secrets/raw/")[1].split("?")[0]
        if name not in self.secrets:
            return 404, None
        return 200, {"secret": {"secretValue": self.secrets[name]}}


def build(tmp_path, api, body="INFISICAL_CLIENT_ID=cid\nINFISICAL_CLIENT_SECRET=csec\n"):
    resolver = SecretResolver(secrets_file=write_secrets(tmp_path, body),
                              infisical=INFISICAL)
    resolver._request = api
    return resolver


def test_env_file_parsing_handles_export_quotes_and_comments(tmp_path):
    path = write_secrets(tmp_path, "\n".join([
        "# a comment",
        "export QUOTED='single'",
        'DOUBLE="double"',
        "PLAIN=plain",
        "EMPTY=",
        "novalue",
    ]))
    values = parse_env_file(path)
    assert values == {"QUOTED": "single", "DOUBLE": "double",
                      "PLAIN": "plain", "EMPTY": ""}


def test_environment_wins_over_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "from-env")
    resolver = SecretResolver(secrets_file=write_secrets(
        tmp_path, "OPENAI_ADMIN_KEY=from-file\n"))
    assert resolver.get("OPENAI_ADMIN_KEY") == "from-env"


def test_prefixed_environment_variable_is_found(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPULSE_OPENAI_ADMIN_KEY", "prefixed")
    resolver = SecretResolver(secrets_file=tmp_path / "missing.env")
    assert resolver.get("OPENAI_ADMIN_KEY") == "prefixed"


def test_file_wins_over_infisical(tmp_path):
    api = FakeAPI({"OPENAI_ADMIN_KEY": "from-infisical"})
    resolver = build(tmp_path, api,
                     "INFISICAL_CLIENT_ID=cid\nINFISICAL_CLIENT_SECRET=csec\n"
                     "OPENAI_ADMIN_KEY=from-file\n")
    assert resolver.get("OPENAI_ADMIN_KEY") == "from-file"
    assert api.calls == []


def test_infisical_fetches_when_file_has_no_value(tmp_path):
    api = FakeAPI({"OPENAI_ADMIN_KEY": "sk-admin-live"})
    resolver = build(tmp_path, api)
    assert resolver.get("OPENAI_ADMIN_KEY") == "sk-admin-live"
    assert api.calls[0].startswith("/api/v1/auth/universal-auth/login")
    assert "workspaceId=proj-123" in api.calls[1]
    assert "environment=prod" in api.calls[1]


def test_access_token_is_reused_across_lookups(tmp_path):
    api = FakeAPI({"A": "1", "B": "2"})
    resolver = build(tmp_path, api)
    assert resolver.get("A") == "1"
    assert resolver.get("B") == "2"
    assert api.logins == 1


def test_expired_token_triggers_a_fresh_login(tmp_path):
    api = FakeAPI({"A": "1", "B": "2"}, expires_in=0)
    resolver = build(tmp_path, api)
    resolver.get("A")
    resolver._token_expires = 0.0  # pretend the clock moved past the TTL
    resolver.get("B")
    assert api.logins == 2


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failure_retries_once_with_a_new_token(tmp_path, status):
    api = FakeAPI({"A": "1"}, fail_first_read=status)
    resolver = build(tmp_path, api)
    assert resolver.get("A") == "1"
    assert api.logins == 2


def test_missing_secret_does_not_burn_a_second_login(tmp_path):
    """A 404 means the secret is absent. Re-authenticating cannot fix that."""
    api = FakeAPI({})
    resolver = build(tmp_path, api)
    assert resolver.get("NOPE") is None
    assert api.logins == 1
    assert len([c for c in api.calls if "secrets/raw" in c]) == 1


def test_unreachable_server_does_not_retry(tmp_path):
    api = FakeAPI({"A": "1"}, fail_first_read=None)
    api_calls = []

    def dead(path, payload=None, token=None):
        api_calls.append(path)
        if path.startswith("/api/v1/auth"):
            return 200, {"accessToken": "t", "expiresIn": 100}
        return None, None  # connection never landed

    resolver = build(tmp_path, dead)
    assert resolver.get("A") is None
    assert len([c for c in api_calls if "secrets/raw" in c]) == 1


def test_identity_credentials_are_never_fetched_from_infisical(tmp_path):
    """The bootstrap credential cannot come from the thing it unlocks."""
    api = FakeAPI({"INFISICAL_CLIENT_ID": "cid", "INFISICAL_CLIENT_SECRET": "csec"})
    resolver = SecretResolver(secrets_file=tmp_path / "missing.env",
                              infisical=INFISICAL)
    resolver._request = api
    assert resolver.get("OPENAI_ADMIN_KEY") is None
    assert api.calls == []


def test_missing_secret_returns_none_not_empty_string(tmp_path):
    api = FakeAPI({})
    resolver = build(tmp_path, api)
    assert resolver.get("NOT_THERE") is None
    assert resolver.get("NOT_THERE", "fallback") == "fallback"


def test_disabled_infisical_is_never_contacted(tmp_path):
    api = FakeAPI({"OPENAI_ADMIN_KEY": "nope"})
    resolver = SecretResolver(secrets_file=tmp_path / "missing.env",
                              infisical=dict(INFISICAL, enabled=False))
    resolver._request = api
    assert resolver.get("OPENAI_ADMIN_KEY") is None
    assert api.calls == []


def test_resolution_is_cached_so_a_second_read_costs_nothing(tmp_path):
    api = FakeAPI({"A": "1"})
    resolver = build(tmp_path, api)
    resolver.get("A")
    before = len(api.calls)
    resolver.get("A")
    assert len(api.calls) == before


def test_loaded_names_never_exposes_values(tmp_path):
    resolver = SecretResolver(secrets_file=write_secrets(
        tmp_path, "OPENAI_ADMIN_KEY=sk-admin-secret\nINGEST_TOKEN=abc\n"))
    names = resolver.loaded_names()
    assert names == ["INGEST_TOKEN", "OPENAI_ADMIN_KEY"]
    assert "sk-admin-secret" not in json.dumps(names)
