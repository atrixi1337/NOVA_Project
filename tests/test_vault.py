"""Vault, paid-provider guard, owner-only minting, per-key limits, scrubbing."""
import asyncio
import base64
import json
import os
import stat
from pathlib import Path

import pytest
from fastapi import HTTPException

import backend
import vault as V

SECRET = "sk-test-SUPERSECRETVALUE1234567890"


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture()
def vdir(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_VAULT_DIR", str(tmp_path / "nv"))
    monkeypatch.delenv("NOVA_MASTER_KEY", raising=False)
    v = V.Vault()
    monkeypatch.setattr(V, "VAULT", v)
    monkeypatch.setattr(backend._vault, "VAULT", v)
    yield tmp_path / "nv"


def test_roundtrip_and_ciphertext_hides_value(vdir):
    assert V.VAULT.put("k1", SECRET, provider="p", source="t") == "created"
    assert V.VAULT.get("k1") == SECRET
    raw = (vdir / "vault.enc").read_text()
    assert SECRET not in raw and "SUPERSECRET" not in raw
    assert (vdir / "master.key").read_text().strip() not in raw
    # fresh instance (new process) decrypts with the master key file
    v2 = V.Vault()
    assert v2.get("k1") == SECRET
    assert V.VAULT.put("k1", SECRET + "x") == "rotated"
    assert V.VAULT.meta("k1")["rotated_at"] is not None


def test_files_are_0600_and_dir_0700(vdir):
    V.VAULT.put("k1", SECRET)
    assert stat.S_IMODE((vdir / "vault.enc").stat().st_mode) == 0o600
    assert stat.S_IMODE((vdir / "master.key").stat().st_mode) == 0o600
    assert stat.S_IMODE(vdir.stat().st_mode) == 0o700


def test_tampered_metadata_fails_authentication(vdir):
    V.VAULT.put("k1", SECRET, paid=False)
    doc = json.loads((vdir / "vault.enc").read_text())
    doc["records"]["k1"]["meta"]["paid"] = True       # flip the flag on disk
    (vdir / "vault.enc").write_text(json.dumps(doc))
    assert V.Vault().get("k1") is None


def test_masked_listing_has_last4_only(vdir):
    V.VAULT.put("k1", SECRET, provider="p")
    row = V.VAULT.list_masked()[0]
    assert row["masked"].endswith(SECRET[-4:]) and SECRET not in json.dumps(row)


def test_missing_vault_degrades_to_env(vdir, monkeypatch):
    monkeypatch.setattr(backend, "INCEPTION_API_KEY", "env-key-inception")
    assert backend._provider_key("inception") == "env-key-inception"
    V.VAULT.put("inception", SECRET)
    assert backend._provider_key("inception") == SECRET     # vault wins


def test_corrupt_vault_does_not_crash(vdir, monkeypatch):
    vdir.mkdir(parents=True)
    (vdir / "vault.enc").write_text("{not json")
    monkeypatch.setattr(backend, "UPSTAGE_API_KEY", "env-up")
    assert backend._provider_key("upstage") == "env-up"


def test_admin_endpoints_never_return_keys(locked_client, vdir):
    h = {"x-nova-token": "secret-owner-pass"}
    r = locked_client.put("/api/vault/keys/zz", headers=h, json={"value": SECRET, "provider": "zz"})
    assert r.status_code == 200 and SECRET not in r.text
    for url in ("/api/vault/keys", "/api/vault/status", "/api/admin/providers", "/api/models", "/api/health"):
        t = locked_client.get(url, headers=h).text
        assert SECRET not in t and SECRET[:20] not in t, url
    assert locked_client.get("/api/vault/keys", headers=h).json()["keys"][0]["masked"].endswith(SECRET[-4:])
    assert locked_client.delete("/api/vault/keys/zz", headers=h).status_code == 200


def test_vault_endpoints_owner_only(locked_client, vdir):
    backend.AUTH_TOKENS = {"secret-owner-pass": "owner", "alice-pass": "alice"}
    assert locked_client.get("/api/vault/keys").status_code == 401
    assert locked_client.get("/api/vault/keys", headers={"x-nova-token": "alice-pass"}).status_code == 403
    assert locked_client.put("/api/vault/keys/a", headers={"x-nova-token": "alice-pass"},
                             json={"value": SECRET}).status_code == 403


def test_only_owner_can_mint_gateway_keys(locked_client):
    backend.AUTH_TOKENS = {"secret-owner-pass": "owner", "alice-pass": "alice"}
    assert locked_client.post("/api/gateway/keys", json={"name": "x"}).status_code == 401
    assert locked_client.post("/api/gateway/keys", headers={"x-nova-token": "alice-pass"}, json={"name": "x"}).status_code == 403
    r = locked_client.post("/api/gateway/keys", headers={"x-nova-token": "secret-owner-pass"}, json={"name": "mine"})
    assert r.status_code == 200
    gw = r.json()["key"]
    # a gateway key cannot mint more keys (it is not an /api actor)
    r2 = locked_client.post("/api/gateway/keys", headers={"authorization": f"Bearer {gw}"}, json={"name": "evil"})
    assert r2.status_code in (401, 403)


def test_open_mode_refuses_minting_through_proxy(client):
    r = client.post("/api/gateway/keys", headers={"cf-connecting-ip": "1.2.3.4"}, json={"name": "x"})
    assert r.status_code == 403
    assert client.post("/api/gateway/keys", json={"name": "x"}).status_code == 200   # direct loopback ok


def test_new_gateway_keys_get_default_rate_limit_and_patch(locked_client):
    h = {"x-nova-token": "secret-owner-pass"}
    j = locked_client.post("/api/gateway/keys", headers=h, json={"name": "lim"}).json()
    assert j["rate_limit_per_min"] == backend.NOVA_GATEWAY_KEY_DEFAULT_RPM
    r = locked_client.patch(f"/api/gateway/keys/{j['prefix']}", headers=h, json={"rate_limit_per_min": 1})
    assert r.status_code == 200
    gh = {"authorization": f"Bearer {j['key']}"}
    assert locked_client.get("/v1/models", headers=gh).status_code == 200      # models list is not limited
    body = {"model": "inception/mercury-3", "messages": [{"role": "user", "content": "hi"}]}

    async def fake(messages, model, api_key, provider="nova", tools=None, reasoning_effort=None, extra_params=None):
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"total_tokens": 1}}
    orig = backend.call_llm
    backend.call_llm = fake
    try:
        assert locked_client.post("/v1/chat/completions", headers=gh, json=body).status_code == 200
        assert locked_client.post("/v1/chat/completions", headers=gh, json=body).status_code == 429
    finally:
        backend.call_llm = orig


