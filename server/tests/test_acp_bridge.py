from kaya_server import acp_bridge


def test_acp_authorization_allows_whitelisted_host(monkeypatch):
    monkeypatch.setattr(acp_bridge, "ACP_ALLOWED_IPS", "127.0.0.1")
    monkeypatch.setattr(acp_bridge, "ACP_TOKEN", "secret")

    assert acp_bridge._is_acp_authorized("127.0.0.1", "") is True


def test_acp_authorization_allows_valid_bearer_token(monkeypatch):
    monkeypatch.setattr(acp_bridge, "ACP_ALLOWED_IPS", "127.0.0.1")
    monkeypatch.setattr(acp_bridge, "ACP_TOKEN", "secret")

    assert acp_bridge._is_acp_authorized("10.0.0.99", "Bearer secret") is True


def test_acp_authorization_rejects_unknown_host_and_token(monkeypatch):
    monkeypatch.setattr(acp_bridge, "ACP_ALLOWED_IPS", "127.0.0.1")
    monkeypatch.setattr(acp_bridge, "ACP_TOKEN", "secret")

    assert acp_bridge._is_acp_authorized("10.0.0.99", "Bearer wrong") is False
