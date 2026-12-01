"""HTTP-level contract tests for the FastAPI surface."""

from __future__ import annotations

import base64
import hashlib

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.simulation import MIN_SEGMENT_LIMIT, SEGMENT_HEADER_BYTES

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset():
    client.post("/reset")
    yield
    client.post("/reset")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _payload(n: int) -> bytes:
    return bytes((i * 13 + 5) % 256 for i in range(n))


def test_docs_and_openapi_are_served():
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    schema = client.get("/openapi.json").json()
    for path in (
        "/images",
        "/sync",
        "/segment-limit",
        "/advance",
        "/received",
        "/demo/run",
    ):
        assert path in schema["paths"]


def test_submit_image_and_sync_then_advance_to_delivery():
    payload = _payload(23)
    response = client.post(
        "/images", json={"content_base64": _b64(payload), "name": "cam-42"}
    )
    assert response.status_code == 201
    body = response.json()
    assert body["original_bytes"] == 23
    assert body["sha256"] == hashlib.sha256(payload).hexdigest()

    sync = client.post(
        "/sync", json={"content_base64": _b64(b"TCX"), "note": "mid-image"}
    )
    assert sync.status_code == 201
    assert sync.json()["wire_bytes"] == 3

    client.post("/segment-limit", json={"limit": 12})
    advance = client.post("/advance", json={"ms": 200}).json()
    assert advance["clock_after_ms"] == 200

    detail = client.get("/images/1").json()
    assert detail["status"] == "delivered"
    assert detail["verified"] is True
    assert detail["original_bytes"] == 23
    assert detail["data_bytes_assembled"] == 23
    assert detail["received_sha256"] == detail["original_sha256"]
    assert base64.b64decode(detail["content_base64"]) == payload

    received = client.get("/received", params={"kind": "sync"}).json()
    sync_frame = received["frames"][0]
    assert sync_frame["payload_base64"] == _b64(b"TCX")
    # The sync frame was queued before any segment started, so it takes the
    # line first: 3 bytes at ms 1..3.
    assert sync_frame["started_ms"] == 0
    assert sync_frame["first_byte_arrival_ms"] == 1
    assert sync_frame["completed_ms"] == 3


def test_segment_header_is_inside_limit():
    client.post("/images", json={"content_base64": _b64(_payload(30))})
    client.post("/segment-limit", json={"limit": 9})
    client.post("/advance", json={"ms": 1000})
    detail = client.get("/images/1").json()
    for segment in detail["segments"]:
        assert segment["header_bytes"] == SEGMENT_HEADER_BYTES
        assert segment["wire_bytes"] <= 9
        assert segment["content_bytes"] <= 9 - SEGMENT_HEADER_BYTES
        assert segment["header_hex"] is not None
        # header bit15 marks last segment; seq lives in bits 14..0
        raw = int(segment["header_hex"], 16)
        assert raw & 0x7FFF == segment["segment_seq"]
        assert bool(raw & 0x8000) == segment["last_segment"]
    assert sum(s["content_bytes"] for s in detail["segments"]) == 30


def test_invalid_limit_is_returned_not_applied():
    response = client.post("/segment-limit", json={"limit": 2})
    assert response.status_code == 200
    body = response.json()
    assert body["applied"] is False
    assert body["reason"] == "limit_below_minimum"
    assert body["minimum_limit"] == MIN_SEGMENT_LIMIT
    assert body["previous_limit"] == body["current_limit"]

    assert client.post("/segment-limit", json={"limit": 3}).json()["applied"] is True
    assert client.post("/segment-limit", json={"limit": 5000}).json()[
        "applied"
    ] is False


def test_limit_change_reports_in_flight_frame_that_keeps_its_size():
    client.post("/images", json={"content_base64": _b64(_payload(40))})
    client.post("/segment-limit", json={"limit": 16})
    client.post("/advance", json={"ms": 6})
    body = client.post("/segment-limit", json={"limit": 7}).json()
    assert body["applied"] is True
    assert body["effective_from"] == "next_segment_start"
    assert body["in_flight_frame"]["wire_bytes"] == 16
    assert body["in_flight_frame"]["bytes_received"] == 6

    client.post("/advance", json={"ms": 200})
    detail = client.get("/images/1").json()
    assert detail["segments"][0]["wire_bytes"] == 16
    assert all(s["wire_bytes"] <= 7 for s in detail["segments"][1:])
    assert detail["status"] == "delivered"
    assert detail["verified"] is True


