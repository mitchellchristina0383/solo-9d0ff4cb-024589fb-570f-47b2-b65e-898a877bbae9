"""Core scheduling / reassembly behaviour of the simulated link."""

from __future__ import annotations

import hashlib

import pytest

from app.simulation import (
    MIN_SEGMENT_LIMIT,
    SEGMENT_HEADER_BYTES,
    LinkEngine,
)


def _image(n: int) -> bytes:
    return bytes((i * 7 + 11) % 251 for i in range(n))


def _drain(engine: LinkEngine, ms: int = 100_000) -> dict:
    return engine.advance(ms)


# --------------------------------------------------------------- basic timing
def test_link_moves_exactly_one_byte_per_ms():
    engine = LinkEngine(segment_limit=12)
    engine.submit_image("img", _image(10))  # one 12-byte frame (2 header + 10)
    result = engine.advance(5)
    assert result["advanced_ms"] == 5
    assert result["clock_after_ms"] == 5
    frame = engine.get_frame(1)
    assert frame["bytes_received"] == 5
    assert frame["first_byte_arrival_ms"] == 1
    assert frame["last_byte_arrival_ms"] == 5
    assert engine.get_state()["total_bytes_received"] == 5


def test_segment_header_counts_against_limit():
    engine = LinkEngine(segment_limit=6)
    engine.submit_image("img", _image(8))  # capacity 4 -> segments 6,6
    engine.advance(12)
    frames = engine.get_received(kind="image")["frames"]
    assert [f["wire_bytes"] for f in frames] == [6, 6]
    assert [f["header_bytes"] for f in frames] == [SEGMENT_HEADER_BYTES, 2]
    assert [f["content_bytes"] for f in frames] == [4, 4]
    detail = engine.get_image(1)
    assert detail["status"] == "delivered"
    assert detail["verified"] is True


def test_receiver_delivers_only_after_last_segment():
    engine = LinkEngine(segment_limit=5)
    engine.submit_image("img", _image(7))  # 3 + 3 + 1 data
    engine.advance(7)  # first segment (5 bytes) done, second 2/5
    mid = engine.get_image(1)
    assert mid["status"] == "transmitting"
    assert mid["delivered_ms"] is None
    assert mid["data_bytes_assembled"] == 3

    engine.advance(5)  # seg2 finishes at 10, seg3 is 2/3 of the way at 12
    mid2 = engine.get_image(1)
    assert mid2["status"] == "transmitting"
    assert mid2["data_bytes_assembled"] == 6

    engine.advance(10)
    done = engine.get_image(1)
    assert done["status"] == "delivered"
    assert done["delivered_ms"] == 13  # 5 + 5 + 3 wire bytes
    assert done["original_bytes"] == 7
    assert done["data_bytes_assembled"] == 7
    expected = hashlib.sha256(_image(7)).hexdigest()
    assert done["original_sha256"] == expected
    assert done["received_sha256"] == expected


# ------------------------------------------------------- in-flight finish rule
def test_limit_change_mid_segment_does_not_truncate_in_flight_segment():
    engine = LinkEngine(segment_limit=10)  # capacity 8
    engine.submit_image("img", _image(20))
    engine.advance(4)  # segment 1 (10 wire bytes) partially sent

    result = engine.change_segment_limit(4)
    assert result["applied"] is True
    assert result["effective_from"] == "next_segment_start"
    assert result["in_flight_frame"]["frame_id"] == 1
    assert result["in_flight_frame"]["wire_bytes"] == 10

    engine.advance(6)  # finish segment 1 at clock 10
    first = engine.get_frame(1)
    assert first["wire_bytes"] == 10
    assert first["content_bytes"] == 8
    assert first["completed_ms"] == 10

    engine.advance(24)
    frames = engine.get_received(kind="image")["frames"]
    # After the change: capacity 2 -> 6 segments of 4 wire bytes for 12 bytes
    assert [f["wire_bytes"] for f in frames] == [10, 4, 4, 4, 4, 4, 4]
    assert [f["content_bytes"] for f in frames] == [8, 2, 2, 2, 2, 2, 2]


def test_increase_limit_uses_new_capacity_for_remaining_bytes():
    engine = LinkEngine(segment_limit=4)  # capacity 2
    engine.submit_image("img", _image(10))
    engine.advance(3)  # mid segment 1
    applied = engine.change_segment_limit(12)
    assert applied["applied"] is True

    engine.advance(100)
    frames = engine.get_received(kind="image")["frames"]
    assert frames[0]["wire_bytes"] == 4  # unchanged in-flight segment
    assert [f["wire_bytes"] for f in frames[1:]] == [10]
    assert [f["content_bytes"] for f in frames[1:]] == [8]
    assert engine.get_image(1)["status"] == "delivered"
    assert engine.get_image(1)["verified"] is True


