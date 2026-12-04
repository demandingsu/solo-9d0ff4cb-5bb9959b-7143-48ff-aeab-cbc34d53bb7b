# 三杯盲品出杯单（FastAPI + SQLite）

咖啡吧台三角杯测的出杯单系统：两批豆、六名评员、六种摆法各发一组；按杯码登记实际用豆（含袋号）、
凭当前三个杯码交杯并留档、发现配错按杯码报错——未交杯只补错杯，已交杯撤回整组重冲；
供应商召回某袋时，可按豆批+袋号追查到确用该袋的杯、同批缺袋号的待核杯与对应评员。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

本地（无 Docker）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

启动时自动种子：豆批A/豆批B、评员1..6、六种摆法（单杯豆批 × 杯位 1/2/3）各发一组，
三杯计划用豆按摆法生成，初始实际用豆按计划登记（无袋号）。`POST /admin/reset` 可随时重置。
旧版数据库启动时自动轻量迁移：补 `cups.actual_bag_no` 列与留档表，无需手工干预。

## 领域模型

| 表 | 说明 |
| --- | --- |
| `bean_batches` | 两批豆 |
| `tasters` | 六名评员（可继续录入） |
| `arrangements` | 六种摆法 = 单杯豆批(2) × 杯位(3)，每组三杯中只有一杯用不同的豆批 |
| `groups` | 一组三杯，`open`(已发未交) / `submitted`(已交杯) / `withdrawn`(已撤回) |
| `cups` | 杯码唯一；`planned_batch`（出杯单）、`actual_batch`（登记的实际用豆）、`actual_bag_no`（实际用豆袋号）；`valid`/`voided` |
| `repour_sheets` / `repour_items` | 补冲单与明细（作废旧码 → 新码、豆批、杯位） |
| `error_reports` | 报错记录，`cup_id` 唯一，支撑"同一错杯重报返回原补冲单" |
| `submission_records` / `submission_cups` | 交杯留档（不可变快照）：交杯成功那一刻的评员与三杯实际豆批、袋号，带单调办成序号 `seq` |

杯码按自增序号生成（`C0001`…），作废不回收。

## 规则实现

- **袋号登记** `POST /cups/{code}/pour`：请求体可带 `bag_no`。
  - 换豆批（`batch_id` 与当前实际豆批不同）且未重新填袋号 → 自动清空原袋号；
  - 同一豆批重新登记、未给袋号 → 保留原袋号；空白袋号按未填处理。
- **交杯留档** `POST /submissions`：原有全部校验不变；通过后在**同一事务**内写留档，
  快照记下当时的评员与三个杯码各自的实际豆批、袋号，并取一个单调递增的办成序号 `seq`。
  留档写库失败则整事务回滚——**留档失败，交杯也不生效**。留档是不可变快照：
  之后修改杯的登记、整组撤回，都不影响已写留档，追查永远反映交杯当时。
- **顺序**：用豆登记、交杯、报错在同一进程内共用 `STATE_LOCK` 互斥锁，
  锁内完成即"办成"；同时提交时按实际抢到锁的先后落库，留档 `seq` 即生效先后。
- **追查** `GET /traces?batch_id=&bag_no=`：只依据交杯当时的留档，返回三段——
  - `confirmed_cups`：**确用该袋的杯**（同豆批且袋号精确相等）；
  - `pending_cups`：**同批缺袋号的待核杯**（留档里该杯袋号为 NULL）；
  - `legacy_pending_groups`：**旧库待核组**——旧库里交过杯（`submitted_at` 非空）
    却没有当时留档的组（升级前产生的数据无法回溯，整组列出人工核对）。
  每条杯记录都带组号、杯码、评员；评员为空（如未领取的补冲新组）时 `taster_missing=true`。
- **报错** `POST /cups/{code}/report`：
  - 未交杯 → `single` 补冲单：只给错杯换码、按原位补冲（新杯需重新登记实际用豆与袋号），其余照旧；
  - 已交杯 → `full` 补冲单：整组撤回，三杯全部换码重冲；新组沿用**原摆法**、暂不指派评员，
    留给没领过杯的评员（`POST /groups/{id}/claim`，领过杯的评员 409）；
  - 同一错杯重报（含整组撤回时被连带作废的杯）→ 返回原补冲单；
  - 补冲单列出作废的旧码，每杯补冲标出新码、豆批、杯位。

### 设计决定（需求未明处）

1. 交杯校验"与出杯单相符"指**杯码与当前出杯单一致**，不拦截"实际≠计划"的错杯——
   否则"已交杯后发现配错"永远无法发生，撤回整组的分支不可达。错杯由报错流程处理。
2. 报错前要求该杯已登记实际用豆且实际≠计划，否则 409（防止误报）。
3. 已交杯的组仍允许重新登记实际用豆（复核发现登记有误的场景）；留档快照不受影响。
4. 补冲新杯的实际用豆与袋号初始为空，须按杯码登记后该组才能交杯。
5. 袋号为自由文本（供应商编码格式不一），存储前去首尾空格，追查时按精确相等匹配。
6. 留档冗余评员/豆批名称快照：基础数据日后改名或删除，历史留档仍可读。
7. 轻量迁移只做"加列加表"，不回填历史：升级前交过杯的组无法还原当时豆批/袋号，
   统一进 `legacy_pending_groups` 待人工核对，不伪造快照。