@pytest.fixture()
def paid_provider(monkeypatch):
    monkeypatch.setitem(backend.PROVIDERS, "paidx", {"label": "Paid X", "base_url": "https://x.invalid/v1",
                        "default_model": "m", "models": ["m"], "cloud": True, "paid": True})
    monkeypatch.setattr(backend, "_provider_key", lambda p: "k")
    yield "paidx"


def test_free_never_fails_over_into_paid(client, monkeypatch, paid_provider):
    monkeypatch.setattr(backend, "NOVA_FAILOVER", [paid_provider, "upstage"])
    seen = []

    async def flaky(messages, model, api_key, provider="nova", tools=None, reasoning_effort=None, extra_params=None):
        seen.append(provider)
        if provider == "inception":
            raise HTTPException(429, "limited")
        return {"choices": [{"message": {"role": "assistant", "content": "x"}}]}
    monkeypatch.setattr(backend, "call_llm", flaky)
    _, served = run(backend.call_llm_failover([{"role": "user", "content": "hi"}], "m", "k", "inception"))
    assert served == "upstage" and paid_provider not in seen


def test_paid_requested_never_fails_over_anywhere(client, monkeypatch, paid_provider):
    monkeypatch.setattr(backend, "NOVA_FAILOVER", ["upstage"])
    seen = []

    async def boom(messages, model, api_key, provider="nova", tools=None, reasoning_effort=None, extra_params=None):
        seen.append(provider)
        raise HTTPException(429, "limited")
    monkeypatch.setattr(backend, "call_llm", boom)
    with pytest.raises(HTTPException) as ei:
        run(backend.call_llm_failover([{"role": "user", "content": "hi"}], "m", "k", paid_provider))
    assert ei.value.status_code == 429 and seen == [paid_provider]


def test_paid_excluded_from_default_failover_and_default_provider(monkeypatch, paid_provider):
    monkeypatch.setattr(backend, "NOVA_FAILOVER", [paid_provider, "upstage"])
    assert backend._free_failover_chain() == ["upstage"]
    assert not backend._is_paid(backend.DEFAULT_PROVIDER)


def test_paid_flag_in_models_and_v1_models(client, paid_provider):
    m = client.get("/api/models").json()["providers"]
    assert m[paid_provider]["paid"] is True and m["inception"]["paid"] is False
    gw = client.post("/api/gateway/keys", json={"name": "t"}).json()["key"]
    data = client.get("/v1/models", headers={"authorization": f"Bearer {gw}"}).json()["data"]
    assert {d["paid"] for d in data if d["id"].startswith("paidx/")} == {True}


def test_bench_and_sanity_defaults_skip_paid(client, monkeypatch, paid_provider):
    called = []

    async def fake_chat(pid, model):
        called.append(pid)
        return {"model": model, "status": "ok", "ms": 1, "reply": "pong", "note": ""}
    monkeypatch.setattr(backend, "_sanity_chat", fake_chat)
    r = client.post("/api/providers/sanity", json={})
    assert r.status_code == 200
    import time
    for _ in range(50):
        j = client.get(f"/api/providers/sanity/{r.json()['job_id']}").json()
        if j["status"] != "running":
            break
        time.sleep(0.1)
    assert paid_provider not in j["providers"]


