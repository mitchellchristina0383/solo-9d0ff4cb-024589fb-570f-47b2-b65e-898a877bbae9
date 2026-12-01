"""FastAPI surface for the patrol-camera low-speed link integration API."""

from __future__ import annotations

import base64
import binascii
from typing import Annotated, Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from .models import (
    AdvanceRequest,
    AdvanceResponse,
    DemoResult,
    DemoRunRequest,
    DemoStep,
    ImageDetail,
    ImageSubmitRequest,
    ImageSubmitResponse,
    ImageSummary,
    LimitChangeResponse,
    ReceivedResponse,
    SegmentLimitRequest,
    StateView,
    SyncSubmitRequest,
    SyncSubmitResponse,
)
from .simulation import (
    MAX_IMAGE_BYTES,
    MAX_SEGMENT_LIMIT,
    MAX_SYNC_BYTES,
    MIN_SEGMENT_LIMIT,
    SEGMENT_HEADER_BYTES,
    LinkEngine,
)

DESCRIPTION = """
巡检相机低速链路联调 API。

**链路模型**

- 链路带宽固定：每模拟毫秒传输 1 字节。
- 对时帧（time-sync）与图像分段共用这条链路。
- 图像每段前有 2 字节段头（bit15 = 末段标志，bit14..0 = 段序号），
  段头计入占线上限 `wire_bytes = 2 + 数据字节`。
- 分段上限 `segment_limit` 计的是整段占线字节，即段头 + 数据，
  因此可用数据容量为 `segment_limit - 2`。
- 上限小于 3（装不下 2 字节段头和 1 字节数据）时，改动被退回。

**调度规则**

1. 正在发送的段不会被截断，按原长度照常发完。
2. 每个帧边界先送排队的对时帧（同类 FIFO），再续发图像。
3. 新上限在下一次切分新段时生效；剩余图像字节按新上限续切。
4. 接收机按实际收到的段头解析段序号与末段标志，拼齐且校验 SHA-256
   一致后才交付整幅图像。
5. 所有时刻都是模拟时钟毫秒，`advance` 一次可推进任意毫秒。

用 `/demo/run` 可一键复现“传输中途插入对时帧并改上限”的联调场景。
"""

app = FastAPI(
    title="Patrol Camera Low-Speed Link Integration API",
    description=DESCRIPTION,
    version="1.0.0",
    openapi_tags=[
        {"name": "link", "description": "链路状态与时钟推进"},
        {"name": "images", "description": "图像入队、交付查询"},
        {"name": "sync", "description": "对时帧插入"},
        {"name": "config", "description": "图像分段上限"},
        {"name": "receive", "description": "接收机实际收到的字节与时刻"},
        {"name": "demo", "description": "一键端到端联调演示"},
    ],
)

engine = LinkEngine()


def _decode_base64(value: str, field_name: str) -> bytes:
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} 不是合法的 base64 编码。",
        ) from None
    return data


def _state() -> StateView:
    return StateView(**engine.get_state())


def _image_detail(image_id: int) -> ImageDetail:
    detail = engine.get_image(image_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="图像不存在。")
    return ImageDetail(**detail)


def _sync_frame_views() -> list[dict[str, Any]]:
    received = engine.get_received(kind="sync")
    return received["frames"]


@app.get("/", include_in_schema=False, response_class=HTMLResponse)
def index() -> str:
    return (
        "<html><head><meta charset='utf-8'><title>低速链路联调 API</title></head>"
        "<body style='font-family:system-ui;margin:3rem;line-height:1.7'>"
        "<h1>巡检相机低速链路联调 API</h1>"
        "<p>交互式调试与请求模型见 <a href='/docs'>/docs</a>。</p>"
        "<p>一键复现联调场景：在 /docs 中执行 <code>POST /demo/run</code>。</p>"
        "</body></html>"
    )


@app.get("/health", tags=["link"], summary="存活检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/state", response_model=StateView, tags=["link"], summary="当前链路状态")
def get_state() -> StateView:
    return _state()


@app.get(
    "/received",
    response_model=ReceivedResponse,
    tags=["receive"],
    summary="实收字节与到达时刻",
)
def get_received(
    kind: Annotated[
        Optional[str],
        Query(description="按帧类型过滤：image 或 sync；缺省为两类全部。"),
    ] = None,
    include_sending: Annotated[
        bool,
        Query(description="是否包含正在发送、尚未收完的帧。"),
    ] = True,
) -> ReceivedResponse:
    if kind is not None and kind not in ("image", "sync"):
        raise HTTPException(status_code=422, detail="kind 只能是 image 或 sync。")
    result = engine.get_received(kind=kind, include_sending=include_sending)
    return ReceivedResponse(**result)


