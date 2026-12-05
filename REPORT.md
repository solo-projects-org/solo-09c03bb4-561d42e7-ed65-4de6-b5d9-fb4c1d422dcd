# 完工报告：对开旧报页缝登记与 OCR 归页服务

- 日期：2026-12-05
- 工作目录：`/workspace`（git 仓库；本次所有产物均在工作区，未代为提交）
- 技术栈：FastAPI 0.115.6 + Pydantic v2 + Uvicorn 0.34 + SQLite（标准库 `sqlite3`，WAL）+ Docker Compose

> 本次在原有“页缝登记与 OCR 归页服务”之上，新增了**按图验收**与**发布/已发布查询**
> 三段能力（详见第一表第 12–15 行、第三节实测数字与第五节待办）。

---

## 一、任务要求与落地对照

| # | 题目要求 | 实现位置 | 状态 |
|---|---|---|---|
| 1 | FastAPI 登记原图尺寸和竖直页缝 | `POST /api/images`（`app/main.py`、`app/service.py: register_image`）；校验 `0<seam_x<width`，重复 ID 409 | ✅ |
| 2 | 每张图可改缝一次 | `POST /api/images/{id}/seam`；`seam_changes` 表以 `image_id` 为主键（每图至多一行），第二次改缝返回 **409 `SEAM_CHANGE_ALREADY_USED`**；同值/越界 422 | ✅ |
| 3 | 按裁页版号和左右页接收整页文字与页内像素框，SQLite 留存 | `POST /api/ocr-results`，表 `crop_versions / ocr_pages(UNIQUE(crop_version,side)) / ocr_boxes`；整页文字与逐框（含框文字、序号）事务落盘；同键重传整页替换 | ✅ |
| 4 | 查询现行两页；复扫按整页替换，空结果也算 | `GET /api/images/{id}/current-pages`；改缝后同现行缝的回传即复扫，整页采用其 `text+boxes`；`text=""且boxes=[]` 落库为有效复扫，状态 `rescanned_empty` 并计入覆盖 | ✅ |
| 5 | 其余页可沿用初次识别框，包括迟到回传 | 未复扫侧从全部旧世代框池装配；迟到的旧裁版 `(cv-init,right)` 在改缝/左页复扫后到达仍被接收、还原、归页、换算（演示阶段 5） | ✅ |
| 6 | 框先还原到原图，再按现行页缝归页并换算坐标 | `restore_to_original → assign_and_convert`（`app/service.py`）：左原点 `(0,0)`、右原点 `(crop_seam,0)`；归页后右页 `x'=X-seam`；边界 `X2==s` 归左、`X1==s` 归右、严格跨越才判 cross | ✅ |
| 7 | 跨缝旧框单列待重识别，直到两页都收到复扫 | 响应 `pending_reocr`（含原图坐标、来源裁版/侧/旧缝）；`rescan_coverage.both` 为真时 `reocr_status=resolved`、活动队列清空；`cross_seam_old_box_count` 与 `cross_seam_boxes_all` 保留审计；另有 `GET /api/images/{id}/pending-reocr` | ✅ |
| 8 | 一次查询只用同一份已提交状态 | 查询在单个 `BEGIN` 只读事务内读完所有表再做纯函数装配；WAL 一致性快照；响应回带单调递增 `state_version`（`meta` 表，每次写事务同提交 +1） | ✅ |
| 9 | 写入失败照旧供数 | 查询路径零写入；写事务 `BEGIN IMMEDIATE` 异常整体回滚；专项测试模拟 `ingest_ocr` 故障返回 500 后 `current-pages`/列表仍 200 供数；另有事务回滚测试与 6 写 4 读并发测试 | ✅ |
| 10 | Docker Compose 启动 + 三组演示请求 | `Dockerfile`（python:3.11-slim、健康检查、`uvicorn app.main:app`、`/data` 卷）、`docker-compose.yml`（`api` + 可选 `demo` profile 服务、健康依赖、命名卷）；`scripts/demo.sh`（curl 全序列，含**改缝 / 一页复扫 / 旧结果迟到**三段中文标记）与 `scripts/demo.py`（106 项断言，纯标准库，可在容器内跑） | ✅（compose 未在本沙箱实际执行，见第四节） |
| 11 | 完工前核对改动、自测关键流程、写清功能/实测/待办 | 23 项 pytest 全过；真实 Uvicorn + 两个演示脚本实跑；本报告 | ✅ |
| 12 | 按图验收 API（区编号/像素矩形/最低覆盖率） | `POST /api/images/{id}/region-acceptance`；`RegionIn/RegionAcceptanceIn` 校验矩形正向、覆盖率 ∈ (0,1]、编号唯一、区在原图内（422 `REGION_DUPLICATE_ID` / `REGION_OUT_OF_IMAGE`） | ✅ |
| 13 | 覆盖下界/上界（原图坐标、重叠只计一次、三种判定） | `_union_area` 扫描线求**并集**面积；下界=现行两页有字框，上界=∪待重识别有字框；判定 `pass` / `pending_rescan` / `missing_scan`，用 `Fraction` 精确比较 | ✅ |
| 14 | 全通过 + 验收数据仍现行 → 发布两页与验收结果 | `POST /api/images/{id}/publish`；同一 `BEGIN IMMEDIATE` 事务内重算验收并核对 `acceptance_fingerprint`（SHA-256 规范化 JSON）；未通过 409 `ACCEPTANCE_NOT_PASSED`、指纹过期 409 `ACCEPTANCE_STALE`、缺失 422 | ✅ |
| 15 | 验收未过/写入失败 → 全文库按图查上次发布结果 | `GET /api/images/{id}/published-pages` 取该图 id 最大发布记录；发布写入失败整体回滚，不推进 `state_version`，查询仍返回上次发布 | ✅ |