def test_sync_priority_and_fifo_via_api():
    client.post("/images", json={"content_base64": _b64(_payload(60))})
    client.post("/segment-limit", json={"limit": 12})
    client.post("/advance", json={"ms": 5})

    for i in range(3):
        r = client.post(
            "/sync",
            json={"content_base64": _b64(f"S{i}".encode()), "note": f"s{i}"},
        )
        assert r.status_code == 201
        assert r.json()["queued_position"] == i + 1

    client.post("/advance", json={"ms": 1000})
    frames = client.get("/received").json()["frames"]
    kinds = [f["kind"] for f in frames]
    first_image = kinds.index("image")
    sync_positions = [i for i, k in enumerate(kinds) if k == "sync"]
    # First segment (image) finishes, then all three queued sync frames,
    # only then image segments resume.
    assert sync_positions == [1, 2, 3]
    assert kinds[4:] == ["image"] * (len(kinds) - 4)
    assert first_image == 0
    notes = [f["note"] for f in frames if f["kind"] == "sync"]
    assert notes == ["s0", "s1", "s2"]


def test_advance_reports_completed_frames_and_state():
    client.post("/images", json={"content_base64": _b64(_payload(20))})
    client.post("/segment-limit", json={"limit": 12})  # 8 data per segment
    result = client.post("/advance", json={"ms": 12}).json()
    assert result["advanced_ms"] == 12
    assert len(result["frames_completed"]) == 1
    assert result["frames_completed"][0]["wire_bytes"] == 12
    # The advance stopped exactly on the frame boundary; the next segment
    # has not been dispatched yet.
    assert result["state"]["in_flight_frame"] is None
    assert result["state"]["total_bytes_received"] == 12

    result = client.post("/advance", json={"ms": 1}).json()
    assert result["state"]["in_flight_frame"]["frame_id"] == 2
    assert result["state"]["in_flight_frame"]["started_ms"] == 12
    assert result["state"]["total_bytes_received"] == 13
    assert result["state"]["queued_images"] == 1


def test_received_arrival_times_and_byte_offsets():
    client.post("/images", json={"content_base64": _b64(_payload(9))})
    client.post("/segment-limit", json={"limit": 5})
    client.post("/advance", json={"ms": 1000})
    frames = client.get("/received").json()["frames"]
    cursor = 0
    for frame in frames:
        assert frame["first_byte_arrival_ms"] == cursor + 1
        assert frame["last_byte_arrival_ms"] == cursor + frame["wire_bytes"]
        assert frame["completed_ms"] == cursor + frame["wire_bytes"]
        cursor = frame["completed_ms"]
    assert client.get("/received", params={"include_sending": False}).json()[
        "frame_count"
    ] == len(frames)


def test_bad_inputs_are_rejected():
    assert client.post("/images", json={"content_base64": "!!!"}).status_code == 422
    assert client.post("/sync", json={"content_base64": ""}).status_code == 422
    assert client.post("/images", json={"content_base64": ""}).status_code == 422
    assert client.post("/advance", json={"ms": 0}).status_code == 422
    assert client.get("/images/999").status_code == 404
    assert client.get("/frames/999").status_code == 404
    assert client.get("/received", params={"kind": "bogus"}).status_code == 422


def test_demo_endpoint_runs_the_integration_scenario():
    response = client.post("/demo/run", json={"initial_limit": 22, "changed_limit": 40})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    summary = body["received_summary"]
    assert summary["image_delivered"] is True
    assert summary["image_verified_sha256"] is True
    assert summary["invalid_limit_rejected"] is True
    assert summary["wire_bytes_received"] == summary["wire_bytes_expected"]
    assert summary["assembled_data_bytes"] == summary["original_bytes"]
    assert len(body["sync_frames"]) == 1
    assert body["sync_frames"][0]["completed_ms"] is not None
    # The sync frame starts after the segment that was in flight at submit time.
    assert body["sync_frames"][0]["started_ms"] >= body["steps"][2]["detail"][
        "in_flight_frame"
    ]["started_ms"]
    assert body["image"]["status"] == "delivered"

    # Both old and new segment sizes appear in the delivered segment list.
    sizes = sorted({s["wire_bytes"] for s in body["image"]["segments"]})
    assert len(sizes) >= 2
    assert max(sizes) == 40


def _demo_steps(body: dict) -> dict[str, dict]:
    return {step["action"]: step for step in body["steps"]}