@app.get(
    "/frames/{frame_id}",
    tags=["receive"],
    summary="单个帧的实收明细",
)
def get_frame(frame_id: int) -> dict[str, Any]:
    frame = engine.get_frame(frame_id)
    if frame is None:
        raise HTTPException(status_code=404, detail="帧不存在。")
    return frame


@app.post(
    "/images",
    response_model=ImageSubmitResponse,
    status_code=201,
    tags=["images"],
    summary="提交一幅原图（入队）",
)
def submit_image(request: ImageSubmitRequest) -> ImageSubmitResponse:
    content = _decode_base64(request.content_base64, "content_base64")
    if not content:
        raise HTTPException(status_code=422, detail="图像内容不能为空。")
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f"图像最大 {MAX_IMAGE_BYTES} 字节。",
        )
    result = engine.submit_image(name=request.name, content=content)
    return ImageSubmitResponse(**result)


@app.get(
    "/images",
    response_model=list[ImageSummary],
    tags=["images"],
    summary="列出所有图像的传输与交付状态",
)
def list_images() -> list[ImageSummary]:
    return [ImageSummary(**item) for item in engine.get_images()]


@app.get(
    "/images/{image_id}",
    response_model=ImageDetail,
    tags=["images"],
    summary="单幅图像的段明细与交付内容",
)
def get_image(image_id: int) -> ImageDetail:
    return _image_detail(image_id)


@app.post(
    "/sync",
    response_model=SyncSubmitResponse,
    status_code=201,
    tags=["sync"],
    summary="插入对时帧（可在图像传输中途插入）",
)
def submit_sync(request: SyncSubmitRequest) -> SyncSubmitResponse:
    content = _decode_base64(request.content_base64, "content_base64")
    if not content:
        raise HTTPException(status_code=422, detail="对时帧内容不能为空。")
    if len(content) > MAX_SYNC_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f"对时帧最大 {MAX_SYNC_BYTES} 字节。",
        )
    result = engine.submit_sync(content=content, note=request.note)
    return SyncSubmitResponse(**result)


@app.post(
    "/segment-limit",
    response_model=LimitChangeResponse,
    tags=["config"],
    summary="修改图像分段上限（装不下段头+1 字节时退回）",
)
@app.patch(
    "/segment-limit",
    response_model=LimitChangeResponse,
    include_in_schema=False,
)
def change_segment_limit(request: SegmentLimitRequest) -> LimitChangeResponse:
    return LimitChangeResponse(**engine.change_segment_limit(request.limit))


@app.post(
    "/advance",
    response_model=AdvanceResponse,
    tags=["link"],
    summary="推进模拟时钟（每毫秒 1 字节）",
)
def advance(request: AdvanceRequest) -> AdvanceResponse:
    return AdvanceResponse(**engine.advance(request.ms))


@app.post(
    "/reset",
    response_model=StateView,
    tags=["link"],
    summary="重置链路与接收机",
)
def reset() -> StateView:
    engine.reset()
    return _state()