### 坐标流水线的实测数字（演示构造：原图 2400×1800，旧缝 1200 → 新缝 1180）

| 框（来源） | 页内坐标 | 还原原图坐标 | 现行归页 | 现行页内坐标 |
|---|---|---|---|---|
| 「右页正文」旧 cv-init/right，迟到 | `(50,300)-(300,360)` | `(1250,300)-(1500,360)` | 右 | `(70,300)-(320,360)` |
| 「缝右窄栏」旧 cv-init/left | `(1185,700)-(1198,740)` | `(1185,700)-(1198,740)` | 跨缝边界右侧→**右** | `(5,700)-(18,740)` |
| 「跨缝标题」旧 cv-init/left | `(1160,500)-(1200,560)` | `(1160,500)-(1200,560)` | **跨越 1180** | 不分配，进 `pending_reocr` |
| 「新左页标题」复扫 cv-rescan-left | `(80,120)-(600,190)` | 同左（缝相同恒等） | 左（整页替换） | `(80,120)-(600,190)` |

中间态查询的真实完整响应样例：`docs/example-current-pages.json`。

### 按图验收的实测数字（验收图：原图 2400×1800，旧缝 1200 → 新缝 1180）

四个印刷区按原图坐标验收，复扫前后结果如下（重叠面积只计一次）：

| 区 | 区面积 | 复扫前 下界/上界 | 复扫前判定 | 仅左页复扫 下界/上界 | 两页复扫后 下界/上界 | 最终判定 |
|---|---|---|---|---|---|---|
| R1 左页头条区 `[80,180,440,280]` min 0.5 | 36000 | 19200 / 19200（0.5333） | 通过 | 32400 / 32400（0.9） | 32400 / 32400（0.9） | 通过 |
| R2 跨缝标题区 `[1140,440,1220,580]` min 0.2 | 11200 | 0 / 2400（0 / 0.214286） | **待复扫** | 2800 / 5200（0.25 / 0.464286） | 2800 / 2800（0.25） | 通过 |
| R3 右页正文区 `[1200,260,1900,420]` min 0.3 | 112000 | 15000 / 15000（0.1339） | **漏扫** | 15000 / 15000（0.1339） | 68000 / 68000（0.6071） | 通过 |
| R4 右页下栏区 `[1600,1000,1800,1200]` min 0.5 | 40000 | 0 / 0 | **漏扫** | 0 / 0 | 36000 / 36000（0.9） | 通过 |

关键点：R2 在复扫前**下界为 0、上界 0.214286**，正好落在“下界不足、上界可达”的
`pending_rescan`；两页复扫到齐后待重识别队列清空，上界回落到与下界相同的 0.25。
复扫前整体 `missing_scan`（不可发布，发布请求 409 `ACCEPTANCE_NOT_PASSED`）；
两页复扫后整体 `pass`，发布 201 并在 `published-pages` 查到同一发布 ID。
右页复扫被误重传后，旧指纹发布 409 `ACCEPTANCE_STALE`，`published-pages` 仍返回原发布结果。

真实响应样例：`docs/example-region-acceptance.json`（复扫前含待复扫/漏扫）与
`docs/example-published-pages.json`（成功发布后的查询结果）。

---

## 二、交付物清单