# ------------------------------------------------------------- limit rollback
@pytest.mark.parametrize("bad_limit", [0, 1, 2, MIN_SEGMENT_LIMIT - 1])
def test_limit_too_small_for_header_plus_one_byte_is_rolled_back(bad_limit):
    engine = LinkEngine(segment_limit=10)
    engine.submit_image("img", _image(30))
    engine.advance(4)
    before = engine.get_state()["segment_limit"]

    result = engine.change_segment_limit(bad_limit)
    assert result["applied"] is False
    assert result["reason"] == "limit_below_minimum"
    assert result["current_limit"] == before
    assert result["previous_limit"] == before
    assert result["minimum_limit"] == SEGMENT_HEADER_BYTES + 1
    assert result["in_flight_frame"]["frame_id"] == 1

    # Link keeps working with the old limit and finishes the image.
    engine.advance(1000)
    assert engine.get_image(1)["status"] == "delivered"
    assert engine.get_image(1)["verified"] is True


def test_boundary_limit_of_header_plus_one_data_byte_is_accepted():
    engine = LinkEngine(segment_limit=10)
    result = engine.change_segment_limit(MIN_SEGMENT_LIMIT)
    assert result["applied"] is True
    assert result["segment_data_capacity"] == 1

    engine.submit_image("img", _image(6))
    engine.advance(1000)
    frames = engine.get_received(kind="image")["frames"]
    assert [f["wire_bytes"] for f in frames] == [3, 3, 3, 3, 3, 3]
    assert engine.get_image(1)["verified"] is True


# ----------------------------------------------------- sync priority / FIFO
def test_finishing_segment_then_queued_sync_before_new_image_segment():
    engine = LinkEngine(segment_limit=9)  # capacity 7
    engine.submit_image("img", _image(21))
    engine.advance(3)  # segment 1 in flight, 3/9 bytes

    engine.submit_sync(b"TCX-1", note="sync-a")
    engine.advance(6)  # finishes segment 1 at clock 9
    assert engine.get_frame(1)["completed_ms"] == 9

    # No image segment starts before the queued sync frame is out.
    engine.advance(4)  # sync is 5 wire bytes, 4 sent, completing at 14
    sync_frame = engine.get_received(kind="sync")["frames"][0]
    assert sync_frame["frame_id"] == 2
    assert sync_frame["started_ms"] == 9
    assert sync_frame["first_byte_arrival_ms"] == 10
    assert sync_frame["last_byte_arrival_ms"] == 13
    assert sync_frame["bytes_received"] == 4
    assert sync_frame["completed_ms"] is None

    engine.advance(2)  # 14: sync completes, image segment 2 starts
    sync_frame = engine.get_received(kind="sync")["frames"][0]
    assert sync_frame["completed_ms"] == 14
    assert engine.get_frame(3)["started_ms"] == 14

    engine.advance(100)
    frames = engine.get_received()["frames"]
    assert [f["kind"] for f in frames] == ["image", "sync", "image", "image"]
    assert engine.get_image(1)["status"] == "delivered"
    assert engine.get_image(1)["verified"] is True


def test_sync_submitted_during_transmission_does_not_preempt_current_segment():
    engine = LinkEngine(segment_limit=20)
    engine.submit_image("img", _image(40))
    engine.advance(5)
    engine.submit_sync(b"SYNC")
    engine.advance(20)  # segment 1 completes exactly at clock 20
    image = engine.get_frame(1)
    assert image["wire_bytes"] == 20
    assert image["completed_ms"] == 20
    engine.advance(10)  # sync (4 bytes) runs 20..24, then image resumes
    sync = engine.get_received(kind="sync")["frames"][0]
    assert sync["started_ms"] == 20
    assert sync["completed_ms"] == 24
    next_image = engine.get_frame(3)
    assert next_image["started_ms"] == 24


