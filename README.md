# 浅银暗房·反差滤片套组

照片冲印台要用有限卡位交付一套反差滤片。优先覆盖值范围，分散厂家，及时淘汰漂移或已到检验终点的滤片。

交接结果为带反差缺口、厂家分配和可用截止日的套组清单。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m unittest
```

正常样例首条结果为 `OP-A2`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 交班退片率核对

暗房交班按片单发放张数与已确认退回滤片件数精确核算退片率（`Fraction`，不做整数百分点取整）：旧套组 20000 张退 1 片（`1/20000 = 0.00500000%`），新套组 20001 张先确认退 2 片（`2/20001 = 0.00999950%`，升幅 `+0.00499950 pp`）；新版另有 `RET-NEW-02` 领 1 片等待复验回执，回执 `RCP-NEW-02` 确认并重查后新版退回 **3 件**，升幅 `+0.00999925 pp`（相对 `+199.9850%`，方向均为上升）。

```sh
python3 -m app handover-report --ledger examples/handover-ledger.jsonl   # 流式台账，逐行聚合，额外峰值内存 < 8 MiB
python3 -m app handover-seed                                            # 写入题述场景（幂等）
python3 -m app handover-receipt --key RCP-NEW-02 --order RET-NEW-02 --pieces 1  # 回执确认；同键重试只累加 attempts，不重复计数
python3 -m app handover-report --markdown                                # 单快照事务读数，渲染交班清单
python3 -m unittest tests.test_handover -v                              # 数值/幂等/并发快照/内存测试
python3 scripts/verify_handover.py                                      # 端到端证据脚本
```

回执与出单并发时报告在单个 SQLite 快照事务内取数；JSONL 路径单遍流式扫描、聚合状态固定。定稿清单见 `交班清单.md`，机器报告见 `handover-report.json` 与 `handover-report-briefing.json`。

## 业务流程

- 登记冲印盘径和反差范围。
- 淘汰失效滤片。
- 在三孔托架内优化覆盖。
- 按试条记录撤回漂移藏品。
- 复查同等级替代滤片。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19823，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  handover.py        交班退片率精确核算、回执幂等、SQLite 快照与 JSONL 流式查询
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    optics.py        查询和写入共用的业务规则
tests/               unittest 业务规则、并发、发布与端到端测试（含 test_handover.py）
examples/            正常查询、异常查询和上线操作 JSON；handover-ledger.jsonl 交班台账样例
scripts/             verify_handover.py 交班数值/并发/幂等/内存端到端验证
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
