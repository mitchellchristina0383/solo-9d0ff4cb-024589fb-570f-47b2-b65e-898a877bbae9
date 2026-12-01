"""Pydantic request/response models used by the public API and /docs."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


# ----------------------------------------------------------------- requests
class ImageSubmitRequest(BaseModel):
    content_base64: str = Field(
        ...,
        description="整幅原图的 base64 编码内容（1..32768 字节）。",
        examples=[
            "UEFUUk9MLUNBTS1GUkFNRS0wMDAxLTAwMDItMDAwMy0wMDA0"
        ],
    )
    name: Optional[str] = Field(
        default=None,
        max_length=64,
        description="可读的图像名，缺省自动生成。",
        examples=["patrol-frame-0001"],
    )


class SyncSubmitRequest(BaseModel):
    content_base64: str = Field(
        ...,
        description="对时帧的 base64 编码内容（1..256 字节），对时帧没有段头。",
        examples=["VENYLVNZTkMtMjAyNi0xMi0wMVQwMDowMDowMFp8dGljaz0xNTAw"],
    )
    note: Optional[str] = Field(
        default=None,
        max_length=128,
        description="附注，仅用于演示与检索。",
        examples=["network-management time sync"],
    )


class SegmentLimitRequest(BaseModel):
    limit: int = Field(
        ...,
        description=(
            "新的图像分段上限（字节，含 2 字节段头）。最小值 3，"
            "最大值 4096；小于 3 时改动被退回。"
        ),
        examples=[40, 2],
    )


class AdvanceRequest(BaseModel):
    ms: int = Field(
        ...,
        ge=1,
        le=1_000_000,
        description="推进的模拟毫秒数，链路每毫秒传输 1 字节。",
        examples=[37],
    )


class DemoRunRequest(BaseModel):
    image_base64: Optional[str] = Field(
        default=None,
        description=(
            "演示用原图内容；缺省时服务端生成一段多行巡检文本。"
            "注意：演示接口会先重置链路状态。"
        ),
    )
    image_name: str = Field(default="patrol-frame-demo", max_length=64)
    initial_limit: int = Field(
        default=22,
        ge=3,
        le=4096,
        description="演示开始时的图像分段上限（含 2 字节段头）。",
    )
    changed_limit: int = Field(
        default=40,
        ge=3,
        le=4096,
        description="暂停后应用的新分段上限；只影响之后新切的段。",
    )
    advance_before_change_ms: int = Field(
        default=33,
        ge=0,
        le=100_000,
        description=(
            "暂停时刻（模拟毫秒，从时钟 0 起）。到该时刻必须正有一个图像段"
            "在发送，且其后还有未切分的图像数据：暂停为 0、落在帧边界、"
            "落在图像开始发送之前、落在末段上或图像已交付，均返回 422。"
        ),
    )
    max_total_ms: int = Field(
        default=2000,
        ge=1,
        le=10_000_000,
        description=(
            "总时限（模拟毫秒），从时钟 0 算起，包含暂停前的发送时间。"
            "预计交付时刻大于该值返回 422；恰好等于该值视为成功。"
        ),
    )


# ---------------------------------------------------------------- responses
class FrameView(BaseModel):
    frame_id: int
    kind: Literal["image", "sync"]
    started_ms: int
    header_bytes: int
    content_bytes: int
    wire_bytes: int
    bytes_received: int
    first_byte_arrival_ms: Optional[int]
    last_byte_arrival_ms: Optional[int]
    completed_ms: Optional[int]
    status: Literal["sending", "received"]
    image_id: Optional[int]
    segment_seq: Optional[int]
    last_segment: Optional[bool]
    header_hex: Optional[str]
    note: Optional[str]
    payload_base64: Optional[str]


class StateCounts(BaseModel):
    images_submitted: int
    images_delivered: int
    images_in_error: int
    sync_frames_submitted: int
    sync_frames_completed: int
    frames_started: int
    frames_completed: int


class StateView(BaseModel):
    clock_ms: int
    bandwidth_bytes_per_ms: int
    segment_limit: int
    segment_header_bytes: int
    segment_data_capacity: int
    minimum_segment_limit: int
    maximum_segment_limit: int
    total_bytes_received: int
    queued_images: int
    queued_sync_frames: int
    in_flight_frame: Optional[FrameView]
    counts: StateCounts


class ImageSummary(BaseModel):
    image_id: int
    name: str
    enqueue_order: int
    status: Literal["queued", "transmitting", "delivered", "error"]
    submitted_ms: int
    original_bytes: int
    original_sha256: str
    segments_started: int
    segments_completed: int
    wire_bytes_received: int
    data_bytes_assembled: int
    delivered_ms: Optional[int]
    verified: bool
    error: Optional[str]
    queued_position: Optional[int]


class ImageDetail(ImageSummary):
    segments: list[FrameView]
    received_sha256: Optional[str]
    content_base64: Optional[str]


class ImageSubmitResponse(BaseModel):
    image_id: int
    enqueue_order: int
    queued_position: int
    name: str
    original_bytes: int
    sha256: str
    submitted_ms: int
    segment_limit_at_submit: int
    clock_ms: int


class SyncSubmitResponse(BaseModel):
    sync_id: int
    enqueue_order: int
    queued_position: int
    wire_bytes: int
    submitted_ms: int
    clock_ms: int


class LimitChangeResponse(BaseModel):
    applied: bool
    reason: Optional[str]
    message: str
    requested_limit: int
    previous_limit: int
    current_limit: int
    minimum_limit: Optional[int] = None
    maximum_limit: Optional[int] = None
    segment_data_capacity: Optional[int] = None
    effective_from: Optional[str] = None
    in_flight_frame: Optional[FrameView]


class AdvanceResponse(BaseModel):
    requested_ms: int
    clock_before_ms: int
    clock_after_ms: int
    advanced_ms: int
    idle_ms: int
    frames_completed: list[FrameView]
    images_delivered: list[ImageSummary]
    state: StateView


class ReceivedResponse(BaseModel):
    clock_ms: int
    total_bytes_received: int
    bytes_per_ms: int
    frame_count: int
    frames: list[FrameView]


class DemoStep(BaseModel):
    step: int
    action: str
    clock_ms: int
    detail: dict[str, Any]


class DemoResult(BaseModel):
    ok: bool
    message: str
    steps: list[DemoStep]
    image: Optional[ImageDetail]
    sync_frames: list[FrameView]
    received_summary: dict[str, Any]
    state: StateView