def test_same_kind_fifo_order_across_images_and_syncs():
    engine = LinkEngine(segment_limit=10)
    img_a = engine.submit_image("a", _image(20))
    engine.submit_sync(b"S1")
    img_b = engine.submit_image("b", _image(20))
    engine.submit_sync(b"S2")
    engine.submit_sync(b"S3")
    engine.advance(1000)

    frames = engine.get_received()["frames"]
    image_frames = [f for f in frames if f["kind"] == "image"]
    sync_frames = [f for f in frames if f["kind"] == "sync"]

    # Image A is fully sent before image B starts (FIFO across images).
    last_a = max(f["frame_id"] for f in image_frames if f["image_id"] == img_a["image_id"])
    first_b = min(f["frame_id"] for f in image_frames if f["image_id"] == img_b["image_id"])
    assert last_a < first_b

    # Sync frames are sent in enqueue order and never delayed behind a new
    # image segment once queued.
    assert len(sync_frames) == 3
    assert [f["frame_id"] for f in sync_frames] == sorted(
        f["frame_id"] for f in sync_frames
    )
    for frame in sync_frames:
        assert frame["completed_ms"] is not None

    state = engine.get_state()
    assert state["counts"]["images_delivered"] == 2
    for image_id in (img_a["image_id"], img_b["image_id"]):
        detail = engine.get_image(image_id)
        assert detail["status"] == "delivered"
        assert detail["verified"] is True


def test_sync_frames_queue_fifo_behind_the_one_in_flight():
    engine = LinkEngine(segment_limit=100)
    engine.submit_sync(b"A" * 10)
    engine.submit_sync(b"B" * 4)
    engine.submit_sync(b"C" * 2)
    engine.advance(1000)
    frames = engine.get_received()["frames"]
    assert [f["wire_bytes"] for f in frames] == [10, 4, 2]
    assert [f["started_ms"] for f in frames] == [0, 10, 14]
    assert [f["completed_ms"] for f in frames] == [10, 14, 16]


# ---------------------------------------------------------------- accounting
def test_accounting_matches_wire_bytes_and_arrival_times():
    engine = LinkEngine(segment_limit=8)
    engine.submit_image("img", _image(15))
    engine.submit_sync(b"TS")
    engine.advance(1000)

    frames = engine.get_received()["frames"]
    work_ms = sum(f["wire_bytes"] for f in frames)
    assert work_ms == 23  # 6 + 6 + 3 image wire bytes + 8 sync bytes
    assert engine.clock_ms == 1000
    assert sum(f["bytes_received"] for f in frames) == work_ms
    assert engine.get_state()["total_bytes_received"] == work_ms

    cursor = 0
    for frame in frames:
        assert frame["started_ms"] == cursor
        assert frame["first_byte_arrival_ms"] == cursor + 1
        assert frame["last_byte_arrival_ms"] == cursor + frame["wire_bytes"]
        assert frame["completed_ms"] == cursor + frame["wire_bytes"]
        cursor += frame["wire_bytes"]


def test_advance_with_idle_time_still_advances_clock():
    engine = LinkEngine(segment_limit=5)
    engine.submit_image("img", _image(3))  # one 5-byte frame
    engine.advance(5)
    result = engine.advance(10)
    assert result["advanced_ms"] == 10
    assert result["idle_ms"] == 10
    assert result["frames_completed"] == []
    assert engine.get_state()["clock_ms"] == 15


def test_advance_is_slice_invariant():
    """One big advance must equal many small advances."""
    big = LinkEngine(segment_limit=9)
    big.submit_image("big", _image(40))
    big.submit_sync(b"SYNC")
    big.advance(1000)

    small = LinkEngine(segment_limit=9)
    small.submit_image("big", _image(40))
    small.submit_sync(b"SYNC")
    for _ in range(5):
        small.advance(200)

    assert big.get_state()["clock_ms"] == small.get_state()["clock_ms"]
    assert big.get_state()["total_bytes_received"] == small.get_state()[
        "total_bytes_received"
    ]
    assert big.get_received()["frames"] == small.get_received()["frames"]


# ------------------------------------------------------------- edge / robust
def test_empty_content_is_rejected_at_the_engine_boundary():
    engine = LinkEngine()
    with pytest.raises(ValueError):
        engine.submit_image("empty", b"")
    with pytest.raises(ValueError):
        engine.submit_sync(b"")
    assert engine.get_state()["counts"]["frames_started"] == 0


def test_max_image_size_with_min_limit_delivers():
    engine = LinkEngine(segment_limit=MIN_SEGMENT_LIMIT)
    payload = bytes(range(256)) * 4  # 1024 bytes
    engine.submit_image("big", payload)
    engine.advance(10_000)
    detail = engine.get_image(1)
    assert detail["status"] == "delivered"
    assert detail["verified"] is True
    assert detail["data_bytes_assembled"] == 1024
    assert len(detail["segments"]) == 1024