## API 一览（详见 /docs）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/bean-batches` `/tasters` | 录入豆批 / 评员 |
| GET | `/arrangements` `/groups` `/groups/{id}` | 摆法、各组状态、出杯单明细 |
| POST | `/cups/{code}/pour` | 按杯码登记实际用豆（可填袋号，换批未重填则清袋号） |
| POST | `/submissions` | 凭当前三个杯码交杯（同事务写留档） |
| GET | `/submission-records` `/submission-records/{id}` | 交杯留档查询（可按 `group_id` 过滤） |
| GET | `/traces?batch_id=&bag_no=` | 按豆批+袋号追查（确用该袋/同批缺袋号/旧库待核组） |
| POST | `/cups/{code}/report` | 按杯码报错配错 → 补冲单 |
| GET | `/repour-sheets` `/repour-sheets/{id}` | 补冲单查询 |
| POST | `/groups/{id}/claim` | 没领过杯的评员领取补冲新组 |
| POST | `/admin/reset` | 清空并重新种子（演示用） |

## /docs 演示步骤

1. `GET /groups` 看六组出杯单（每组三个杯码）。
2. **袋号与召回追查**：`POST /cups/C0001/pour` 填 `{"batch_id":1,"bag_no":"BAG-R1"}`，
   再给组1 另两杯登记不同袋号；组2 杯1 登记同批但不填袋号 → 两组分别 `POST /submissions`
   → `GET /submission-records` 看留档 → `GET /traces?batch_id=1&bag_no=BAG-R1`
   看到 C0001 在确用该袋、C0004 在同批缺袋号待核，均带组号与评员。
3. **改登记/撤回不影响留档**：对 C0001 重新 `pour` 改豆批袋号 → 留档仍是原快照；
   `POST /cups/C0001/report` 整组撤回 → 再追查 BAG-R1 仍能查到当时的 C0001。
4. **交杯前补一杯 / 交杯后整组撤回**等原有流程见 `scripts/demo.sh`。

一键实测脚本（需服务已启动）：

```bash
BASE=http://localhost:8000 ./scripts/demo.sh        # 原有补冲/撤回流程
BASE=http://localhost:8000 ./scripts/demo_trace.sh  # 袋号、留档、追查、旧库待核
```

## 实测结果

环境：Python 3.11 + uvicorn 真实进程（本机无 Docker 守护进程，Compose 配置仅静态核对，见"未完成项"）。

- **单元/集成测试**：`pytest tests/ -q` → **27 passed**（原 12 个补冲/交杯用例无回归，
  新增 15 个袋号/留档/追查/迁移用例）。新增覆盖：
  袋号登记与去空格、换批清袋号、同批重登保留袋号、换批带新袋号；
  交杯留档内容（评员+三杯豆批/袋号快照）、改登记后留档不变、整组撤回后留档与追查不变、
  留档失败整体回滚（组仍 open、无留档、恢复后可正常交杯）、缺评员 `taster_missing`；
  追查确用该袋/同批缺袋号分列、跨豆批同袋号不串、袋号精确匹配、参数校验；
  pour 与交杯并发 5 轮的快照自洽；留档序号单调；
  旧版库（无袋号列、无留档表、含已交杯/已撤回组）启动自动迁移并列入旧库待核。
- **实测脚本**：`scripts/demo.sh`（原流程）与 `scripts/demo_trace.sh`（新流程）对真实
  uvicorn 服务均退出码 0。关键实测输出：
  - 换批未填袋号 → `{"actual_batch_id": 2, "actual_bag_no": null}`；
  - 交杯留档 → 每条含 `seq/group_id/taster/taster_missing` 与三杯 `cup_code/actual_batch/actual_bag_no`；
  - `GET /traces?batch_id=1&bag_no=BAG-R1` → `confirmed_cups=[组1 C0001 评员1]`、
    `pending_cups=[组2 C0004 评员2 袋号null]`、`legacy_pending_groups=[]`；
  - 改登记后留档仍为 `豆批A BAG-R1`；整组撤回后追查 BAG-R1 仍返回 C0001；
  - 无评员补冲组交杯 → 留档与追查杯条目均 `taster_missing=true`。
- **旧库迁移实测**：手工构造降级库（删留档表、cups 去袋号列、组3 标记已交杯）后重启服务，
  表/列自动补齐；追查返回 `legacy_pending_groups=[1,2,3,7]`（含已撤回组与缺评员组，带状态与时间戳），
  迁移后新交杯正常产生 seq=1 留档，且已留档组不再进待核列表。
- **并发次序**：pour 与交杯 barrier 同步对打，两种抢锁先后下留档快照均与办成时状态一致，
  连续 5 轮无中间态、无失败。

## 未完成项 / 限制

1. **Docker 镜像未实际构建**：本环境无 Docker/Podman 守护进程，`Dockerfile` 与
   `docker-compose.yml` 仅经静态核对（YAML 合法、依赖与本地实测环境同版本、
   卷持久化的 SQLite 在容器重启时会自动跑轻量迁移）；请在有 Docker 的机器上
   `docker compose up --build` 后从 `/docs` 复验。
2. 串行化用进程内互斥锁，多副本/多 worker 部署时需改用数据库行锁或唯一约束兜底；
   `seq` 序号同样是进程内计数器（启动时以库内最大值为底），多副本下需换序列表。
3. 无鉴权与操作审计（谁报的错、谁交的杯、谁改的登记未记录操作人）。
4. 补冲新组只能由"从未领过杯"的评员领取；若六名评员都已领过，需先录入新评员。
5. SQLite 单文件，未引入迁移工具（模型演进靠启动时 `create_all` + 定点 `ALTER TABLE`，
   复杂变更仍需删库或借助 `/admin/reset`）。
6. 追查仅基于交杯留档：未交杯的在制品杯不纳入；升级前的历史交杯无法还原，
   只能整组进 `legacy_pending_groups` 人工核对。