def test_ping_paid_requires_confirm(locked_client, monkeypatch, paid_provider):
    h = {"x-nova-token": "secret-owner-pass"}
    assert locked_client.post(f"/api/admin/providers/{paid_provider}/ping", headers=h, json={"mode": "chat"}).status_code == 400


def test_provider_rate_limit_returns_429_with_retry_after(monkeypatch):
    monkeypatch.setitem(backend.PROVIDERS, "limx", {"label": "L", "base_url": "https://x.invalid/v1",
                        "default_model": "m", "models": ["m"], "rpm": 2, "paid": False})
    backend._PROVIDER_HITS.clear()
    backend._provider_rate_check("limx"); backend._provider_rate_check("limx")
    with pytest.raises(HTTPException) as ei:
        backend._provider_rate_check("limx")
    assert ei.value.status_code == 429 and int(ei.value.headers["Retry-After"]) >= 1


def test_upstream_errors_are_scrubbed(vdir):
    V.VAULT.put("k", SECRET)
    import httpx
    resp = httpx.Response(401, text=f'{{"error":"bad key {SECRET}"}}')
    assert SECRET not in backend._clean_error(resp, "inception")
    assert "Bearer abcdefghijklmnopqrstuvwxyz0123" not in V.scrub("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123")


def test_log_filter_redacts(vdir, caplog):
    import logging
    V.VAULT.put("k", SECRET)
    V.install_log_scrubber()
    rec = logging.LogRecord("nova_poc", logging.WARNING, "f", 1, f"leak {SECRET}", (), None)
    f = V.ScrubFilter()
    f.filter(rec)
    assert SECRET not in rec.getMessage()


def test_migrate_env_moves_keys_and_drops_bare_tokens(vdir, tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"APP_PORT=8000\nINCEPTION_API_KEY={SECRET}\n# note\n{SECRET}extra-bare-token-line-aaaaaaaa\nNOVA_AUTH_PASSPHRASE=owner:abc\n")
    res = V.migrate_env(env)
    assert res["moved"] == ["inception"] and res["bare_lines_dropped"] == 1
    txt = env.read_text()
    assert SECRET not in txt and "APP_PORT=8000" in txt and "NOVA_AUTH_PASSPHRASE=owner:abc" in txt
    assert V.VAULT.get("inception") == SECRET
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_provider_registry_loads_and_unknown_is_paid(tmp_path, monkeypatch):
    pf = tmp_path / "providers.json"
    pf.write_text(json.dumps({"providers": {
        "newfree": {"label": "NF", "base_url": "https://nf.invalid/v1/", "models": ["a", "b"], "paid": False, "rpm": 10},
        "newunk": {"label": "NU", "base_url": "https://nu.invalid/v1", "models": ["a"]},
        "off": {"label": "Off", "base_url": "https://o.invalid/v1", "models": ["a"], "enabled": False, "disabled_reason": "ping 401"},
        "inception": {"paid": False, "rpm": 5}}}))
    monkeypatch.setattr(backend, "PROVIDERS_FILE", pf)
    for k in ("newfree", "newunk", "off"):
        backend.PROVIDERS.pop(k, None)
    backend._load_provider_registry()
    try:
        assert backend.PROVIDERS["newfree"]["paid"] is False and backend.PROVIDERS["newfree"]["base_url"] == "https://nf.invalid/v1"
        assert backend.PROVIDERS["newunk"]["paid"] is True            # unknown => paid
        assert "off" not in backend.PROVIDERS and backend.DISABLED_PROVIDERS["off"]["disabled_reason"]
        assert backend.PROVIDERS["inception"]["rpm"] == 5
    finally:
        for k in ("newfree", "newunk", "off"):
            backend.PROVIDERS.pop(k, None)
        backend.PROVIDERS["inception"].pop("rpm", None)
        backend.DISABLED_PROVIDERS.clear()


def test_registry_reload_drops_newly_disabled_provider(tmp_path, monkeypatch):
    pf = tmp_path / "providers.json"
    spec = {"label": "R", "base_url": "https://r.invalid/v1", "models": ["a"], "paid": False}
    pf.write_text(json.dumps({"providers": {"rr": spec}}))
    monkeypatch.setattr(backend, "PROVIDERS_FILE", pf)
    backend._load_provider_registry()
    assert "rr" in backend.PROVIDERS
    pf.write_text(json.dumps({"providers": {"rr": {**spec, "enabled": False, "disabled_reason": "ping 401"}}}))
    backend._load_provider_registry()
    assert "rr" not in backend.PROVIDERS and "rr" in backend.DISABLED_PROVIDERS
    pf.write_text("{}")
    backend._load_provider_registry()