def test_demo_pauses_at_a_real_segment_boundary_not_before_the_image():
    """Pause ms must land *inside* a segment, with image data still to send."""
    response = client.post("/demo/run", json={"advance_before_change_ms": 23})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True

    pause = _demo_steps(body)["advance_into_mid_transmission"]
    assert pause["clock_ms"] == 23
    in_flight = pause["detail"]["in_flight_frame"]
    assert in_flight["kind"] == "image"
    assert in_flight["segment_seq"] == 1
    assert in_flight["started_ms"] == 22
    assert 0 < in_flight["bytes_received"] < in_flight["wire_bytes"]
    assert in_flight["last_segment"] is False
    assert body["received_summary"]["image_started_before_pause"] is True
    assert body["received_summary"]["data_left_after_paused_segment"] is True

    # The in-flight segment keeps its original length...
    seg0, seg1 = body["image"]["segments"][0], body["image"]["segments"][1]
    assert seg1["wire_bytes"] == 22
    assert seg1["completed_ms"] == 44
    # ...then the sync frame is sent, then the new limit applies to new cuts.
    sync = body["sync_frames"][0]
    assert sync["started_ms"] == 44
    assert seg0["wire_bytes"] == 22
    assert [s["wire_bytes"] for s in body["image"]["segments"][2:3]] == [40]

    # /received remains the source of truth after the demo.
    received = client.get("/received").json()
    sync_frame = [f for f in received["frames"] if f["kind"] == "sync"][0]
    assert sync_frame["started_ms"] == 44
    assert sync_frame["completed_ms"] == body["sync_frames"][0]["completed_ms"]
    assert received["frame_count"] == len(received["frames"])


def test_demo_pause_zero_is_rejected_because_image_never_started():
    response = client.post("/demo/run", json={"advance_before_change_ms": 0})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "暂停毫秒为 0" in detail
    assert "尚未开始发送" in detail
    # The rejected run is rolled back; no sync frame was slipped in ahead.
    assert client.get("/received").json()["frame_count"] == 0
    assert client.get("/state").json()["clock_ms"] == 0


@pytest.mark.parametrize(
    ("pause_ms", "reason"),
    [
        (22, "帧边界"),  # exactly the end of segment 0
        (44, "帧边界"),  # exactly the end of segment 1
        (529, "最后一段"),  # inside the final segment: no bytes left to re-cut
        (540, "太晚"),  # image already delivered
        (900, "太晚"),
    ],
)
def test_demo_rejects_unusable_pause_points(pause_ms, reason):
    response = client.post("/demo/run", json={"advance_before_change_ms": pause_ms})
    assert response.status_code == 422
    assert reason in response.json()["detail"]
    # A 422 leaves no half-run demo behind.
    assert client.get("/received").json()["frame_count"] == 0


def test_demo_total_limit_counts_time_before_the_pause_and_exact_fit_passes():
    # Default pause 33 ms, total wire time from t=0 is 555 ms.
    body = client.post("/demo/run", json={"max_total_ms": 555}).json()
    assert body["ok"] is True
    summary = body["received_summary"]
    assert summary["delivered_ms"] == 555
    assert summary["delivered_ms"] == summary["predicted_delivery_ms"]
    assert summary["predicted_delivery_ms"] == (
        summary["pause_ms"] + summary["predicted_additional_ms"]
    )
    assert summary["total_time_within_limit"] is True
    assert summary["delivery_exactly_at_limit"] is True

    # One millisecond short: rejected, with the numbers in the message.
    short = client.post("/demo/run", json={"max_total_ms": 554})
    assert short.status_code == 422
    detail = short.json()["detail"]
    assert "总时限不足" in detail
    assert "555 ms" in detail
    assert "max_total_ms=554" in detail

    # A later pause eats into the same total budget.
    late = client.post(
        "/demo/run",
        json={"advance_before_change_ms": 300, "max_total_ms": 560},
    )
    assert late.status_code == 422
    assert "568 ms" in late.json()["detail"]


def test_demo_reports_new_limit_in_prediction_before_applying_it():
    """Prediction uses changed_limit even though the old limit was still live."""
    body = client.post(
        "/demo/run",
        json={"advance_before_change_ms": 23, "initial_limit": 22, "changed_limit": 3},
    ).json()
    summary = body["received_summary"]
    assert body["ok"] is True
    # Re-cutting 494 remaining bytes at 1 data byte/segment is far slower
    # than at the old 20-byte capacity; the prediction must reflect that.
    assert summary["segment_limits_seen_by_segments"] == [3, 22]
    assert summary["delivered_ms"] == summary["predicted_delivery_ms"]
    assert summary["delivered_ms"] > 1000
