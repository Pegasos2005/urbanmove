import json

import boto3
import pytest
from moto import mock_aws

from urbanmove_common.consumer import EventConsumer, ProcessedEvents, parse_message
from urbanmove_common.events import build_event
from urbanmove_common.testing import create_table


@pytest.fixture
def sqs():
    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        client.create_queue(QueueName="test-events")
        yield client


def _send(sqs, event):
    url = sqs.get_queue_url(QueueName="test-events")["QueueUrl"]
    # Mismo formato que entrega EventBridge a SQS.
    body = {"detail-type": event["event_type"], "source": event["source"], "detail": event}
    sqs.send_message(QueueUrl=url, MessageBody=json.dumps(body))
    return url


def test_parse_message_supports_eventbridge_and_raw():
    event = build_event("X", "test", {})
    assert parse_message(json.dumps({"detail": event})) == event
    assert parse_message(json.dumps(event)) == event


def test_successful_handler_deletes_message(sqs):
    received = []
    consumer = EventConsumer("test-events", {"X": received.append}, sqs_client=sqs)
    url = _send(sqs, build_event("X", "test", {"n": 1}))
    assert consumer.poll_once(wait_seconds=0) == 1
    assert received[0]["data"] == {"n": 1}
    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
    assert attrs["ApproximateNumberOfMessages"] == "0"
    assert attrs["ApproximateNumberOfMessagesNotVisible"] == "0"


def test_failing_handler_keeps_message_for_retry(sqs):
    def boom(_):
        raise RuntimeError("fallo")

    consumer = EventConsumer("test-events", {"X": boom}, sqs_client=sqs)
    url = _send(sqs, build_event("X", "test", {}))
    consumer.poll_once(wait_seconds=0)
    assert consumer.stats["failed"] == 1
    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
    assert attrs["ApproximateNumberOfMessagesNotVisible"] == "1"


def test_duplicate_events_are_processed_once(sqs):
    processed = ProcessedEvents(create_table("processed", "event_id"))
    received = []
    consumer = EventConsumer(
        "test-events", {"X": received.append}, processed=processed, sqs_client=sqs
    )
    event = build_event("X", "test", {})
    _send(sqs, event)
    _send(sqs, event)
    consumer.poll_once(wait_seconds=0)
    consumer.poll_once(wait_seconds=0)
    assert len(received) == 1
    assert consumer.stats["skipped"] == 1


def test_unknown_event_types_are_ignored(sqs):
    consumer = EventConsumer("test-events", {}, sqs_client=sqs)
    _send(sqs, build_event("Otro", "test", {}))
    consumer.poll_once(wait_seconds=0)
    assert consumer.stats["skipped"] == 1
