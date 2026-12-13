# 节目发布状态机与流转日志

工作台、嘉宾确认服务、定时任务共用同一套状态规则。每次操作都在 PostgreSQL 中锁定指定组织和会所下的有效节目，检查当前状态，再把节目更新与流转日志一起提交。工作台不能代替嘉宾确认。立即发布、重新发布和到期发布都在写入前重新检查授权。

## 在本地复验

使用 macOS 或 Linux 的普通用户、Python 3.11+、完整 PostgreSQL 16 服务端工具。请确认 `pg_config --bindir` 指向同时含有 `postgres`、`initdb`、`pg_ctl`、`psql` 的目录。多版本环境可直接指定 16 版的 `PG_BIN`。在仓库根目录运行以下命令。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
mkdir -p evidence
PG_BIN="$(pg_config --bindir)" python run_proof.py --junitxml=evidence/postgresql.xml
```

[完整测试输出](evidence/postgresql.log)和 [JUnit 报告](evidence/postgresql.xml)记录了 35 项测试。复跑可另指定 XML 文件名以保留初始记录。公开记录仅将机器路径和主机名替换为通用标记。FastAPI 引用的 OpenTelemetry 日志接口有一条弃用提示，输出已保留。

复验只使用虚构数据。脚本在私有临时目录建库，禁用 PostgreSQL TCP 监听，清除继承的连接参数，通过 Unix socket 运行迁移升级、回退、再次升级与测试，结束后停止并清理实例。测试夹具不读取业务库连接地址，不清空共享表。请使用上述入口启动集成测试。HTTP 用例仅在本机回环地址临时分配端口。测试用 SQL 只用于构造节目主表的最小依赖，生产迁移不执行它。

| 验收项 | 在复验命令后追加的筛选参数 | 通过条件 |
| --- | --- | --- |
| 逐条合法流转 | `-k test_a1` | 图、状态表和 12 条逐边测试一致。每条边查回节目和唯一日志，另核对 84 个不合法组合。 |
| 非法流转 | `-k test_a2` | 草稿直接发布得到 409 和 `detail.current_status=draft`，不查闸门、不写日志。 |
| 双实例并发 | `-k test_a3` | 第一个实例持有行锁时启动第二个。总计发布一次、查闸门一次、记录一次。再次扫描无新增。 |
| 闸门拒绝 | `-k 'test_a4 or test_gate_denies_scheduler'` | 发布和重新发布分别返回 422 及两项原因。定时发布被拒后保持排期，通过复查才写入一次。 |

附加用例覆盖真实 HTTP 请求、审批回调失败、跨组织和跨会所访问、软删除、制作阶段历史、撤销排期与扫描并发、超过百条时跨页发布。用 `-k 'test_http or test_host_contracts or test_transaction_edges'` 可单独运行。

## 接口和状态图

工作台调用 `POST /api/admin/podcast/episodes/{id}/transitions`。路径中的 `id` 是节目 UUID。请求必须含 `action` 和 `comment`。意见允许空字符串，最长 1,000 字。仅 `schedule` 需要未来的带时区时间。以下排期示例中的时间应随执行日期调整。

```json
{"action":"schedule","comment":"审核和确认已完成","scheduled_at":"2099-06-12T18:30:00+08:00"}
```

成功返回 `transition_id`、`episode_id`、`from_status`、`status`、`scheduled_at` 和 `published_at`。取消排期和成功发布都会清空计划时间。重新发布会刷新实际发布时间。组织、会所、执行人和角色均来自已认证上下文。客户端不能在请求体指定身份。

| HTTP | 含义 | 调用方处理 |
| --- | --- | --- |
| 403 | 无权操作或尝试从工作台使用内部动作 | 核实角色，嘉宾和定时动作必须从内部服务触发。 |
| 404 | 节目不存在、已软删或超出组织和会所范围 | 不暴露其他数据范围内的节目。 |
| 409 | 当前状态不能执行该动作 | 读取 `detail.current_status` 后刷新页面。 |
| 422 | 参数错误或发布条件未满足 | 参数校验阅读 `detail`。闸门拒绝逐条展示 `detail.reasons` 中的 code、guest_id 和 message。 |

[Mermaid 源文件](docs/episode-state.mmd)中的 12 条有向边按发起者分成 9 条工作台动作、2 条嘉宾确认动作和 1 条调度动作。草稿编辑不改变状态，单独写入制作阶段日志。

```mermaid
stateDiagram-v2
    draft --> staff_review: submit
    staff_review --> guest_confirming: approve
    staff_review --> draft: reject
    guest_confirming --> ready: guest_confirmed
    guest_confirming --> draft: guest_requested_changes
    ready --> scheduled: schedule
    ready --> published: publish
    scheduled --> published: scheduled_publish
    scheduled --> ready: cancel_schedule
    published --> unpublished: unpublish
    unpublished --> published: republish
    unpublished --> archived: archive
