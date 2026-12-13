"""Ideal v1 tests: credential-less URIs, server-side decryption, and hardened DEV cache."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from sailor import ConnectionOption, Consumer, InitOption, defaults
from sailor.connection import ResolvedConnection, parse_uri, resolve_connection
from sailor.dev import dev_cache_path
from sailor.volume import WATCH_DEBOUNCE_SECONDS

from .fakes import Harness


class AppSecrets(BaseModel):
    db_pass: str
    api_key: str


def test_parse_uri_accepts_credential_less_sailor_uri():
    parsed = parse_uri("sailor://sailor.example.com:7766/payments/checkout?scheme=https")
    assert parsed.addr == "https://sailor.example.com:7766"
    assert parsed.namespace == "payments"
    assert parsed.app == "checkout"
    assert parsed.access_key == ""
    assert parsed.secret_key == ""

    h = Harness(
        env={
            "SAILOR_URI": "sailor://sailor.example.com/payments/checkout?scheme=https",
            "SAILOR_TOKEN": "slr_app_opaque_token",
        }
    )
    conn = resolve_connection(
        InitOption(resources=[defaults.secrets_pull_default(AppSecrets)]),
        deps=h.deps(),
    )
    assert conn.source == "env_uri"
    assert conn.addr == "https://sailor.example.com"
    assert conn.namespace == "payments"
    assert conn.app == "checkout"
    assert conn.access_key == ""
    assert conn.secret_key == ""
    assert conn.token == "slr_app_opaque_token"


def test_pull_sends_server_decrypt_header_and_skips_local_decryption():
    h = Harness(
        env={
            "SAILOR_URI": "sailor://sailor.example.com/payments/checkout?scheme=https",
            "SAILOR_TOKEN": "slr_app_opaque_token",
        }
    )
    h.server.set_resource(
        "secret",
        b'{"db_pass":"p1","api_key":"k1"}',
        version="1",
        encrypted="true",
        decrypted="true",
    )

    c = Consumer(
        InitOption(
            resources=[defaults.secrets_pull_default(AppSecrets)],
            http_client=h.http_client(),
            logger=h.logger,
            watch=False,
        ),
        _deps=h.deps(),
    )
    c.start()
    try:
        got = c.get("secret", AppSecrets)
        assert got == AppSecrets(db_pass="p1", api_key="k1")

        gets = h.server.resource_gets("secret")
        assert len(gets) == 1
        assert gets[0].headers.get("x-sailor-decrypt") == "server"
        assert gets[0].headers.get("x-token") == "slr_app_opaque_token"

        # Poll update with new server-decrypted value works cleanly too.
        h.server.set_resource(
            "secret",
            b'{"db_pass":"p2","api_key":"k2"}',
            version="2",
            encrypted="true",
            decrypted="true",
        )
        h.clock.wait_for_waiters(2)
        h.clock.advance(15.0)
        h.clock.wait_for_waiters(2)
        assert c.get("secret", AppSecrets) == AppSecrets(db_pass="p2", api_key="k2")
    finally:
        c.close()


def test_dev_server_decrypted_cache_0600_and_plaintext_local_override():
    h = Harness(
        env={
            "SAILOR_URI": "sailor://sailor.example.com/payments/checkout?scheme=https",
            "SAILOR_TOKEN": "slr_usr_opaque_token",
        }
    )
    h.server.set_resource(
        "secret",
        b'{"db_pass":"from-server","api_key":"k1"}',
        version="4",
        encrypted="true",
        decrypted="true",
    )

    # 1. Cold fetch caches plaintext JSON with 0700/0600 modes and decrypted=True in sidecar.
    c1 = Consumer(
        InitOption(
            connection=ConnectionOption(env="dev"),
            resources=[defaults.secrets_dev_default(AppSecrets)],
            http_client=h.http_client(),
            logger=h.logger,
            watch=False,
        ),
        _deps=h.deps(),
    )
    c1.start()
    try:
        assert c1.get("secret", AppSecrets) == AppSecrets(db_pass="from-server", api_key="k1")
        rc = ResolvedConnection(
            source="env_uri",
            addr="https://sailor.example.com",
            namespace="payments",
            app="checkout",
            env="dev",
        )
        cache_p = dev_cache_path(h.home, rc, "secret")
        meta_p = Path(f"{cache_p}.meta.json")
        assert h.fs.dir_modes[cache_p.parent] == 0o700
        assert h.fs.file_modes[cache_p] == 0o600
        assert h.fs.file_modes[meta_p] == 0o600
        meta = json.loads(h.fs.read_bytes(meta_p))
        assert meta["decrypted"] is True
    finally:
        c1.close()

    # 2. Local edit of plaintext secret file loads as local_override without keys.
    h.fs.write_bytes(cache_p, b'{"db_pass":"local-override","api_key":"k-local"}')
    c2 = Consumer(
        InitOption(
            connection=ConnectionOption(env="dev"),
            resources=[defaults.secrets_dev_default(AppSecrets)],
            http_client=h.http_client(),
            logger=h.logger,
            watch=True,
        ),
        _deps=h.deps(),
    )
    c2.start()
    try:
        assert c2.get("secret", AppSecrets) == AppSecrets(
            db_pass="local-override", api_key="k-local"
        )
        assert len(h.logger.by_name("resource.local_override")) >= 1

        # Live reload on subsequent plaintext edit also works without keys.
        h.fs.write_bytes(cache_p, b'{"db_pass":"live-edit","api_key":"k-live"}')
        h.watcher.emit(str(cache_p), kind="modified")
        h.clock.wait_for_timers(1)
        h.clock.advance(WATCH_DEBOUNCE_SECONDS)
        assert c2.get("secret", AppSecrets) == AppSecrets(db_pass="live-edit", api_key="k-live")
    finally:
        c2.close()


def test_volume_mode_reads_plaintext_secret_without_secret_key():
    h = Harness(
        env={
            "SAILOR_URI": "sailor://sailor.example.com/payments/checkout?scheme=https",
            "SAILOR_TOKEN": "slr_app_opaque_token",
        }
    )
    vol_file = Path("/etc/sailor/secret/_secret")
    h.fs.write_bytes(vol_file, b'{"db_pass":"vol-pass","api_key":"vol-key"}')

    c = Consumer(
        InitOption(
            resources=[defaults.secrets_default(AppSecrets)],
            http_client=h.http_client(),
            logger=h.logger,
            watch=False,
        ),
        _deps=h.deps(),
    )
    c.start()
    try:
        assert c.get("secret", AppSecrets) == AppSecrets(db_pass="vol-pass", api_key="vol-key")
    finally:
        c.close()
