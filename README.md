# 巡检相机低速链路联调 API

巡检相机图像经低速链路回传时的联调服务：可在一幅图像传输到一半时插入对时帧、修改图像分段上限，接收机仍能按段头拼齐并交付原图。所有时刻与字节都是**确定性模拟**，便于联调复现。

交互式文档：`http://localhost:8000/docs`。

## 启动

```bash
docker compose up --build -d
# 打开 http://localhost:8000/docs，执行 POST /demo/run 即可一键复现联调场景
docker compose down
```

本地（无 Docker）：

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

测试与自测脚本：

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest                                  # 44 项测试
python3 scripts/self_check.py http://127.0.0.1:8000  # 对运行中的实例做实盘自检
```

## 链路模型

| 规则 | 实现 |
| --- | --- |
| 带宽 | 每模拟毫秒传 1 字节（`BYTES_PER_MS = 1`） |
| 段头 | 每段 2 字节，大端：bit15 = 末段标志，bit14..0 = 零起段序号 |
| 占线上限 | `segment_limit` 计的是**整段**占线字节 = 2 字节段头 + 数据；数据容量 `limit - 2` |
| 下限退回 | `limit < 3`（装不下段头和 1 字节数据）时**不生效**，返回 `applied=false` + `reason`，原值保持不变；`limit > 4096` 同样退回 |
| 正在发的段 | 按开始时的长度照常发完，改上限不截断它 |
| 对时帧 | 无段头；在每个帧边界**优先**发送；同类 FIFO |
| 图像排队 | 图像按入队顺序逐幅发送，同一幅内段号连续；同类 FIFO |
| 改上限生效点 | 下一次**切新段**时；剩余图像字节按新上限续切 |
| 收端交付 | 按实收段头解析段号/末段标志，序号连续且拼齐后校验 SHA-256，一致才 `delivered` |

时钟只在 `POST /advance` 推进；未推进时链路停在当前帧边界，入队/改上限/插入对时帧都不消耗时间。

## 端点

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/images` | 送入一幅原图（base64 内容，1..32768 字节），入队 |
| POST | `/sync` | 插入对时帧（base64 内容，1..256 字节），可随时插入 |
| POST | `/segment-limit` | 修改分段上限（含段头，最小 3）；不合法则退回 |
| POST | `/advance` | 推进模拟时钟 `ms` 毫秒 |
| GET | `/state` | 时钟、上限、队列深度、在发帧、计数 |
| GET | `/received` | 每个帧的实收字节数、首/末字节到达时刻、完成时刻；`kind=image|sync` 过滤 |
| GET | `/frames/{id}` | 单帧明细（含段头 hex、对时帧内容） |
| GET | `/images`、`/images/{id}` | 图像状态；单幅含每段明细与已交付内容 |
| POST | `/reset` | 重置链路与接收机 |
| POST | `/demo/run` | 一键演示：中途插对时帧 + 改上限 + 非法上限退回 + 收齐原图 |

统一约定：`wire_bytes = 2 + content_bytes`（对时帧 `wire_bytes = 内容长度`）；`first_byte_arrival_ms`/`last_byte_arrival_ms`/`completed_ms` 都是模拟毫秒；帧 `started_ms` 是它取得线路的时刻。

## `/demo/run` 参数与判定

演示按**请求里的暂停时刻**编排，所有时刻都从模拟时钟 0 起算：

| 参数 | 含义 |
| --- | --- |
| `advance_before_change_ms` | 暂停时刻（默认为 33 ms）；到该时刻链路必须正有一个图像段在发，且其后还有未切分的图像数据 |
| `initial_limit` | 起始分段上限（含段头），先于第一段生效 |
| `changed_limit` | 暂停后应用的新上限，只影响之后新切的段 |
| `max_total_ms` | **总时限**，从时钟 0 起算并包含暂停前已用掉的时间 |

暂停点必须真的落在“段内且图像已开始发送、还有数据没切段”的位置，否则返回 422：

- `advance_before_change_ms = 0`（时钟未推进，图像尚未开始发送）；
- 落在**帧边界**上（没有在发段，如上限 22 时 t=22、44）；
- 落在**末段**上或图像**已交付**（其后没有可续切的数据）。

到暂停点后：正在发的段按原长度发完 → 送排队中的对时帧 → 按 `changed_limit` 续切剩余图像字节。总时长的预估使用 `changed_limit`（在应用新上限**之前**就算准），`预计交付时刻 = 暂停时刻 + 剩余毫秒`；该值大于 `max_total_ms` 返回 422 并说明各数字，**恰好等于**也判定成功。任何 422 都会重置链路，不留下半截演示；400/422 之外仍可用 `/received` 核对这次演示的收帧时刻。

## 实现要点