```
app/
  __init__.py        版本
  db.py              SQLite schema（含 publications/publication_regions/publication_pages）、
                     Database、write_tx/read_tx 快照、state_version
  schemas.py         ImageCreate / SeamChangeIn / CropVersionCreate / OcrResultIn / BoxIn /
                     RegionIn / RegionAcceptanceIn / PublishIn
  service.py         登记、改缝一次、裁版/回传留存、坐标流水线、current-view 纯装配、
                     验收区并集覆盖（上下界/判定）、验收指纹、发布与已发布查询
  main.py            create_app 工厂 + 14 个端点（12 个路径模板、14 个操作）+ 统一 ApiError JSON 处理
tests/
  conftest.py                    临时库 + TestClient 夹具
  test_core_flow.py              题目主剧情全链路（含精确坐标断言、空复扫、队列开闭）
  test_api_rules.py              规则/校验/幂等/容错/回滚/并发/边界（11 项）
  test_region_acceptance.py      并集面积、上下界与三种判定、验收指纹、发布与已发布查询（7 项）
  test_delivery_artifacts.py     Dockerfile/compose/演示脚本交付核对（3 项）
scripts/
  demo.sh            curl 演示序列（37 个请求，状态码逐条核对，可重复运行）
  demo.py            标准库端到端演示（106 项断言，退出码 0/1/2）
  run_local.py       无 Docker 本地启动器
docs/
  openapi.json                       导出的 OpenAPI（12 个路径、14 个操作）
  example-current-pages.json          中间态真实响应样例
  example-region-acceptance.json      按图验收真实响应样例（待复扫/漏扫）
  example-published-pages.json        已发布结果查询真实响应样例
  self-test-pytest.txt                pytest -v 完整输出（23 passed）
  self-test-demo-py.log               demo.py 实跑完整日志（106 断言）
  self-test-demo-sh.log               demo.sh 实跑日志（37/37 状态符合）
Dockerfile  docker-compose.yml  .dockerignore  requirements.txt  requirements-dev.txt
pytest.ini  README.md  REPORT.md  data/.gitkeep
```

接口一览（均带中文 summary，Swagger `/docs` 可交互）：
`GET /healthz`、`GET /`、`POST/GET /api/images`、`GET /api/images/{id}`、
`POST /api/images/{id}/seam`、`GET /api/images/{id}/current-pages`、
`GET /api/images/{id}/pending-reocr`、`POST /api/crop-versions`、
`POST/GET /api/ocr-results`、`POST /api/images/{id}/region-acceptance`、
`POST /api/images/{id}/publish`、`GET /api/images/{id}/published-pages`。

---

## 三、实测结果（本沙箱真实执行，2026-12-05）

> 沙箱为 Linux + Python 3.11.2，**无 Docker CLI/daemon、无 root、系统 Python 无 pip**；
> 我在 `/tmp/venv` 用 get-pip 引导出独立虚拟环境并安装
> `fastapi==0.115.6 / uvicorn[standard]==0.34.0 / pydantic 2.14.4 / httpx 0.28.1 / pytest 8.3.4 / PyYAML`
> （与 `requirements.txt` 锁定版本一致），所有自测均在该环境完成。

1. **单元/集成测试：23 passed**（`PYTHONPATH=. python -m pytest -v`，证据
   `docs/self-test-pytest.txt`）。共 23 项：原有 16 项 + 新增 7 项（`test_region_acceptance.py`
   的 7 个用例；`test_delivery_artifacts.py` 也扩检验收/发布脚本路径）：
   - 并集面积：部分重叠 32500（不是简单相加 35000）、包含关系、区外裁剪、无交集为 0；
   - 有字框语义（非空文字才计）、空文字框不计；
   - 四个验收区上下界精确断言与 `pass/pending_rescan/missing_scan` 判定；
   - 上界随待重识别队列开闭：仅左页复扫仍 `pending_rescan`，两页复扫后上界回落为漏扫；
   - 验收为只读（不推进 `state_version`）、区域越界/编号重复/空列表/非法覆盖率 422；
   - 发布成功 201；验收后重传 → 409 `ACCEPTANCE_STALE`；重算未过 → 409
     `ACCEPTANCE_NOT_PASSED`；缺指纹 422；两次失败均不写入，`published-pages` 仍返回上次发布；
   - 发布写事务中途失败 → 回滚，`publication_id`/`state_version` 不前进，已发布结果照常可查；
   - 原有 16 项（主剧情、坐标边界、并发、写入失败供数）保持全过；交付物核对用例扩检了
     验收/发布请求路径。
2. **真实 HTTP 端到端（Uvicorn 起在 127.0.0.1:8000，最终代码）**：
   - `python scripts/demo.py` → **退出码 0，106 项断言全部 ✅**
     （`docs/self-test-demo-py.log` 末尾：`🎉 演示全部通过：106 项断言成功。`）；
   - `bash scripts/demo.sh` → **退出码 0，37 个请求状态码全部符合期望**
     （含验收 200、发布 409/201、已发布查询 404/200 序列，`docs/self-test-demo-sh.log`
     末尾 `演示请求序列完成：所有状态码符合预期 ✅`）；
   - `GET /docs` → 200；`/openapi.json` 导出 12 个路径、14 个操作；服务日志无任何
     error/traceback/500。
