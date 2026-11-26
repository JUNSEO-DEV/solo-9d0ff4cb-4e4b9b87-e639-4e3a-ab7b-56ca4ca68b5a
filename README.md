# Kubernetes 备份恢复服务（并行调度 / 子资源归主、幂等重试、冲突隔离）

把一份 Kubernetes 备份里的控制器（属主）和它们的子资源恢复到“新集群”。
服务用 **FastAPI** 接收同一命名空间的对象 JSON，按属主关系拓扑恢复：
先拿到属主在目标集群的**新 UID**，再创建子资源并把 `ownerReferences.uid`
改写成新 UID。

**每单并行调度**：一个恢复单在模拟目标最多同时有 **3 个创建请求在途**
（`RESTORE_MAX_IN_FLIGHT` 可调）。某个分支的创建迟迟不回时，其他分支里
属主条件已满足的对象会立刻占满剩余空位开始创建，不再排队干等。子资源
必须等包内属主的新 UID 确认后才能创建；属主丢回执时，只有重试**原单**
认回 UID 后才恢复它的子树。

内置一个**持久化的本地模拟目标集群**：创建对象时签发新 UID，可注入
“创建已落库、回执丢失”故障，也支持**按对象注入创建延迟**。所有工单、
对象状态、新 UID、故障/延迟规则和模拟目标数据都在 SQLite
（Compose 中为挂载卷 `/data/restore.db`），**重启不丢、可继续恢复**。

---

## 1. 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
```

打开 **http://localhost:8000/docs** ，所有接口都能在 Swagger UI 里直接
“Try it out”提交和查询。健康检查：<http://localhost:8000/healthz>。

### 本地 Python（无 Docker 时）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另一个终端：
python scripts/e2e_check.py        # 真机 uvicorn + 重启 + 全链路断言
python -m pytest tests/ -q        # 18 个单元/接口测试
```

数据库路径由 `RESTORE_DB_PATH` 控制，默认 `./data/restore.db`，
Compose 固定为 `/data/restore.db`（命名卷 `restore-data`）。

---

## 2. 在 `/docs` 里三分钟验证三个重点

页面：`POST /api/restore-jobs` → Try it out，请求体下拉框自带四个示例。

### A. 并行 + 按对象延迟：慢分支不堵独立分支

选择示例 **`parallel-delay-demo`**（单号 `restore-parallel-0001`，
4 个相互独立的根对象；`Deployment/slow` 延迟 2s，三个 ConfigMap 各 0.5s），
Execute 后立刻在另一个标签反复调用
`GET /api/restore-jobs/restore-parallel-0001`：

- 三个快 ConfigMap 先占满 3 个在途槽位（`inflight_creates: 3/3`，
  每个对象带 `in_flight: true`）；
- 慢 Deployment 持有最后一个槽位，快对象完成后槽位释放；
- 全程 `inflight_creates ≤ max_in_flight_creates (3)`，
  工单 `running` 期间可实时看到在途对象；
- 最终 4 个对象全部 `created`，`GET /api/target/inflight` 的
  `max_inflight_seen = 3`。

等价 curl（仓库自带 `examples/parallel-delay-request.json`）：

```bash
# 后台提交（带延迟），前台轮询进度
curl -s -X POST localhost:8000/api/restore-jobs \
  -H 'Content-Type: application/json' \
  --data @examples/parallel-delay-request.json &
watch -n 0.2 'curl -s localhost:8000/api/restore-jobs/restore-parallel-0001 | python -m json.tool'
```

### B. 丢回执 → 重试原单认回对象

1. 选择示例 **`lost-receipt-demo`**（单号 `restore-demo-0001`，其中对
   `ReplicaSet/web-7d9f6b8c5` 注入一次“丢回执”），Execute。
   - 工单状态 `incomplete`；
   - ReplicaSet = `receipt_lost`（目标其实已创建，UID 已签发但调用方没收到）；
   - Pod = `waiting_owner`（属主 UID 未确认，绝不提前创建）；
   - Deployment、ConfigMap 等独立分支 = `created`。