# ------------------------------------------------------------------- demo
def _demo_image_bytes() -> bytes:
    lines = []
    for i in range(1, 9):
        lines.append(
            f"PATROL-CAM frame=0001 line={i:03d} "
            f"payload={'ABCDEFGHIJ' * (i % 3 + 1)}"
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


@app.post(
    "/demo/run",
    response_model=DemoResult,
    tags=["demo"],
    summary="一键演示：中途插入对时帧 + 改分段上限，接收机仍收齐原图",
)
def run_demo(request: DemoRunRequest) -> DemoResult:
    engine.reset()
    content = (
        _decode_base64(request.image_base64, "image_base64")
        if request.image_base64
        else _demo_image_bytes()
    )
    if not content:
        raise HTTPException(status_code=422, detail="图像内容不能为空。")
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=422, detail=f"图像最大 {MAX_IMAGE_BYTES} 字节。")
    if not (MIN_SEGMENT_LIMIT <= request.initial_limit <= MAX_SEGMENT_LIMIT):
        raise HTTPException(
            status_code=422,
            detail=f"initial_limit 需在 {MIN_SEGMENT_LIMIT}..{MAX_SEGMENT_LIMIT}。",
        )
    if not (MIN_SEGMENT_LIMIT <= request.changed_limit <= MAX_SEGMENT_LIMIT):
        raise HTTPException(
            status_code=422,
            detail=f"changed_limit 需在 {MIN_SEGMENT_LIMIT}..{MAX_SEGMENT_LIMIT}。",
        )
    pause_ms = request.advance_before_change_ms

    steps: list[DemoStep] = []
    submitted = engine.submit_image(name=request.image_name, content=content)
    steps.append(
        DemoStep(
            step=1,
            action="submit_image",
            clock_ms=engine.clock_ms,
            detail=submitted,
        )
    )

    limit_result = engine.change_segment_limit(request.initial_limit)
    if not limit_result["applied"]:
        engine.reset()
        raise HTTPException(status_code=422, detail=limit_result["message"])
    steps.append(
        DemoStep(
            step=2,
            action="set_initial_segment_limit",
            clock_ms=engine.clock_ms,
            detail=limit_result,
        )
    )

    # ---- pause at the requested instant, then insist on a real mid-image cut.
    if pause_ms > 0:
        advanced = engine.advance(pause_ms)
        pause_view = {
            "advanced_ms": advanced["advanced_ms"],
            "frames_completed": advanced["frames_completed"],
            "in_flight_frame": advanced["state"]["in_flight_frame"],
            "segment_limit": advanced["state"]["segment_limit"],
        }
    else:
        pause_view = {
            "advanced_ms": 0,
            "frames_completed": [],
            "in_flight_frame": None,
            "segment_limit": engine.segment_limit,
        }
    steps.append(
        DemoStep(
            step=3,
            action="advance_into_mid_transmission",
            clock_ms=engine.clock_ms,
            detail=pause_view,
        )
    )

    detail = engine.get_image(submitted["image_id"])
    assert detail is not None
    in_flight = engine.get_state()["in_flight_frame"]

    def _pause_rejected(reason: str) -> None:
        # A rejected demo must not leave a half-run scenario behind.
        engine.reset()
        raise HTTPException(status_code=422, detail=reason)

    if pause_ms == 0:
        _pause_rejected(
            "暂停毫秒为 0：时钟未推进，图像尚未开始发送，无法在中途插入对时帧。"
            f"请把 advance_before_change_ms 设为 1..{request.initial_limit - 1}"
            " 之间、落在首个图像段内部的时刻。"
        )
    if detail["status"] == "delivered":
        _pause_rejected(
            f"暂停时刻 {pause_ms} ms 太晚：图像已在 {detail['delivered_ms']} ms "
            "交付完毕，没有可插入对时帧的中途时刻。"
        )
    if (
        in_flight is None
        or in_flight["kind"] != "image"
        or in_flight["image_id"] != submitted["image_id"]
    ):
        _pause_rejected(
            f"暂停时刻 {pause_ms} ms 落在了帧边界上，当前没有正在发送的图像段；"
            "请换一个段内的暂停毫秒。"
        )
    if in_flight["bytes_received"] <= 0 or in_flight["started_ms"] >= pause_ms:
        _pause_rejected(
            f"暂停时刻 {pause_ms} ms 时图像尚未开始发送；"
            "请把暂停毫秒设为图像开始发送之后、该段发完之前。"
        )
    if in_flight["last_segment"]:
        _pause_rejected(
            f"暂停时刻 {pause_ms} ms 落在最后一段（段号 {in_flight['segment_seq']}）上，"
            "其后不再有未切分的图像数据，无法演示“改上限后续切剩余字节”。"
            "请提前暂停或减小 initial_limit。"
        )

    sync_note = "mid-image time sync"
    sync_payload = (
        f"TCX-SYNC {request.image_name} clock={engine.clock_ms}ms".encode("utf-8")
    )
    sync_result = engine.submit_sync(content=sync_payload, note=sync_note)
    steps.append(
        DemoStep(
            step=4,
            action="insert_sync_frame",
            clock_ms=engine.clock_ms,
            detail=sync_result,
        )
    )

    limit_after = engine.change_segment_limit(request.changed_limit)
    steps.append(
        DemoStep(
            step=5,
            action="change_segment_limit",
            clock_ms=engine.clock_ms,
            detail=limit_after,
        )
    )

    rejected = engine.change_segment_limit(SEGMENT_HEADER_BYTES)
    steps.append(
        DemoStep(
            step=6,
            action="try_invalid_limit_and_expect_rollback",
            clock_ms=engine.clock_ms,
            detail=rejected,
        )
    )

    # Price the rest of the transfer with the *new* limit (the current segment
    # keeps its original length, the sync frame jumps the queue, the remaining
    # image bytes are re-cut).  Total time is measured from simulation clock 0.
    remaining_ms = engine.estimate_ms_to_deliver(
        submitted["image_id"], segment_limit=request.changed_limit
    )
    clock_at_prediction = engine.clock_ms
    total_required_ms = clock_at_prediction + remaining_ms
    if total_required_ms > request.max_total_ms:
        _pause_rejected(
            f"总时限不足：暂停于 {clock_at_prediction} ms，之后仍需 {remaining_ms} ms，"
            f"预计在 {total_required_ms} ms 才交付，超过 max_total_ms="
            f"{request.max_total_ms} ms。请增大 max_total_ms 或提前暂停。"
        )

    advanced = engine.advance(remaining_ms)
    steps.append(
        DemoStep(
            step=7,
            action="advance_until_delivery",
            clock_ms=engine.clock_ms,
            detail={
                "predicted_ms_to_deliver": remaining_ms,
                "predicted_delivery_ms": total_required_ms,
                "advanced_ms": advanced["advanced_ms"],
                "idle_ms": advanced["idle_ms"],
                "delivered_images": [
                    d["image_id"] for d in advanced["images_delivered"]
                ],
            },
        )
    )

    detail = engine.get_image(submitted["image_id"])
    assert detail is not None
    sync_frames = _sync_frame_views()
    received_frames = engine.get_received()["frames"]
    image_frames = [f for f in received_frames if f["kind"] == "image"]
    expected_wire = sum(f["wire_bytes"] for f in received_frames)

    # Frames take the line one after another from t=0, so arrival times must
    # line up byte for byte; this is what /received exposes after the demo.
    cursor = 0
    timeline_consistent = True
    for frame in received_frames:
        if (
            frame["started_ms"] != cursor
            or frame["first_byte_arrival_ms"] != cursor + 1
            or frame["last_byte_arrival_ms"] != cursor + frame["wire_bytes"]
            or frame["completed_ms"] != cursor + frame["wire_bytes"]
        ):
            timeline_consistent = False
        cursor += frame["wire_bytes"]

    sync_started = [f["started_ms"] for f in sync_frames]
    sync_completed = [f["completed_ms"] for f in sync_frames]
    delivered_ms = detail["delivered_ms"]

    checks = {
        "pause_ms": pause_ms,
        "in_flight_at_pause": in_flight,
        "image_started_before_pause": bool(
            in_flight and in_flight["started_ms"] < pause_ms
        ),
        "data_left_after_paused_segment": bool(in_flight and in_flight["last_segment"] is False),
        "image_delivered": detail["status"] == "delivered",
        "image_verified_sha256": detail["verified"],
        "original_bytes": detail["original_bytes"],
        "assembled_data_bytes": detail["data_bytes_assembled"],
        "delivered_ms": delivered_ms,
        "predicted_additional_ms": remaining_ms,
        "predicted_delivery_ms": total_required_ms,
        "delivery_matched_prediction": delivered_ms == total_required_ms,
        "max_total_ms": request.max_total_ms,
        "total_time_within_limit": bool(
            delivered_ms is not None and delivered_ms <= request.max_total_ms
        ),
        "delivery_exactly_at_limit": delivered_ms == request.max_total_ms,
        "sync_frames_sent_during_image_transfer": len(sync_frames),
        "sync_frame_started_ms": sync_started,
        "sync_frame_completed_ms": sync_completed,
        "sync_sent_after_pause_before_delivery": bool(
            sync_frames
            and all(started is not None and started >= pause_ms for started in sync_started)
            and all(done is not None for done in sync_completed)
            and min(sync_completed) < delivered_ms
        ),
        "received_timeline_consistent": timeline_consistent,
        "segment_limit_after_change": engine.segment_limit,
        "segment_limits_seen_by_segments": sorted(
            {
                f["header_bytes"] + f["content_bytes"] for f in image_frames
            }
        ),
        "frames_received": len(received_frames),
        "wire_bytes_received": sum(f["wire_bytes"] for f in received_frames),
        "wire_bytes_expected": expected_wire,
        "invalid_limit_rejected": not rejected["applied"],
        "segment_header_bytes": SEGMENT_HEADER_BYTES,
        "image_data_capacity_after_change": engine.segment_limit - SEGMENT_HEADER_BYTES,
    }

    ok = bool(
        checks["image_delivered"]
        and checks["image_verified_sha256"]
        and checks["assembled_data_bytes"] == checks["original_bytes"]
        and checks["invalid_limit_rejected"]
        and checks["wire_bytes_received"] == checks["wire_bytes_expected"]
        and checks["delivery_matched_prediction"]
        and checks["total_time_within_limit"]
        and checks["image_started_before_pause"]
        and checks["data_left_after_paused_segment"]
        and checks["sync_sent_after_pause_before_delivery"]
        and checks["received_timeline_consistent"]
        and len(sync_frames) == 1
        and all(f["completed_ms"] is not None for f in sync_frames)
    )
    message = (
        "对时帧已在原图传输中途插入并送达；分段上限改动生效，"
        "装不下段头的改动被退回；接收机按段头拼齐原图并校验通过。"
        if ok
        else "演示未通过，请检查步骤明细。"
    )

    return DemoResult(
        ok=ok,
        message=message,
        steps=steps,
        image=ImageDetail(**detail),
        sync_frames=sync_frames,
        received_summary=checks,
        state=_state(),
    )