3. **SQLite 留存核对**：一轮双脚本运行（demo.py + demo.sh，两套独立 ID）后库内
   `images=6、seam_changes=6、crop_versions=14、ocr_pages=18、ocr_boxes=26`，
   发布相关 `publications=2、publication_regions=8、publication_pages=4`
   （每次运行各 1 次成功发布 × 4 区 × 2 页），`meta.state_version` 单调
   递增到 46（每次提交 +1），证明登记/改缝/回传/发布均事务落盘；两次被拒发布
   （`ACCEPTANCE_NOT_PASSED` / `ACCEPTANCE_STALE`）没有留下发布行。
4. **静态校验**：`bash -n scripts/demo.sh` 通过；`docker-compose.yml` 经
   PyYAML 解析通过且结构断言进入 pytest；`python -m compileall app scripts tests`
   （经 `py_compile`）通过。

复现命令：

```bash
# 方式 A：Docker（评审/目标环境）
docker compose up --build -d
bash scripts/demo.sh                         # 宿主机有 curl/python3
docker compose --profile demo up --build demo # 或容器内跑带断言 demo

# 方式 B：本地 Python
pip install -r requirements-dev.txt
PYTHONPATH=. python -m pytest -q
python scripts/run_local.py &
python scripts/demo.py
bash scripts/demo.sh
```

---

## 四、环境限制（如实说明）

- **本构建沙箱没有 Docker**：无 `docker`/`docker-compose`/`podman` 等 CLI，
  也没有 `/var/run/docker.sock` 与 dockerd，且当前用户无 sudo。因此
  **未能在本机实际执行 `docker compose build/up`**。已做的等价验证：
  Dockerfile 基础镜像与依赖版本（Python 3.11 + 同一 `requirements.txt`）与
  自测环境一致；容器启动命令即我实跑的 `python -m uvicorn app.main:app
  --host 0.0.0.0 --port 8000`；compose YAML 与 Dockerfile 关键配置由
  `tests/test_delivery_artifacts.py` 强制核对。目标环境执行
  `docker compose up --build` 应可直接启动；若构建环境无法访问 PyPI 需配置镜像源。
- 沙箱系统 Python 缺 pip/ensurepip，自测用的是 `/tmp/venv`（工作区外），
  不影响交付代码与镜像构建。
- 演示脚本每次用时间戳+PID 生成唯一 ID，可反复运行不冲突；未提供
  `POST /admin/reset` 之类清库接口（避免误删），容器侧可用
  `docker compose down -v` 清空演示数据。

## 五、待完成项 / 后续建议

1. 在具备 Docker 的评审环境执行一次 `docker compose up --build` 与
   `docker compose --profile demo up --build demo`，补齐容器侧实测记录
   （本报告的应用逻辑已在同版本运行时与真实 HTTP 下验证）。
2. 生产化补强：API 鉴权与操作审计（改缝是高风险一次性操作，建议加操作者身份/
   审批）、请求速率限制、SQLite 定期备份与迁移版本表（当前 schema 为
   `CREATE TABLE IF NOT EXISTS` 初始化）。
3. 坐标能力扩展：目前框为整数轴对齐矩形、竖缝为单一 x 坐标且裁页按整高裁切；
   若旧报存在倾斜/双缝/非矩形框，需要多边形框与仿射变换。
4. 复扫选择策略目前为“同一现行缝下取 `state_version` 最新一条/侧”，
   且改缝额度严格一次；若业务允许档案员二次复核改缝，需要引入缝版本链与
   多代复扫覆盖规则（表结构已预留 `seam_changes` 单行约束，放开即可演进）。
5. 未做图片二进制与裁图产物管理——本服务只登记尺寸/缝位与坐标数据，
   不存储原图/裁页图像文件；如需在查询响应中返回裁页图片 URL，需对接对象存储。
6. 装配出的未复扫页 `text` 由框文字按阅读顺序拼装（框内带 text 时）；
   若 OCR 框不带文字而只有整页 `text`，当前保留在 `legacy_full_texts`/
   `/api/images/{id}` 详情中，后续可做整页文本到新版面的切分对齐。
7. **验收/发布的产品化细节（本次未做）**：验收区目前按整图坐标系内**硬矩形并集**
   计算，未扣除区内的图片/广告等非文字留白；如需按“有字区域”而非“框覆盖”验收，
   可让 OCR 回传附带逐框字密度或像素掩码。发布接口目前无操作者身份/审批，
   且发布结果是**不可撤回的快照**（历史发布记录保留在库内，但尚无 `unpublish`/
   `rollback` 端点）；若需全文库回滚到更早版本，可按 `publications.id` 增加
   `POST published-pages/{publication_id}/activate`。多副本部署时 `state_version`
   与发布表已满足快照一致性，但尚无 WAL 归档/定期备份策略。