2. 调用 **`POST /api/restore-jobs/restore-demo-0001/retry`**。
   - ReplicaSet 变成 **`adopted`** 并补回真实新 UID，`attempts` 仍为 `1`
     （只创建过一次，重试没有重复创建）；
   - Pod 随后 `created`，其 `ownerReferences[0].uid` 等于 ReplicaSet 的新 UID。
3. `GET /api/restore-jobs/restore-demo-0001` 按单号查每个对象的状态/新 UID；
   `GET /api/target/objects?namespace=shop` 查看目标侧完整对象和改写结果。

等价 curl（仓库自带示例文件）：

```bash
curl -s -X POST localhost:8000/api/restore-jobs \
  -H 'Content-Type: application/json' \
  --data @examples/restore-request-demo.json | python -m json.tool

curl -s -X POST localhost:8000/api/restore-jobs/restore-demo-0001/retry \
  | python -m json.tool
```

### C. 同类同名“来自别处” → 冲突并跳过该对象及其后代

1. `POST /api/target/objects`，用示例 **foreign**（或
   `examples/foreign-object.json`）种入一个外来的
   `ConfigMap/shared-config`（UID `foreign-fixed-uid`）。
2. `POST /api/restore-jobs` 选择 **`collision-demo`**
   （单号 `restore-collision-0001`：`shared-config → shared-child`，
   外加独立的 `independent-config`）。
   - `shared-config` = **`conflict`**，信息含目标侧现有 UID/来源；
   - `shared-child` = **`skipped_conflict`**（后代整棵跳过，不落目标）；
   - `independent-config` = `created`，独立分支照常恢复；
   - 工单状态 `completed_with_conflicts`。

```bash
curl -s -X POST localhost:8000/api/target/objects \
  -H 'Content-Type: application/json' --data @examples/foreign-object.json
curl -s -X POST localhost:8000/api/restore-jobs \
  -H 'Content-Type: application/json' --data @examples/collision-request.json
```

---

## 3. HTTP 接口

| 方法 & 路径 | 作用 |
| --- | --- |
| `POST /api/restore-jobs` | 提交恢复单（可自带 `job_id` 单号；同单同体重放等同重试，异重体 409） |
| `GET /api/restore-jobs` | 单号列表 + 状态计数 + 当前在途创建数 |
| `GET /api/restore-jobs/{job_id}` | **按单号查各对象状态、属主键、新 UID、尝试次数、在途标记、延迟与说明** |
| `POST /api/restore-jobs/{job_id}/retry` | 重试/继续原单（幂等对账；单子正在跑时 409） |
| `POST /api/restore` | 宽松入口：单个 K8s 对象 / 对象数组 / `v1/List` / 标准信封 |
| `GET /api/target/objects?namespace=` | 查看模拟目标中的对象（含完整 manifest、新 UID、来源标记） |
| `POST /api/target/objects` | 向模拟目标种入“外来对象”，用于撞名实验 |
| `GET /api/target/inflight` | 模拟目标实时在途创建数与历史高水位（验证并发上限） |
| `GET /healthz`、`/docs`、`/redoc` | 健康检查与文档 |

提交信封：

```json
{
  "job_id": "可空，空则生成 restore-xxxxxxxxxxxx",
  "namespace": "shop",
  "auto_run": true,
  "objects": [ { "apiVersion": "...", "kind": "...", "metadata": { ... } } ],
  "faults": [ { "object_key": "ReplicaSet/web-rs", "lose_receipt_times": 1 } ],
  "delays": [ { "object_key": "Deployment/slow", "delay_seconds": 2 } ]
}
```

- `faults`：创建已落库但回执丢失的注入次数（按对象）。
- `delays`：**按对象**的模拟目标创建延迟秒数（0–120），慢创建会一直占着
  在途槽位，正好用来观察并行调度与槽位复用。

