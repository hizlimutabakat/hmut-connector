"""Yerel sözleşme, sunucunun yayınladığı alan özetiyle birebir aynı olmalı.

Özet: https://hizlimutabakat.com/api/v1/public/docs/connector-contract
Sunucu sözleşmesi değişince dosya yenilenir; fark varsa bu test hangi alanda olduğunu söyler.
"""

from __future__ import annotations

import json
from importlib import resources

import pytest

from hmut.contracts import CONTRACTS, DOCUMENT_TYPES, json_schema

SERVER = json.loads(
    (resources.files("hmut") / "templates" / "contract" / "connector-contract.json").read_text(
        encoding="utf-8"
    )
)
#: Bağlayıcının bilerek daha katı olduğu yerler (sunucu varsayar veya kabul eder)
STRICTER = {("transactions", "para_birimi", "required"), ("cari_cards", "cari_tipi", "enum")}
#: Yalnızca parçalı görüntüyü desteklemeyen eski sunucuya giden alanlar
LEGACY_ONLY = {("period_balances", "email"), ("period_balances", "cari_tipi")}


def _local_spec(entity: str) -> dict[str, dict]:
    schema = json_schema(entity)
    out = {}
    for name, prop in schema["properties"].items():
        variants = [v for v in prop.get("anyOf", [prop]) if v.get("type") != "null"]
        spec: dict = {"required": name in schema.get("required", [])}
        for variant in variants:
            for key in ("maxLength", "minLength", "enum", "format", "minimum", "exclusiveMinimum"):
                if key in variant:
                    spec[key] = variant[key]
            if "const" in variant:
                spec["enum"] = [variant["const"]]
        out[name] = spec
    return out


#: Müşterinin eşleştirdiği veri değil; bağlayıcının kontrolü üretir (hmut.reconcile)
GENERATED = {"balance_differences"}


@pytest.mark.parametrize("entity", sorted(set(SERVER["entities"]) - GENERATED))
def test_fields_match_server(entity):
    server = SERVER["entities"][entity]
    local = _local_spec(entity)
    extra = {n for n in local if (entity, n) not in LEGACY_ONLY} - set(server)
    assert not extra, f"sunucuda olmayan alan: {extra}"
    missing = set(server) - set(local)
    assert not missing, f"bağlayıcıda olmayan alan: {missing}"
    for name, spec in server.items():
        for key in ("maxLength", "minLength", "enum", "format", "minimum", "exclusiveMinimum"):
            want, have = spec.get(key), local[name].get(key)
            if key == "enum" and want and have:
                want, have = sorted(want), sorted(have)
            if (entity, name, key) not in STRICTER:
                assert want == have, (entity, name, key, want, have)
        if (entity, name, "required") not in STRICTER:
            assert spec["required"] == local[name]["required"], (entity, name)


def test_document_types_and_entities_match():
    assert list(DOCUMENT_TYPES) == SERVER["document_types"]
    assert set(SERVER["entities"]) - GENERATED == {n for n, c in CONTRACTS.items() if c.supported}


def test_no_currency_is_assumed():
    from hmut.mapping import check_mapping, map_rows

    mapping = {"erp_kayit_id": "ID", "cari_kod": "K", "belge_tarihi": "T", "borc": "B"}
    assert any("para_birimi" in p["message"] for p in check_mapping("transactions", mapping))
    result = map_rows(
        "transactions",
        {**mapping, "para_birimi": "PB"},
        [{"ID": 1, "K": "A", "T": "2026-01-01", "B": "5", "PB": None}],
    )
    assert not result.rows and "para_birimi" in result.errors[0]["hata"]


def test_workspace_contains_field_dictionary(tmp_path):
    from hmut.workspace import init_workspace

    init_workspace(tmp_path, mode="transactions")
    text = (tmp_path / "schemas" / "FIELDS.md").read_text(encoding="utf-8")
    for entity, fields in SERVER["entities"].items():
        section = text.split(f"## {entity} ")[1].split("\n## ")[0]
        assert all(f"| `{name}` |" in section for name in fields), entity
