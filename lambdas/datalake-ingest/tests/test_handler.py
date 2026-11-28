import json
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from datalake_ingest import handler as lambda_module
from urbanmove_common.events import build_event

BUCKET = "datalake-test"
REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("DATALAKE_BUCKET", BUCKET)
    lambda_module.s3_client.cache_clear()
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client
    lambda_module.s3_client.cache_clear()


def _event(**overrides):
    event = build_event(
        "RideFinished",
        "rides",
        {"ride_id": "ride-1", "user_id": "u1", "cost_eur": 0.6},
        correlation_id="corr-1",
    )
    event["timestamp"] = "2026-12-03T10:15:00+00:00"
    event.update(overrides)
    return event


def _record(envelope, message_id="m1"):
    body = {"detail-type": "x", "source": "x", "detail": envelope}
    return {"messageId": message_id, "body": json.dumps(body)}


def _keys(s3):
    return sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []))


def _get(s3, key):
    return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())


def test_valid_event_goes_to_raw_and_trusted(s3):
    event = _event()
    result = lambda_module.handler({"Records": [_record(event)]})
    assert result == {"batchItemFailures": []}
    eid = event["event_id"]
    assert _keys(s3) == [
        f"raw/year=2026/month=12/day=03/source=rides/{eid}.json",
        f"trusted/event_type=RideFinished/year=2026/month=12/day=03/{eid}.json",
    ]
    trusted = _get(s3, f"trusted/event_type=RideFinished/year=2026/month=12/day=03/{eid}.json")
    assert trusted["service"] == "rides"
    assert trusted["data"]["cost_eur"] == 0.6
    assert "ingested_at" in trusted
    # raw conserva el mensaje original de EventBridge.
    raw = _get(s3, f"raw/year=2026/month=12/day=03/source=rides/{eid}.json")
    assert raw["detail"]["event_id"] == eid


def test_timestamp_is_normalized_to_utc(s3):
    event = _event(timestamp="2026-12-03T23:30:00-02:00")  # = 4 dic 01:30 UTC
    lambda_module.handler({"Records": [_record(event)]})
    trusted_key = [k for k in _keys(s3) if k.startswith("trusted/")][0]
    assert "/year=2026/month=12/day=04/" in trusted_key
    assert _get(s3, trusted_key)["timestamp"] == "2026-12-04T01:30:00+00:00"


def test_invalid_event_goes_to_quarantine_without_retry(s3):
    event = _event()
    del event["correlation_id"]
    result = lambda_module.handler({"Records": [_record(event)]})
    assert result == {"batchItemFailures": []}
    keys = _keys(s3)
    assert any(k.startswith("raw/") for k in keys)
    assert not any(k.startswith("trusted/") for k in keys)
    quarantine = [k for k in keys if k.startswith("quarantine/")]
    assert len(quarantine) == 1
    assert "correlation_id" in _get(s3, quarantine[0])["errors"][0]


def test_bad_timestamp_is_quarantined(s3):
    lambda_module.handler({"Records": [_record(_event(timestamp="ayer por la tarde"))]})
    assert any(k.startswith("quarantine/") for k in _keys(s3))
    assert not any(k.startswith("trusted/") for k in _keys(s3))


def test_non_json_body_is_quarantined(s3):
    result = lambda_module.handler({"Records": [{"messageId": "m9", "body": "basura"}]})
    assert result == {"batchItemFailures": []}
    keys = _keys(s3)
    assert any(k.startswith("raw/") and k.endswith("/source=unknown/m9.json") for k in keys)
    assert any(k.startswith("quarantine/") and k.endswith("/m9.json") for k in keys)


def test_reprocessing_is_idempotent(s3):
    event = _event()
    lambda_module.handler({"Records": [_record(event, "m1")]})
    lambda_module.handler({"Records": [_record(event, "m2")]})  # reentrega
    assert len(_keys(s3)) == 2


def test_s3_failure_is_reported_for_retry(s3, monkeypatch):
    monkeypatch.setenv("DATALAKE_BUCKET", "no-existe")
    records = [_record(_event(), "m1")]
    assert lambda_module.handler({"Records": records}) == {
        "batchItemFailures": [{"itemIdentifier": "m1"}]
    }


def test_packaged_schema_matches_documented_contract():
    packaged = (
        REPO_ROOT / "lambdas/datalake-ingest/datalake_ingest/envelope.schema.json"
    ).read_text()
    documented = (REPO_ROOT / "docs/events/envelope.schema.json").read_text()
    assert json.loads(packaged) == json.loads(documented)