工单视图在运行中持续刷新：顶层 `inflight_creates` / `max_in_flight_creates`
给出当前和上限在途数，每个对象带 `in_flight`（该对象的创建是否在途）与
`configured_delay_seconds`（为它配置的延迟）。

也支持直接把 `examples/backup-list.json` 这样的 `v1/List` POST 到 `/api/restore`。

---

## 4. 实现说明

### 代码结构

```
app/
  main.py      # FastAPI 应用工厂、路由、启动时恢复 stale running 工单
  schemas.py   # Pydantic 模型（含 faults/delays）+ /docs 内置四个示例
  service.py   # 开工单、请求哈希（含延迟规则）、带在途进度的视图组装
  restore.py   # 校验（多属主/环/命名空间/重名）、拓扑排序、有界并行调度状态机
  target.py    # 模拟新集群：唯一约束、新 UID、按对象延迟、丢回执、在途计数
  db.py        # SQLite 表与事务（jobs/objects/target_objects/fault/delay 规则）
  kube.py      # manifest 清洗、来源注解、ownerReference 改写
  config.py    # 状态常量、DB 路径、并发上限 RESTORE_MAX_IN_FLIGHT（默认 3）
scripts/e2e_check.py   # 真 uvicorn 进程 + SIGTERM/重启 + 并行场景的端到端断言
tests/                 # 27 个 pytest + FastAPI TestClient 用例
examples/              # 可直接 @file 提交的 JSON（含 parallel-delay-request）
Dockerfile docker-compose.yml
```

### 有界并行调度（每单最多 3 个在途创建）

恢复不再是一条拓扑链串行跑，而是一个**扫描-派发**调度器：

1. 每轮重新从 SQLite 读取全部对象的最新状态，按拓扑稳定次序扫描；
2. 对每个仍待处理的对象先过**属主闸门**：
   - 属主冲突/跳过 → 本对象 `skipped_conflict`（整棵后代跳过）；
   - 属主 UID 未确认 → `waiting_owner`，本轮不派创建；
   - 无属主或属主已确认 → 可派发；
3. 只要还有空闲在途槽（上限 `MAX_IN_FLIGHT_CREATES=3`），就把可派发对象
   提交给 `ThreadPoolExecutor`（线程数=上限），**其他分支已满足属主条件的
   对象立即开跑，即使前一个分支还在等回执**；
4. `wait(FIRST_COMPLETED)` 等任一创建回来后重新扫描，释放的槽位立刻补给
   新满足条件的对象；属主确认后，它的子对象在下一轮扫描自然被派发；
5. 每个对象**每轮最多对账/创建一次**：丢回执不会在同一轮里自愈，工单以
   `incomplete` 收尾，等 `retry` 原单开启新一轮再按来源注解认回 UID；
6. 本轮所有可推进分支都处理完（无在途、无可派发）后，才汇总工单状态。

在途集合按工单号保存在进程内，驱动 `GET` 视图的实时 `in_flight` 标记；
模拟目标另维护全进程在途计数与高水位，`GET /api/target/inflight` 可核验
并发上限。SQLite 的写锁保证多个 worker 线程的状态/目标写入串行化，目标
侧 `(kind,namespace,name)` 主键让并行撞名在数据库层就失败并转成 `conflict`。

### 校验与顺序

- 所有对象必须能归到唯一一个命名空间（信封 `namespace` 或每个对象的
  `metadata.namespace`，不一致直接 400）。
- 包内属主通过 `ownerReferences[].uid` 匹配备份里的 `metadata.uid`，
  UID 缺失/对不上时退化为 `kind/name` 匹配；**每个对象最多 1 个包内属主**，
  多个返回 400。
- DFS 三色标记做**有环检测**，有环 400 并给出环路径。
- Kahn 拓扑（以输入顺序为稳定次序）保证属主先于后代处理。

### “保留配置 + 更新 ownerReferences”