- `app/simulation.py` — `LinkEngine`：单线路状态机。`advance` 以帧为粒度推进，帧内按需切分；图像**惰性切段**（`_start_next_frame` 在段开始那一刻才用当前 `segment_limit` 决定长度），因此改上限只影响剩余字节，不需要回滚已发内容。接收端 `_complete_frame` 从**实际段头**解析，而不是读发送端状态。`estimate_ms_to_deliver(image_id, segment_limit=...)` 可对“即将应用”的上限定价，并在目标末段已在发时精确截断。
- `app/main.py` — FastAPI 路由、base64/长度校验、`/demo/run` 场景编排（暂停点校验、按时限推算、总时长判定）。
- `app/models.py` — Pydantic 请求/响应模型，直接生成 `/docs` 里的交互表单。
- `scripts/self_check.py` — 只用标准库的实盘自检脚本。

## 实测结果

`pytest`：44 项全部通过（引擎 25 项 + HTTP 契约 19 项）。覆盖：1 字节/毫秒计时、段头计入上限、在发段不截断、升/降上限只影响后续段、下限 2 退回且链路继续、上限 3 边界可用、对时帧优先且 FIFO、跨图像 FIFO、到达时刻与字节账目守恒、大幅/碎步推进等价、随机 300 例模糊测试（任意交错插入/改限/推进后所有图像仍逐字节交付），以及本次新增的暂停点校验、`max_total_ms` 含暂停前时间、恰好到限成功、按新上限预估。

`scripts/self_check.py`（初始上限 22 → 传输中插 19 字节对时帧 → 上限改 40 → 再试上限 2 被退回）：

```
t=33ms  in-flight segment #2 wire=22 sent=11
sync queued at t=33ms, position=1, wire=19B
limit 22 -> 40 applied=True, effective_from=next_segment_start
limit 2 rejected=True, reason=limit_below_minimum, limit still 40

  frame  1 seq= 0 wire=22 data=20 0..22
  frame  2 seq= 1 wire=22 data=20 22..44
  frame  4 seq= 2 wire=40 data=38 63..103
  ...
  frame 11 seq= 9 wire=34 data=32 343..377  LAST
sync frame 3: 44..63 ms, note=inserted mid-image
image delivered at 377 ms (338B image + 39B headers+sync)
```

解读：改上限时 #2 段已发 11/22 字节，仍按 22 字节发完（22..44）；44 处对时帧插队 19 字节（44..63）；63 起按新上限 40 续切（每段 38 字节数据）；末段 34 字节带末段标志，接收机 377 ms 拼齐 338 字节并通过 SHA-256。10 项自检全 PASS。

`/demo/run` 默认参数结果：`ok=true`，暂停 33 ms，图像 490 字节 + 15 帧，实收 555 字节 = 预计 555 字节，交付时刻 555 ms 与预测一致，段长依次为 22（改动前）/34/40（改动后），非法上限退回。`max_total_ms=555` 恰好到限仍成功；`554` 返回 422。

`/received` 在默认演示后（经真实 HTTP）：

```
clock 555 frames 15 bytes 555
  # 1 image 0                  wire=22 1..22
  # 2 image 1                  wire=22 23..44
  # 3 sync  mid-image time sync wire=37 45..81
  # 4 image 2                  wire=40 82..121
  ...
  #15 image 13                 wire=34 522..555 LAST
```

即暂停时刻 t=33 时 #2 段（22..44）仍在发，对时帧在 44 之后插队（45..81），随后按新上限 40 续切到 555 ms 交付；与暂停 33 + 剩余 522 = 555 一致。

## 余项与边界

- **单进程内存态**：`LinkEngine` 是进程内单例，`/demo/run` 与 `/reset` 会清空全部状态；多副本/多 worker 不共享。如需持久或多实例，需外置状态与加锁（引擎已用 `RLock`）。
- **无真实网卡/波特率**：按题设“每毫秒 1 字节”的抽象模型；未做串口、时钟漂移、误码与重传。
- **分段上限范围为 3..4096**、图像 ≤ 32768 字节（段号 15 位）、对时帧 ≤ 256 字节；超范围请求返回 422。
- **对时帧无段头**：按题面只有图像分段带 2 字节段头；对时帧整帧占线。
- **未提交 Docker 实跑记录**：本沙箱无 Docker 守护进程（`docker` 命令不存在），Dockerfile/Compose 按标准镜像验证过依赖安装与启动路径（在干净目录用 `requirements.txt` 装依赖后起 uvicorn，`/docs`、`/health` 与 `/demo/run` 均通过），但 `docker compose up` 本身未在此环境执行，需在具备 Docker 的机器上复核。
- 未做鉴权、限流、跨进程通知；`/demo/run` 会重置状态，属演示专用接口。