def test_sequential_change_and_revert_keeps_delivery_intact():
    engine = LinkEngine(segment_limit=16)
    engine.submit_image("img", _image(90))
    engine.advance(9)
    engine.submit_sync(b"TCX-A")
    engine.change_segment_limit(50)
    engine.advance(7)
    engine.change_segment_limit(3)
    engine.submit_sync(b"TCX-B")
    engine.advance(7)
    engine.change_segment_limit(2)  # rejected
    engine.advance(500)

    detail = engine.get_image(1)
    assert detail["status"] == "delivered"
    assert detail["verified"] is True
    assert detail["data_bytes_assembled"] == 90
    frames = engine.get_received(kind="image")["frames"]
    assert sum(f["content_bytes"] for f in frames) == 90
    assert all(f["header_bytes"] == 2 for f in frames)


# ------------------------------------------------------------ queue / estimate
def test_queue_position_uses_identity_not_equality():
    engine = LinkEngine(segment_limit=10)
    first = engine.submit_image("dup-name", b"A" * 20)
    engine.submit_image("dup-name", b"A" * 20)  # identical content and name
    engine.advance(10)  # first image segment 1 done, image 1 still head
    state = engine.get_state()
    assert state["queued_images"] == 2
    images = engine.get_images()
    assert images[0]["queued_position"] == 1
    assert images[1]["queued_position"] == 2
    assert first["image_id"] == 1


def test_estimate_ms_to_deliver_matches_actual_for_several_images():
    engine = LinkEngine(segment_limit=7)
    engine.submit_image("a", b"A" * 11)
    engine.submit_image("b", b"B" * 20)
    engine.submit_sync(b"S")
    engine.advance(4)
    predicted_a = engine.estimate_ms_to_deliver(1)
    predicted_b = engine.estimate_ms_to_deliver(2)
    engine.advance(predicted_a)
    assert engine.get_image(1)["delivered_ms"] == 4 + predicted_a
    engine.advance(predicted_b - predicted_a)
    assert engine.get_image(2)["delivered_ms"] == 4 + predicted_b


def test_estimate_can_price_a_pending_limit_change():
    """Pricing a planned limit change must not require applying it first."""
    engine = LinkEngine(segment_limit=10)  # capacity 8
    engine.submit_image("img", b"X" * 40)
    engine.advance(4)  # segment 1 (10 wire) partially sent, 32 data left
    engine.submit_sync(b"SYNC")

    # At limit 10: 6 remaining of seg1 + 4 sync + 4 segments of (2+8)=40
    assert engine.estimate_ms_to_deliver(1) == 6 + 4 + 40
    # At limit 20: 6 + 4 sync + 2 segments of (2+18)=36 (32 data bytes)
    assert engine.estimate_ms_to_deliver(1, segment_limit=20) == 6 + 4 + 36

    engine.change_segment_limit(20)
    assert engine.estimate_ms_to_deliver(1) == 6 + 4 + 36
    engine.advance(6 + 4 + 36)
    assert engine.get_image(1)["delivered_ms"] == 4 + 6 + 4 + 36

    with pytest.raises(ValueError):
        engine.estimate_ms_to_deliver(1, segment_limit=SEGMENT_HEADER_BYTES)


def test_estimate_stops_at_target_last_segment_even_with_sync_queued():
    engine = LinkEngine(segment_limit=10)  # capacity 8
    engine.submit_image("img", b"X" * 8)  # exactly one last segment
    engine.advance(2)
    engine.submit_sync(b"QUEUED-BEHIND")

    # Wire length is 2 header + 8 data = 10; 2 ms already sent.
    # The image is delivered when its last segment ends; the sync queued
    # afterwards cannot push the delivery time out.
    assert engine.estimate_ms_to_deliver(1) == 8
    engine.advance(8)
    assert engine.get_image(1)["delivered_ms"] == 10
    # The sync frame is still queued, not started, right after delivery.
    assert engine.get_received(kind="sync")["frame_count"] == 0

    # Without a target the queued sync still counts.
    assert engine.estimate_ms_to_deliver() == len(b"QUEUED-BEHIND")



def test_rejected_limit_while_sync_in_flight_reports_that_frame():
    engine = LinkEngine(segment_limit=10)
    engine.submit_sync(b"SYNC-FRAME")
    engine.advance(3)
    result = engine.change_segment_limit(2)
    assert result["applied"] is False
    assert result["in_flight_frame"]["kind"] == "sync"
    assert result["in_flight_frame"]["bytes_received"] == 3
    engine.advance(100)
    assert engine.get_state()["counts"]["sync_frames_completed"] == 1
