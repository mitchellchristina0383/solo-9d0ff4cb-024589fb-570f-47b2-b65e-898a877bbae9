#!/usr/bin/env python3
"""Live self-check against a running instance (default http://127.0.0.1:8000).

Usage: python3 scripts/self_check.py [base_url]
Requires only the Python standard library.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def main() -> int:
    image = "".join(
        f"PATROL-CAM line={i:03d} {'ABCDEFGHIJ' * (i % 3 + 1)}\n"
        for i in range(1, 9)
    ).encode()
    sha = hashlib.sha256(image).hexdigest()
    checks: dict[str, object] = {}

    call("POST", "/reset")
    call("POST", "/segment-limit", {"limit": 22})
    img = call("POST", "/images", {"content_base64": b64(image), "name": "self-check"})

    mid = call("POST", "/advance", {"ms": 33})
    in_flight = mid["state"]["in_flight_frame"]
    print(f"t=33ms  in-flight segment #{in_flight['frame_id']} "
          f"wire={in_flight['wire_bytes']} sent={in_flight['bytes_received']}")

    sync = call("POST", "/sync", {
        "content_base64": b64(b"TCX-SYNC clock=33ms"),
        "note": "inserted mid-image",
    })
    print(f"sync queued at t={sync['clock_ms']}ms, position={sync['queued_position']}, "
          f"wire={sync['wire_bytes']}B")

    limit = call("POST", "/segment-limit", {"limit": 40})
    print(f"limit 22 -> 40 applied={limit['applied']}, "
          f"effective_from={limit['effective_from']}")
    rejected = call("POST", "/segment-limit", {"limit": 2})
    print(f"limit 2 rejected={not rejected['applied']}, reason={rejected['reason']}, "
          f"limit still {rejected['current_limit']}")
    checks["invalid_limit_rejected"] = not rejected["applied"]
    checks["limit_unchanged_after_reject"] = rejected["current_limit"] == 40

    tail = call("POST", "/advance", {"ms": 2000})

    detail = call("GET", f"/images/{img['image_id']}")
    checks["delivered"] = detail["status"] == "delivered"
    checks["sha256_matches"] = detail["received_sha256"] == sha
    checks["bytes_match"] = detail["data_bytes_assembled"] == len(image)

    received = call("GET", "/received")
    sync_frames = [f for f in received["frames"] if f["kind"] == "sync"]
    image_frames = [f for f in received["frames"] if f["kind"] == "image"]
    checks["sync_sent_before_image_finished"] = (
        sync_frames[0]["started_ms"] < detail["delivered_ms"]
    )
    checks["sync_payload_intact"] = (
        base64.b64decode(sync_frames[0]["payload_base64"]) == b"TCX-SYNC clock=33ms"
    )
    checks["every_segment_has_header"] = all(
        f["header_bytes"] == 2 for f in image_frames
    )
    checks["no_segment_over_limit"] = max(f["wire_bytes"] for f in image_frames) <= 40
    checks["wire_bytes_accounted"] = (
        sum(f["wire_bytes"] for f in received["frames"])
        == received["total_bytes_received"]
    )

    print("\nsegment timeline (wire bytes / content bytes / start..end ms):")
    for f in image_frames:
        print(f"  frame {f['frame_id']:>2} seq={f['segment_seq']:>2} "
              f"wire={f['wire_bytes']:>2} data={f['content_bytes']:>2} "
              f"{f['started_ms']}..{f['completed_ms']}"
              f"{'  LAST' if f['last_segment'] else ''}")
    print(f"\nsync frame {sync_frames[0]['frame_id']}: "
          f"{sync_frames[0]['started_ms']}..{sync_frames[0]['completed_ms']} ms, "
          f"note={sync_frames[0]['note']}")
    print(f"image delivered at {detail['delivered_ms']} ms "
          f"({detail['original_bytes']}B image + "
          f"{sum(f['wire_bytes'] for f in received['frames']) - detail['original_bytes']}B "
          f"headers+sync)")
    print(f"idle after delivery: {tail['idle_ms']} ms")

    print()
    failed = [k for k, v in checks.items() if not v]
    for key, value in checks.items():
        print(f"  [{'PASS' if value else 'FAIL'}] {key}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