```

## 接入宿主

1. **表和迁移**。先部署 S6-POD-001 的 `podcast_episodes`。将 [日志迁移](migrations/versions/episode_transitions_2563.py) 的 `down_revision` 接到宿主迁移链。独立验证以空迁移链为起点。升级新增 `episode_transitions`、查询历史的部分索引和按站点筛选排期的部分索引。回退移除本单日志表和索引，保留节目主表。独立 Alembic 入口从环境变量 `PODCAST_FLOW_DATABASE_URL` 读取地址。应用使用宿主数据库连接池，配置和密钥由部署环境提供。
2. **身份与工作台**。S2-IAM 将已核验身份转换为 `Actor(Site(org_id, site_id), actor_id, role)`。编辑可提交草稿，管理员可执行全部工作台动作。只读身份不能修改。注册路由时传入认证依赖，不要将示例身份带到生产。
3. **授权闸门**。构造 `EpisodeFlow` 时注入 `check_publish_gate(db, episode_id)`。S6-POD-006 可绑定同一连接后调用单参的 `check_publish_gate(episode_id)`。返回布尔 `passed` 和列表 `reasons`。测试桩在 [Rig.check_publish_gate](tests/test_episode_flow.py) 中，拒绝时可同时返回多项原因。字符串布尔值、缺失字段和相互矛盾的放行结果都不会发布。撤销授权应遵守相同的节目加锁顺序。
4. **嘉宾确认**。审批通过时，同一事务调用可注入的 `on_guest_confirming(db, actor, episode_id, transition_id)`。S6-POD-007 可用日志 UUID 作为确认轮次，调用 `issue_after_approval` 后通过受控的事务消息机制安排通知。回调失败则审批和日志一起回滚。不得在接口响应或日志里放邀请令牌。确认服务在所有嘉宾通过或有人要求修改时，在其事务中调用 `flow.record_guest_outcome(db, site, episode_id, guest_id, outcome, comment)`，传入 `guest_confirmed` 或 `guest_requested_changes`。后者保留修改意见。
5. **草稿与周期**。S6-POD-011 的创建或编辑事务在普通字段更新之外调用 `flow.update_draft_stage(db, actor, episode_id, stage, comment)`。创建时先以空阶段插入，再调用此方法设置初值。不要在普通 PATCH 中直接覆盖阶段。变更和清空均写入 `stage_change`，重复同值不记。送审时在同一 UPDATE 清空草稿专属字段，以满足主表约束。退回后可重新设定阶段。S6-POD-042 按组织、会所和节目过滤未软删日志，取 `action='stage_change' AND to_stage='editing'` 的最早 `created_at` 用于计算制作周期。
6. **定时任务**。向 `install_publish_job` 传入支持 `add_job` 的宿主调度器、状态机、返回受信任站点的函数和系统执行人 UUID。按 1 分钟间隔注册，单进程合并漏跑。每轮按固定时间截点以 UUID 游标分批查找，每批最多 100 条。每个候选独立事务以 `FOR UPDATE SKIP LOCKED` 重查状态、时间和范围。被锁行留给持锁者或下一轮。闸门未通过的行列入返回值 `blocked`，不阻断其他行。返回值 `published` 列出成功发布的节目。宿主应监控任务异常并记录被拒原因。

下列接入函数供宿主在初始化时调用。参数由宿主提供，表使用 SQLAlchemy Core 的 `Table`，调度器使用支持内存任务的 APScheduler 3 风格接口。本模块只负责数据库状态和流转历史，不调用外部媒体服务。

```python
from episode_api import build_router
from episode_flow import EpisodeFlow, install_publish_job

def install(app, engine, episodes, transitions, current_actor, gate_factory,
            issue_confirmations, scheduler, sites, system_actor_id):
    def check_publish_gate(db, episode_id):
        return gate_factory(db).check_publish_gate(episode_id)

    flow = EpisodeFlow(engine, episodes, transitions, check_publish_gate,
                       on_guest_confirming=issue_confirmations)
    app.include_router(build_router(flow, current_actor))
    install_publish_job(scheduler, flow, sites, system_actor_id)
    return flow
```
