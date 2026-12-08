"""SEC-4 会话清理 / SEC-2 哈希情报 / SEC-4 出网探针 / 构型级联。"""

from __future__ import annotations

import datetime as dt

from vnokh.services.egress import EgressProbe, EgressVerdict
from vnokh.services.hash_intel import HashIntelStore, sha256_text
from vnokh.services.poisoning import PoisonScanner, PoisonVerdict
from vnokh.services.session_store import SessionStore
from vnokh.services.variant_catalog import cascade


def test_session_expires_after_retention() -> None:
    clock = {"now": dt.datetime(2026, 1, 1, tzinfo=dt.UTC)}

    def now():
        return clock["now"]

    store = SessionStore(retention_days=7, clock=now)
    ctx = store.get_or_create("s1", user_id="u1")
    ctx.next_turn()
    assert store.count() == 1

    clock["now"] = clock["now"] + dt.timedelta(days=8)
    removed = store.purge_expired()
    assert removed == 1
    assert store.count() == 0


def test_session_purge_user() -> None:
    store = SessionStore()
    store.get_or_create("a", user_id="u1")
    store.get_or_create("b", user_id="u2")
    assert store.purge_user("u1") == 1
    assert store.count() == 1


def test_hash_intel_blocks_poison_scan() -> None:
    text = "harmless document content for hash intel test only"
    store = HashIntelStore()
    digest = store.add_text(text)
    scanner = PoisonScanner(hash_intel=store)
    result = scanner.scan(text)
    assert result.verdict is PoisonVerdict.MALICIOUS
    assert digest == sha256_text(text)
    assert any(f.code == "known_malicious_hash" for f in result.findings)


def test_egress_probe_flags_public_host() -> None:
    probe = EgressProbe()
    ok = probe.check_url("http://127.0.0.1:8000/v1")
    assert ok.verdict is EgressVerdict.PASS
    bad = probe.check_url("https://api.openai.com/v1")
    assert bad.verdict is EgressVerdict.FAIL


def test_variant_cascade_levels() -> None:
    brands = cascade()
    assert brands["level"] == "brand"
    assert "星河" in brands["options"]
    models = cascade(brand="星河")
    assert "X5" in models["options"]
    years = cascade(brand="星河", model="X5")
    assert "2022" in years["options"]
    variants = cascade(brand="星河", model="X5", model_year="2022")
    assert "旗舰版" in variants["options"]
    leaf = cascade(brand="星河", model="X5", model_year="2022", variant="旗舰版")
    assert "纯电" in leaf["powertrains"]
    assert "CN" in leaf["markets"]