创建体是原对象的深拷贝：保留 `spec/data/labels/annotations/type/...`，
仅删除源集群下发的 `metadata.uid / resourceVersion / generation /
creationTimestamp / managedFields / selfLink / ...`，然后：

- 写入本单来源注解（幂等认回的依据）：
  - `restore.example.io/job-id = <单号>`
  - `restore.example.io/object-key = Kind/name`
  - `restore.example.io/source-uid = <备份原 UID>`
- 把指向包内属主的 `ownerReferences[].uid` 改成属主在目标的新 UID；
  `name/apiVersion/controller/blockOwnerDeletion` 保持不变。
  包外 ownerReference 原样保留。

### 丢回执后的认回（幂等核心）

模拟目标的 create 顺序是：**唯一性检查 → 签发新 UID → 写 SQLite 并提交 →
（如命中故障）抛出 `ReceiptLost`**。异常刻意不携带 UID，真实模拟“不知道
到底建成没有”。

重试原单时，对每个未确认对象先按 K8s 身份
`(kind, namespace, name)` 查目标：

| 目标中的对象 | 判定 | 处理 |
| --- | --- | --- |
| 不存在 | 未创建 | 构造 manifest 后 create |
| 存在且注解 `job-id/object-key` 与本单一致 | **本单对象** | `adopted`，认回其 UID，不重复 create |
| 存在但无本单来源 / 是别的单号 | **外来对象** | `conflict`，清空待写 UID，整棵后代 `skipped_conflict` |

本地 SQLite 也持久化每个对象的 `status/target_uid/attempts`，所以即使
服务重启，对账逻辑完全一样。目标侧同样持久化在同一个卷里。

### 状态机

对象：`pending →`（无属主或属主已确认）`created`；重试对账可把未知结果
变成 `adopted`。异常分支：`receipt_lost`、`error`（均可重试）、
`waiting_owner`（属主 UID 未确认）、`conflict`、`skipped_conflict`。

工单：`pending | running | incomplete | completed |
completed_with_conflicts`。只要还有 `receipt_lost/error/waiting_owner/
pending` 就判 `incomplete`，提示重试；全部确认后，按是否存在冲突节点判
`completed(_with_conflicts)`。

### 重启与并发

- 每次状态推进都立即提交 SQLite；`docker compose restart` / 进程被杀后，
  `GET` 单号仍可查全部状态和 UID，`retry` 继续即可。
- 启动时把遗留在 `running` 的工单当作“中断于半程”，用后台线程自动跑一轮
  幂等对账（e2e 中用“手动把单子置 running 再重启”验证了自动续跑）。
- 单工单一把进程内非阻塞锁，重复点 retry 不会并发执行，正在跑时返回 409；
  不同工单互不阻塞，各自维护独立的在途集合与 3 槽位池。
- 并行 worker 共享一个 SQLite 连接（RLock 串行化写入）和一个模拟目标；
  目标侧主键约束兜底并行撞名，不会写出重复对象。

---

## 5. 实测结果

本环境没有 Docker daemon / docker CLI，因此 Compose 文件只做了 YAML 解析
校验，**镜像构建和 `docker compose up` 需在有 Docker 的环境执行**；应用本身
已用等价的本地 uvicorn + 同一个 SQLite 文件完整实测：

- `python -m pytest tests/ -q`：**27 passed**（原 18 个用例全部保留通过，
  新增 `tests/test_parallel.py` 9 个并发用例），覆盖：
  - 正常三层属主链与新 UID/ownerRef 改写（并行下属主先于后代不变）；
  - 丢回执 → 重试原单 `adopted`、不重复创建、子资源拿到新属主 UID；
  - 同单重放幂等；外来同名冲突 + 子树跳过 + 独立分支并行成功；
  - **5 个独立根各 0.4s：模拟目标高水位恰好 3、从不超过 3**；
  - **慢/丢回执分支占槽时，独立分支同轮仍创建成功，不排队**；
  - 运行中轮询视图：`inflight_creates` 实时在 0–3 间变化、`in_flight`
    标记与之一致；同单并发 retry 返回 409；延迟规则越界 400、重试后仍在；
  - 多属主 / 环 / 命名空间不一致 / 重名 400；异重体同单号 409；
  - 跨“进程”（新建 app/同 DB 文件）状态与 UID 存活、retry 续跑；
  - 启动自动恢复 stale `running` 单；宽松 `/api/restore` 入口。
