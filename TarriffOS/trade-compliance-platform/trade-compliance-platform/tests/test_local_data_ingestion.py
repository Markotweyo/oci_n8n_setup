import csv
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import create_api_key
from app.config import Settings
from app.database import Database, Repos
from app.ingestion.ingest import ingest
from app.main import create_app
from app.models.schemas import Tier


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def test_nested_exports_load_hts_eccn_and_csl_without_misusing_other_files(tmp_path: Path, capsys) -> None:
    source_root = tmp_path / "source"
    hts_path = source_root / "us-tariff" / "data" / "hts.csv"
    _write_csv(
        hts_path,
        ["hts_code", "indent", "description", "general_rate", "special_rate", "column2_rate", "unit"],
        [
            {"hts_code": "8518", "indent": "0", "description": "Headphones"},
            {
                "hts_code": "8518.30.20",
                "indent": "2",
                "description": "Wireless earphones",
                "general_rate": "3.4%",
                "column2_rate": "35%",
                "unit": "No.",
            },
            {
                "hts_code": "8518.30.20.10",
                "indent": "3",
                "description": "Other",
                "unit": "No.",
            },
        ],
    )
    _write_csv(
        source_root / "export-control" / "ccl_eccns.csv",
        ["eccn", "category", "product_group", "title", "reasons_for_control", "license_exceptions", "full_text"],
        [
            {
                "eccn": "5A991",
                "category": "5",
                "product_group": "A",
                "title": "Wireless networking equipment",
                "reasons_for_control": json.dumps(["NS", "AT"]),
                "license_exceptions": json.dumps({"ENC": "Mass-market exception"}),
                "full_text": "Wireless networking equipment with the specified encryption controls.",
            }
        ],
    )
    _write_csv(
        source_root / "export-control" / "csl_entities.csv",
        ["_id", "source", "entity_number", "type", "name", "alt_names", "addresses", "programs", "source_list_url"],
        [
            {
                "_id": "csl-123",
                "source": "Test authority",
                "entity_number": "123",
                "type": "Entity",
                "name": "Orion Satellite Systems",
                "alt_names": "Orion Satcom",
                "addresses": "1 Example Road",
                "programs": "TEST",
                "source_list_url": "https://example.test/list",
            }
        ],
    )
    _write_csv(
        source_root / "cross_rulings_etl" / "cross_rulings_combined.csv",
        ["messages", "split"],
        [{"messages": "Conversation transcript, not a ruling record", "split": "train"}],
    )
    _write_csv(
        source_root / "us-tariff" / "data" / "additional_duties.csv",
        ["country", "heading", "added_percent", "status", "description"],
        [{"country": "CN", "heading": "9903.01.01", "added_percent": "10", "status": "in force", "description": "Example"}],
    )

    db_path = str(tmp_path / "mvp.sqlite")
    ingest(tmp_path / "empty", db_path, seed_sample=True)
    counts = ingest(source_root, db_path)
    output = capsys.readouterr().out

    assert counts["hts_nodes"] == 3
    assert counts["eccn"] == 1
    assert counts["csl_entities"] == 1
    assert "no usable rulings records" in output

    repos = Repos.create(Database(db_path))
    eccn = repos.eccn.get("5A991")
    assert eccn["control_reasons"] == "NS, AT"
    assert eccn["license_exceptions"] == "ENC: Mass-market exception"
    assert repos.hts.resolve_rates("8518302010")["other_rate"] == "35%"
    assert repos.meta.counts()["ch99_measures"] == 0
    assert repos.meta.counts()["rulings"] == 0

    app = create_app(Settings(database_path=db_path, data_dir=str(source_root), _env_file=None))
    client = TestClient(app)
    health = client.get("/health").json()
    assert health["sample_data"] is False
    assert health["records"]["csl_entities"] == 1

    csl = client.get("/v1/free/csl/search", params={"q": "Orion Satcom"}).json()
    assert csl["count"] == 1
    assert csl["items"][0]["csl_id"] == "csl-123"

    duty = client.post(
        "/v1/free/duty-stacker",
        json={
            "hts_code": "8518.30.20.10",
            "candidate_origins": ["CA"],
            "customs_value_usd": 1000,
        },
    )
    assert duty.status_code == 200
    result = duty.json()["results"][0]
    assert result["total_duty_usd"] == 34
    assert any("No Chapter 99 overlay data is loaded" in warning for warning in result["warnings"])

    status = client.get("/v1/status").json()
    assert status["loaded_jurisdictions"] == {"US": True, "UK": False, "EU": False}
    assert status["records"]["hts_nodes"] == 3
    assert client.get("/v1/hs-codes/search", params={"q": "wireless"}).json()["items"][0]["code"] == "85183020"
    assert client.get("/v1/hs-codes/8518302010").json()["node"]["is_leaf"] is True
    validation = client.post("/v1/validate", json={"code": "8518.30.20.10"}).json()
    assert validation["valid_format"] and validation["exists"] and validation["is_leaf"]

    estimate = client.post("/v1/duty/estimate", json={
        "hts_code": "8518.30.20.10",
        "candidate_origins": ["CA"],
        "customs_value_usd": 1000,
    })
    assert estimate.status_code == 200 and estimate.json()["results"][0]["origin_country"] == "CA"

    changes = client.get("/v1/tariff/changes", params={"jurisdiction": "US"}).json()
    assert changes["items"] == [] and changes["data_gap"] is True

    assert client.get("/v1/watchlist").status_code == 401
    key = create_api_key(Repos.create(Database(db_path)), "frontend", Tier.PRO)
    headers = {"X-API-Key": key}
    saved = client.post("/v1/watchlist", headers=headers, json={
        "sku": "EAR-101",
        "product_description": "Wireless earphones",
        "hts_code": "8518.30.20.10",
        "origin_country": "CN",
    })
    assert saved.status_code == 200 and saved.json()["sku"] == "EAR-101"
    assert client.get("/v1/watchlist", headers=headers).json()[0]["hts_code"] == "8518302010"
    other_key = create_api_key(Repos.create(Database(db_path)), "other", Tier.PRO)
    assert client.get("/v1/watchlist", headers={"X-API-Key": other_key}).json() == []
    assert client.delete("/v1/watchlist/EAR-101", headers=headers).status_code == 204
    assert client.get("/v1/watchlist", headers=headers).json() == []

    webhook = client.post("/v1/webhooks/subscribe", headers=headers, json={
        "url": "https://hooks.example.test/tariff",
        "events": ["tariff.rate_changed"],
    })
    assert webhook.status_code == 200 and webhook.json()["active"] is True
    assert client.get("/v1/webhooks", headers=headers).json()[0]["events"] == ["tariff.rate_changed"]
    assert client.post("/v1/webhooks/subscribe", headers=headers, json={
        "url": "http://hooks.example.test/tariff",
        "events": ["tariff.rate_changed"],
    }).status_code == 422

    preflight = client.options("/v1/status", headers={
        "Origin": "http://localhost:5173",
        "Access-Control-Request-Method": "GET",
    })
    assert preflight.headers["access-control-allow-origin"] == "http://localhost:5173"
