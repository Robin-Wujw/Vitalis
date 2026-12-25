# 发布与回滚

[文档中心](README.md) · [仓库规范](../AGENTS.md) · [本地检查](../CONTRIBUTING.md) · [运行与排障](operations.md)

**一个发布只验收一个候选 SHA。** 在功能分支提交，隔离验证后切换全部服务，运行验收通过才快进 `main`。任一环节失败，按[失败回滚](#失败回滚)处理。校验在本地和服务器执行，不依赖托管 CI。

## 固定候选

从仓库根目录检查工作区，只提交本次源码、测试、主责文档与必要生成件。另跑受影响的目标测试。排除私人文件和临时产物。

```bash
git status --short
uv sync --locked --extra dev
uv run --locked --extra dev python tools/check.py all --ci
uv run --locked --extra dev python tools/generate_report_examples.py --check
git diff --check
```

提交后核对 `git diff main...HEAD --stat` 与 `git diff main...HEAD --check`，记录 `git rev-parse HEAD`、`git rev-parse 'HEAD^{tree}'` 和 `uv.lock` 摘要。可推临时分支后在服务器 fetch，或传输并校验该提交的 Git bundle。使用源码镜像时另记镜像摘要与生成时间。不在运行目录直接拉取。

## 候选验收

1. **核对现状**　私下查看 systemd 的 unit、drop-in、`ExecStart`、`WorkingDirectory`、`EnvironmentFiles` 和进程实际路径。记录当前版本、依赖、数据库后端、时区和已启用服务。仅提取必要的非敏感字段，不输出完整环境。
2. **隔离安装**　以下 Bash 命令假定已取得候选，`REPO`、`SHA`、`PYTHON` 已分别指向服务器仓库、完整提交及支持的 Python 3.11～3.13。安装到独立目录。

```bash
set -eu
git -C "$REPO" show --no-patch --format='%H %T' "$SHA"
git -C "$REPO" worktree add --detach "/opt/vitalis/releases/$SHA" "$SHA"
cd "/opt/vitalis/releases/$SHA"
export UV_PROJECT_ENVIRONMENT="/opt/vitalis/venvs/$SHA"
uv sync --python "$PYTHON" --locked --extra dev
```

3. **验证候选**　使用独立新库、`VITALIS_ENV=test`、`ZEPP_MOCK=true` 和空外部凭据，不加载生产环境文件。核对树与锁文件，运行目标测试、合成报告生成检查、新库 schema、API 和 worker 冒烟测试。打包和全量检查已在本地完成。
4. **验证实际启用的功能**　通知、反馈入口或公开地址相关变更须用合成参数和假 HTTP 传输运行完整 PushService。覆盖晨晚报、HTML 和 Markdown、有无反馈链接、最终正文摘要、含链接的运输预算，以及业务 `code=200` 加有效流水号。可运行以下测试。

```bash
uv run --locked --extra dev python -m pytest -q tests/test_push_service.py tests/test_daily_push.py tests/test_feedback_links.py tests/integration/test_notification_outbox.py
```

影响 Hermes 行为时另做[多轮验收](agents.md#验收边界)。涉及来源修正时，先核实原文、来源范围和覆盖，按[定向修复](operations.md#定向修复)预览。禁止发送真实测试通知。

## 数据库变更决策

对照运行版本和候选的模型、schema 与现库只读检查，按实际差异选择一行。版本定义见 [database.py](../src/vitalis/adapters/persistence/database.py)，不在手册另存版本清单。

| 差异 | 切换 | 回滚 |
| --- | --- | --- |
| 无变化 | 只读核验，保留现库，不备份、不迁移 | 恢复旧代码与环境 |
| 只加表或字段 | 不备份。先验证正反向 DDL，再停写，以服务用户在现库事务执行同一组 DDL，核对完整性、外键与候选 `check_schema` | 反向 DDL 移除新增结构、恢复旧 revision。预先明确新增数据丢失范围 |
| 必须破坏性变更 | 停写后校验一份临时备份，导入独立候选库，验收后切换配置 | 从校验备份恢复到新路径，检查旧版 schema 后启动 |

**新增结构**　先在受控验证副本演练。仅新增空表、既有结构与数据完全不变且空间不足时，可只读提取完整 schema 与 revision，逐项核对后用结构副本验证。此例外不能用于修改既有表或搬迁数据。切换后核对真实 API，验收后删除验证副本。

**破坏性迁移**　使用旧环境和真实配置。SQLite 按[备份与恢复](operations.md#备份与恢复)处理 WAL / SHM，PostgreSQL 用 `pg_dump` 和 `pg_restore`。文件在仓库外带旧 SHA 和时间戳，记录摘要与完整性。重试时仅复用仍对应停写数据的已验证备份。一次性导入记录保留、丢弃范围，验证 schema、完整性、外键和必要记录，不建立旧版兼容链。

## 切换全部服务

选在定时投递之外。隔离验收通过后保存一组当前切换必需的私密 unit、drop-in、配置与旧路径。先停相关 timer 和写入者，确认进程退出，按上表处理数据库。完整仓库的服务模板位于 `deploy/systemd/`。切换时保留原服务账号、绑定地址、端口和数据目录。

| 服务 | 必须对齐 |
| --- | --- |
| API、worker | 候选 venv、`PYTHONPATH`、包加载位置、时区、数据库。相对路径按工作目录解析 |
| [告警](operations.md#投递目标与告警)和[令牌轮换](agents.md#hermes-令牌自动轮换) | oneshot 使用同一候选与安装环境。恢复相应 timer，首次部署按模板启用 |
| [Hermes](agents.md#移到服务器) | 启动器与 Vitalis 代码同 SHA，Hermes 自身依赖独立。保留私密 home、凭据和会话 |
| `deploy/systemd/vitalis-worker.service` | 看门狗、资源限额、`CacheDirectory`、`TMPDIR`。安装 `deploy/tmpfiles.d/vitalis-spool.conf` 后核对磁盘目录 0700 与 tmpfiles timer |

更新真正生效的路径，执行 `systemctl daemon-reload`，恢复 API、worker、已配置的 timer、网关和其他原有服务。工作树的 HEAD 无法证明进程加载了该提交。

## 运行验收

下例使用默认监听端口。`doctor` 需以服务账号、候选 venv 和实际服务配置单独运行。

```bash
curl --noproxy '*' --fail http://127.0.0.1:8000/live
curl --noproxy '*' --fail http://127.0.0.1:8000/ready
systemctl is-active vitalis-api vitalis-worker vitalis-alerts.timer
sudo systemctl start vitalis-alerts.service
systemctl show vitalis-alerts.service --property=Result
```

合并前逐项记录实际退出码和结果。

- [ ] `doctor` 的 schema、后端和时区正确，worker 在同一库持续更新心跳。
- [ ] API、worker 和所有辅助服务路径一致。只提取进程的 `PYTHONPATH`，在服务环境导入 `vitalis` 核对实际源码、候选 SHA 与锁文件。
- [ ] 隔离合成库生成晨、日、晚、周、月五份报告并通过 API 读回。真实 `/api/data-status` 的状态和覆盖合同有效。
- [ ] 已启用的告警、轮换计时器及网关运行正常。日志只提取错误类别和数量。
- [ ] 合成运输验收不外发。真实投递按期次、类型与供应商状态单独验证，未到窗口保留待验证。

## 合并与清理

服务器通过后再获取最新主线。以下 Bash 命令沿用已验收的 `SHA`。

```bash
set -eu
git fetch origin --prune
git merge-base --is-ancestor origin/main "$SHA"
git switch main
git pull --ff-only origin main
git merge --ff-only "$SHA"
test "$(git rev-parse HEAD)" = "$SHA"
git push origin main
```

无法快进时，回功能分支变基到最新主线，对新 SHA 重新执行全部验收。推送后同步服务器仓库并核对本地、远端、服务与发布记录使用同一 SHA。

1. 用 `git branch --merged main`、远端合并关系和 `git worktree list` 确认临时分支已合并且未被占用。用 `git branch -d` 删除本地分支，删除相应远端临时分支。保留未合并改动。
2. 核对实际路径后清理被替代的 release、虚拟环境、私密回滚副本和临时文件。只保留当前数据库。破坏性发布须清理旧工作库及其附属文件。删除本次及更早的数据库备份、校验文件和旧库副本。
3. 在 `/var/backups/vitalis/deployment-<short_sha>-<date>/acceptance.json` 记录最终 SHA、版本、时间、服务状态、数据库决策、验证结果、删除的备份及大小和分支清理结果。不得包含秘密或健康原文。

## 失败回滚

隔离验收失败不切换。切换后任一检查失败，停止新服务，恢复旧 unit、配置与虚拟环境，按数据库决策回退，再启动旧服务并重新验收。保留必要的回滚材料直到恢复通过。记录失败阶段、退出码、候选和后续处理，不合并失败候选，不重发状态不明的通知。