- 墙钟实测（真 TestClient + 真实 `time.sleep` 延迟）：
  - 6 个独立根各 0.5s，串行需 3.0s，**并行实测 1.05s（两波各 3 个）**；
  - 1.0s 慢 Deployment + 0.1s 独立 ConfigMap，**1.02s 同时完成**，
    证明慢分支不阻塞独立分支。
- 真 uvicorn 进程手测（`uvicorn app.main:app`，轮询 `/docs` 同款接口）：
  - `parallel-delay-request.json`：轮询看到 `running inflight=3/3`
    （三个快 ConfigMap）→ 慢 Deployment 单独占 1 槽 → `completed`，
    `/api/target/inflight` 高水位 = 3；
  - `restore-request-demo.json`：首单 `incomplete`（RS `receipt_lost`、
    Pod `waiting_owner`，其余 `created`），retry 后 RS `adopted`、
    Pod `created`，所有对象 `attempts=1`，目标侧无重复对象。
- `python scripts/e2e_check.py`：真实启动两次 uvicorn（中间 SIGTERM +
  改写一单为 `running` 模拟中途被杀），**103 条断言全部 PASS**，覆盖
  `/docs` 可访问、丢回执、撞名、并行延迟与在途上限、重启后查询/续跑/
  自动恢复。

---

## 6. 余项与已知边界

1. **未在本沙箱实跑 Docker**：无 docker 可执行文件/守护进程；`Dockerfile`
   与 `docker-compose.yml` 按标准 python:3.11-slim + 命名卷编写并通过 YAML
   校验，首次在有 Docker 的机器上 `--build` 即会联网装锁定版本依赖。
   本仓库的全部行为已用同版本依赖的本地 uvicorn（含 SIGTERM 重启）实测。
2. **单副本假设**：SQLite + 进程内工单锁/在途集合只支持一个 uvicorn
   worker/副本（Compose 未开多副本）。并行是**单进程内多线程**，不是多
   副本水平扩展；后者需换 Postgres/etcd、把在途槽位与工单锁下沉到存储。
3. **并发上限可配不可逐单覆盖**：上限由环境变量 `RESTORE_MAX_IN_FLIGHT`
   全局控制（默认 3，最小 1）；延迟可逐对象声明，上限暂不逐单声明。
4. **目标是本地模拟器**，不是真正的 Kubernetes。接真集群时新增一个
   `KubeTarget`（异步 create/get、正确处理 409 与 timeout/unknown 两类
   错误、用真实异步客户端控制在途数）即可，编排与状态机不用改；“丢回执”
   对应真实的超时/连接重置后对账，“延迟”对应真实的 API 响应耗时。
5. **命名空间范围**：按需求只处理同一命名空间对象；`Namespace`、CRD、
   ClusterRole 等集群级资源没有做作用域特判。
6. **配置保留策略偏宽**：当前除服务端元数据外原样保留（含 `status`、
   `spec` 中可能不可变/依赖环境的字段）。生产恢复工具通常还要处理
   `status` 子资源、不可变字段清洗、StorageClass/PV 重绑定、webhook/
   CRD/接受顺序、镜像与密钥等。
7. **无鉴权/TLS**，CORS `*`，仅适合内网演示；故障/延迟注入与外来对象
   种入接口也未加保护。
8. 故障与延迟规则按单号持久化（`fault_rules` / `delay_rules`），目前
   只能在提交时声明，尚未提供运行时修改/全局 chaos 开关接口。
