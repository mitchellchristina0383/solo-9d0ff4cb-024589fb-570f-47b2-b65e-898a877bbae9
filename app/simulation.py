"""Deterministic low-speed link simulator.

The simulated line transports exactly one byte per simulated millisecond.
Two logical queues share the line:

* image segments (FIFO per image, FIFO across images), each carrying a
  2-byte segment header that is part of the on-wire segment length;
* time-sync frames (FIFO), which are dispatched with priority at every
  frame boundary.

An image is cut into segments lazily, at the moment a segment starts.  This
is what makes a segment-limit change apply to the *remaining* image bytes
while the segment already on the wire finishes untouched.
"""

from __future__ import annotations

import base64
import hashlib
import os
import struct
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

BYTES_PER_MS = 1
SEGMENT_HEADER_BYTES = 2
MIN_SEGMENT_LIMIT = SEGMENT_HEADER_BYTES + 1  # header + at least one data byte
MAX_SEGMENT_LIMIT = 4096
MAX_IMAGE_BYTES = 32_768  # 15-bit sequence numbers: 0..32767
MAX_SYNC_BYTES = 256

# 2-byte, big-endian header:
#   bit 15      = LAST segment of the image
#   bits 14..0  = zero-based segment sequence number
_HEADER_LAST_MASK = 0x8000
_HEADER_SEQ_MASK = 0x7FFF

_DEFAULT_LIMIT_FALLBACK = 22


def _default_segment_limit() -> int:
    raw = os.environ.get("DEFAULT_SEGMENT_LIMIT", str(_DEFAULT_LIMIT_FALLBACK))
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_LIMIT_FALLBACK
    if MIN_SEGMENT_LIMIT <= value <= MAX_SEGMENT_LIMIT:
        return value
    return _DEFAULT_LIMIT_FALLBACK


@dataclass
class FrameRecord:
    """One frame that has entered the line (complete or still in flight)."""

    frame_id: int
    kind: str  # "image" | "sync"
    wire_bytes: int
    content_bytes: int
    started_ms: int
    header: bytes = b""
    content: bytes = b""
    image_id: Optional[int] = None
    sync_id: Optional[int] = None
    segment_seq: Optional[int] = None
    last_segment: Optional[bool] = None
    note: Optional[str] = None
    bytes_received: int = 0
    first_byte_arrival_ms: Optional[int] = None
    last_byte_arrival_ms: Optional[int] = None
    completed_ms: Optional[int] = None

    @property
    def completed(self) -> bool:
        return self.completed_ms is not None

    @property
    def header_bytes(self) -> int:
        return len(self.header)


@dataclass
class ImageJob:
    image_id: int
    name: str
    content: bytes
    sha256: str
    submitted_ms: int
    enqueue_order: int
    status: str = "queued"  # queued | transmitting | delivered | error
    offset: int = 0
    seq_to_send: int = 0
    expected_seq: int = 0
    segments: list[FrameRecord] = field(default_factory=list)
    reassembled: bytes = b""
    delivered_ms: Optional[int] = None
    verified: bool = False
    error: Optional[str] = None

    @property
    def original_bytes(self) -> int:
        return len(self.content)


@dataclass
class SyncJob:
    sync_id: int
    content: bytes
    note: Optional[str]
    submitted_ms: int
    enqueue_order: int
    frame_id: Optional[int] = None
    started_ms: Optional[int] = None
    completed_ms: Optional[int] = None

    @property
    def wire_bytes(self) -> int:
        return len(self.content)


class LinkEngine:
    """Single simulated line plus a receiver that reassembles images."""

    def __init__(self, segment_limit: Optional[int] = None) -> None:
        self._lock = threading.RLock()
        self._default_segment_limit = (
            segment_limit if segment_limit is not None else _default_segment_limit()
        )
        if not (
            MIN_SEGMENT_LIMIT <= self._default_segment_limit <= MAX_SEGMENT_LIMIT
        ):
            self._default_segment_limit = _DEFAULT_LIMIT_FALLBACK
        self._reset_unlocked()

    # ------------------------------------------------------------------ reset
    def _reset_unlocked(self) -> None:
        self.clock_ms = 0
        self.segment_limit = self._default_segment_limit
        self.image_queue: deque[ImageJob] = deque()
        self.sync_queue: deque[SyncJob] = deque()
        self.images: dict[int, ImageJob] = {}
        self.sync_jobs: dict[int, SyncJob] = {}
        self.frames: list[FrameRecord] = []
        self.active: Optional[FrameRecord] = None
        self.total_bytes_received = 0
        self.next_image_id = 1
        self.next_sync_id = 1
        self.next_frame_id = 1
        self.next_enqueue_order = 1

    def reset(self) -> None:
        with self._lock:
            self._reset_unlocked()

    # --------------------------------------------------------------- submits
    def submit_image(self, name: Optional[str], content: bytes) -> dict[str, Any]:
        if not content:
            raise ValueError("image content must not be empty")
        if len(content) > MAX_IMAGE_BYTES:
            raise ValueError(f"image content exceeds {MAX_IMAGE_BYTES} bytes")
        with self._lock:
            image_id = self.next_image_id
            self.next_image_id += 1
            job = ImageJob(
                image_id=image_id,
                name=name or f"image-{image_id}",
                content=content,
                sha256=hashlib.sha256(content).hexdigest(),
                submitted_ms=self.clock_ms,
                enqueue_order=self.next_enqueue_order,
            )
            self.next_enqueue_order += 1
            self.image_queue.append(job)
            self.images[image_id] = job
            return {
                "image_id": image_id,
                "enqueue_order": job.enqueue_order,
                "queued_position": len(self.image_queue),
                "name": job.name,
                "original_bytes": job.original_bytes,
                "sha256": job.sha256,
                "submitted_ms": job.submitted_ms,
                "segment_limit_at_submit": self.segment_limit,
                "clock_ms": self.clock_ms,
            }

    def submit_sync(self, content: bytes, note: Optional[str] = None) -> dict[str, Any]:
        if not content:
            raise ValueError("sync frame content must not be empty")
        if len(content) > MAX_SYNC_BYTES:
            raise ValueError(f"sync frame content exceeds {MAX_SYNC_BYTES} bytes")
        with self._lock:
            sync_id = self.next_sync_id
            self.next_sync_id += 1
            job = SyncJob(
                sync_id=sync_id,
                content=content,
                note=note,
                submitted_ms=self.clock_ms,
                enqueue_order=self.next_enqueue_order,
            )
            self.next_enqueue_order += 1
            self.sync_queue.append(job)
            self.sync_jobs[sync_id] = job
            sync_ahead = len(self.sync_queue) + (
                1 if self.active is not None and self.active.kind == "sync" else 0
            )
            return {
                "sync_id": sync_id,
                "enqueue_order": job.enqueue_order,
                "queued_position": sync_ahead,
                "wire_bytes": job.wire_bytes,
                "submitted_ms": job.submitted_ms,
                "clock_ms": self.clock_ms,
            }

    # ----------------------------------------------------------- limit logic
    def change_segment_limit(self, requested: int) -> dict[str, Any]:
        with self._lock:
            previous = self.segment_limit
            in_flight = None
            if self.active is not None:
                in_flight = self._frame_view(self.active)

            if requested < MIN_SEGMENT_LIMIT:
                return {
                    "applied": False,
                    "reason": "limit_below_minimum",
                    "message": (
                        "上限不足以容纳 2 字节段头和至少 1 字节数据，"
                        "改动已退回。"
                    ),
                    "requested_limit": requested,
                    "previous_limit": previous,
                    "current_limit": self.segment_limit,
                    "minimum_limit": MIN_SEGMENT_LIMIT,
                    "in_flight_frame": in_flight,
                }
            if requested > MAX_SEGMENT_LIMIT:
                return {
                    "applied": False,
                    "reason": "limit_above_maximum",
                    "message": "上限超过联调允许的最大值，改动已退回。",
                    "requested_limit": requested,
                    "previous_limit": previous,
                    "current_limit": self.segment_limit,
                    "maximum_limit": MAX_SEGMENT_LIMIT,
                    "in_flight_frame": in_flight,
                }

            self.segment_limit = requested
            return {
                "applied": True,
                "reason": None,
                "message": (
                    "改动已生效；正在发送的段按原长度发完，"
                    "其后先发送排队的对时帧，再按新上限切分图像。"
                ),
                "requested_limit": requested,
                "previous_limit": previous,
                "current_limit": self.segment_limit,
                "segment_data_capacity": requested - SEGMENT_HEADER_BYTES,
                "effective_from": "next_segment_start",
                "in_flight_frame": in_flight,
            }

    # ---------------------------------------------------------------- advance
    def advance(self, ms: int) -> dict[str, Any]:
        with self._lock:
            clock_before = self.clock_ms
            completed: list[FrameRecord] = []
            delivered: list[ImageJob] = []
            idle_ms = 0
            remaining = ms

            while remaining > 0:
                if self.active is None:
                    if not self._start_next_frame():
                        idle_ms += remaining
                        self.clock_ms += remaining
                        remaining = 0
                        break

                frame = self.active
                assert frame is not None
                need = frame.wire_bytes - frame.bytes_received
                step = min(need, remaining)
                if frame.first_byte_arrival_ms is None:
                    frame.first_byte_arrival_ms = self.clock_ms + 1
                frame.bytes_received += step
                frame.last_byte_arrival_ms = self.clock_ms + step
                self.total_bytes_received += step
                self.clock_ms += step
                remaining -= step

                if frame.bytes_received == frame.wire_bytes:
                    frame.completed_ms = self.clock_ms
                    job = self._complete_frame(frame)
                    completed.append(frame)
                    self.active = None
                    if job is not None:
                        delivered.append(job)

            return {
                "requested_ms": ms,
                "clock_before_ms": clock_before,
                "clock_after_ms": self.clock_ms,
                "advanced_ms": self.clock_ms - clock_before,
                "idle_ms": idle_ms,
                "frames_completed": [self._frame_view(f) for f in completed],
                "images_delivered": [self._image_summary(j) for j in delivered],
                "state": self._state_view(),
            }

    def _start_next_frame(self) -> bool:
        """Dispatch the next frame at the current clock.  No ms elapses here."""
        if self.sync_queue:
            job = self.sync_queue.popleft()
            frame_id = self._new_frame_id()
            frame = FrameRecord(
                frame_id=frame_id,
                kind="sync",
                wire_bytes=job.wire_bytes,
                content_bytes=job.wire_bytes,
                started_ms=self.clock_ms,
                content=job.content,
                note=job.note,
                sync_id=job.sync_id,
            )
            job.frame_id = frame_id
            job.started_ms = self.clock_ms
            self.frames.append(frame)
            self.active = frame
            return True

        if self.image_queue:
            job = self.image_queue[0]
            capacity = self.segment_limit - SEGMENT_HEADER_BYTES
            take = min(capacity, job.original_bytes - job.offset)
            if take <= 0:
                # Defensive: an exhausted head should have been removed.
                job.status = "error"
                job.error = "image_exhausted_without_last_segment"
                self.image_queue.popleft()
                return self._start_next_frame()

            seq = job.seq_to_send
            last = job.offset + take == job.original_bytes
            raw_header = (seq & _HEADER_SEQ_MASK) | (
                _HEADER_LAST_MASK if last else 0
            )
            header = struct.pack(">H", raw_header)
            payload = job.content[job.offset : job.offset + take]
            frame_id = self._new_frame_id()
            frame = FrameRecord(
                frame_id=frame_id,
                kind="image",
                wire_bytes=SEGMENT_HEADER_BYTES + take,
                content_bytes=take,
                started_ms=self.clock_ms,
                header=header,
                content=payload,
                image_id=job.image_id,
                segment_seq=seq,
                last_segment=last,
            )
            job.offset += take
            job.seq_to_send += 1
            job.segments.append(frame)
            if job.status == "queued":
                job.status = "transmitting"
            self.frames.append(frame)
            self.active = frame
            return True

        return False

    def _complete_frame(self, frame: FrameRecord) -> Optional[ImageJob]:
        if frame.kind == "sync":
            job = self.sync_jobs.get(frame.sync_id or 0)
            if job is not None:
                job.completed_ms = self.clock_ms
            return None

        assert frame.image_id is not None
        job = self.images[frame.image_id]
        # The receiver parses the actual on-wire header, not sender state.
        raw_header = struct.unpack(">H", frame.header)[0]
        seq = raw_header & _HEADER_SEQ_MASK
        last = bool(raw_header & _HEADER_LAST_MASK)

        if seq != job.expected_seq:
            job.status = "error"
            job.error = (
                f"segment_sequence_gap: expected {job.expected_seq}, got {seq}"
            )
        else:
            job.reassembled += frame.content
            job.expected_seq += 1

        if not last:
            return None

        # Last segment arrived: the receiver may now deliver the image.
        if job.status != "error":
            received_sha = hashlib.sha256(job.reassembled).hexdigest()
            if (
                len(job.reassembled) == job.original_bytes
                and received_sha == job.sha256
            ):
                job.status = "delivered"
                job.verified = True
                job.delivered_ms = self.clock_ms
            else:
                job.status = "error"
                job.error = (
                    "image_verification_failed: assembled bytes differ from original"
                )

        if self.image_queue and self.image_queue[0] is job:
            self.image_queue.popleft()
        return job if job.status == "delivered" else None

    def _new_frame_id(self) -> int:
        frame_id = self.next_frame_id
        self.next_frame_id += 1
        return frame_id

    def estimate_ms_to_deliver(
        self,
        image_id: Optional[int] = None,
        segment_limit: Optional[int] = None,
    ) -> int:
        """Exact wire time remaining until the target image is delivered.

        Only valid while nothing new is submitted and no frame changes happen
        in between.  Sync frames queue ahead of the next image segment, so
        their bytes are added first; each queued image is then measured with
        the current segment capacity, or with ``segment_limit`` when given
        (used to price a pending limit change *before* applying it).
        """
        with self._lock:
            limit = self.segment_limit if segment_limit is None else segment_limit
            capacity = limit - SEGMENT_HEADER_BYTES
            if capacity < 1:
                raise ValueError(
                    "segment_limit must fit the header plus 1 data byte"
                )

            if image_id is not None:
                job = self.images.get(image_id)
                if job is None:
                    raise KeyError(image_id)
                if job.status in ("delivered", "error"):
                    return 0

            total = 0
            if self.active is not None:
                total += self.active.wire_bytes - self.active.bytes_received
                if (
                    image_id is not None
                    and self.active.kind == "image"
                    and self.active.image_id == image_id
                    and self.active.last_segment
                ):
                    # The image is delivered the moment this segment ends;
                    # anything queued behind it cannot delay it further.
                    return total

            total += sum(job.wire_bytes for job in self.sync_queue)

            for job in self.image_queue:
                data_left = job.original_bytes - job.offset
                segments = (data_left + capacity - 1) // capacity
                total += data_left + SEGMENT_HEADER_BYTES * segments
                if image_id is not None and job.image_id == image_id:
                    return total
            return total

    # ---------------------------------------------------------------- queries
    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return self._state_view()

    def get_received(
        self, kind: Optional[str] = None, include_sending: bool = True
    ) -> dict[str, Any]:
        with self._lock:
            frames = [
                f
                for f in self.frames
                if (kind is None or f.kind == kind)
                and (include_sending or f.completed)
            ]
            return {
                "clock_ms": self.clock_ms,
                "total_bytes_received": self.total_bytes_received,
                "bytes_per_ms": BYTES_PER_MS,
                "frame_count": len(frames),
                "frames": [self._frame_view(f) for f in frames],
            }

    def get_images(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._image_summary(j) for j in self.images.values()]

    def get_image(self, image_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            job = self.images.get(image_id)
            return None if job is None else self._image_detail(job)

    def get_frame(self, frame_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            for frame in self.frames:
                if frame.frame_id == frame_id:
                    return self._frame_view(frame)
            return None

    # ------------------------------------------------------------------ views
    def _state_view(self) -> dict[str, Any]:
        completed_frames = sum(1 for f in self.frames if f.completed)
        return {
            "clock_ms": self.clock_ms,
            "bandwidth_bytes_per_ms": BYTES_PER_MS,
            "segment_limit": self.segment_limit,
            "segment_header_bytes": SEGMENT_HEADER_BYTES,
            "segment_data_capacity": self.segment_limit - SEGMENT_HEADER_BYTES,
            "minimum_segment_limit": MIN_SEGMENT_LIMIT,
            "maximum_segment_limit": MAX_SEGMENT_LIMIT,
            "total_bytes_received": self.total_bytes_received,
            "queued_images": len(self.image_queue),
            "queued_sync_frames": len(self.sync_queue),
            "in_flight_frame": (
                self._frame_view(self.active) if self.active is not None else None
            ),
            "counts": {
                "images_submitted": len(self.images),
                "images_delivered": sum(
                    1 for j in self.images.values() if j.status == "delivered"
                ),
                "images_in_error": sum(
                    1 for j in self.images.values() if j.status == "error"
                ),
                "sync_frames_submitted": len(self.sync_jobs),
                "sync_frames_completed": sum(
                    1 for j in self.sync_jobs.values() if j.completed_ms is not None
                ),
                "frames_started": len(self.frames),
                "frames_completed": completed_frames,
            },
        }

    def _frame_view(self, frame: FrameRecord) -> dict[str, Any]:
        payload_base64 = None
        if frame.kind == "sync" and frame.completed:
            payload_base64 = base64.b64encode(frame.content).decode("ascii")
        return {
            "frame_id": frame.frame_id,
            "kind": frame.kind,
            "started_ms": frame.started_ms,
            "header_bytes": frame.header_bytes,
            "content_bytes": frame.content_bytes,
            "wire_bytes": frame.wire_bytes,
            "bytes_received": frame.bytes_received,
            "first_byte_arrival_ms": frame.first_byte_arrival_ms,
            "last_byte_arrival_ms": frame.last_byte_arrival_ms,
            "completed_ms": frame.completed_ms,
            "status": "received" if frame.completed else "sending",
            "image_id": frame.image_id,
            "segment_seq": frame.segment_seq,
            "last_segment": frame.last_segment,
            "header_hex": frame.header.hex() if frame.header else None,
            "note": frame.note,
            "payload_base64": payload_base64,
        }

    def _queue_position(self, job: ImageJob) -> Optional[int]:
        for index, queued in enumerate(self.image_queue, start=1):
            if queued is job:  # identity, not dataclass equality
                return index
        return None

    def _image_summary(self, job: ImageJob) -> dict[str, Any]:
        return {
            "image_id": job.image_id,
            "name": job.name,
            "enqueue_order": job.enqueue_order,
            "status": job.status,
            "submitted_ms": job.submitted_ms,
            "original_bytes": job.original_bytes,
            "original_sha256": job.sha256,
            "segments_started": len(job.segments),
            "segments_completed": sum(1 for s in job.segments if s.completed),
            "wire_bytes_received": sum(s.bytes_received for s in job.segments),
            "data_bytes_assembled": len(job.reassembled),
            "delivered_ms": job.delivered_ms,
            "verified": job.verified,
            "error": job.error,
            "queued_position": self._queue_position(job),
        }

    def _image_detail(self, job: ImageJob) -> dict[str, Any]:
        detail = self._image_summary(job)
        detail["segments"] = [self._frame_view(s) for s in job.segments]
        detail["received_sha256"] = (
            hashlib.sha256(job.reassembled).hexdigest()
            if job.reassembled
            else None
        )
        detail["content_base64"] = (
            base64.b64encode(job.reassembled).decode("ascii")
            if job.status == "delivered"
            else None
        )
        return detail


engine = LinkEngine()
