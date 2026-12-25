# 参与开发

[文档中心](docs/README.md) · [仓库规范](AGENTS.md) · [发布流程](docs/deployment.md)

## 准备环境

使用 Python 3.11–3.13。在仓库根目录运行，确认分支和工作区后再改动。

```sh
git status --short --branch
python -m pip install 'uv==0.12.9'
uv sync --locked --extra dev
uv run --locked --extra dev vitalis --help
```

按 [AGENTS.md](AGENTS.md) 创建功能分支，先用合成数据复现问题。只使用独立测试库。日常试用见[快速开始](docs/quickstart.md)。

## 选择检查

运行 `uv run --locked --extra dev python tools/check.py <目标>`。基础检查还包括 `git diff --check` 和[文档测试](AGENTS.md#验证基线)。

| 改动 | 目标 |
| --- | --- |
| 文档、导航、生成参考 | `docs` |
| 导入边界和核心合同 | `quick` |
| 分析、存储、API 或 worker | `backend` |
| Skill、Hermes 或浏览器扩展 | `clients`，需要 Node.js |
| 发布包内容及安装 | `package`，提前准备锁定依赖缓存 |
| 新库、独立进程与重启 | `e2e` |
| 候选发布 | `all --ci`，包含以上全部检查 |

后端的合同、集成及其余测试分进程运行，各有内存库和临时目录，共用 600 秒预算。测试仅消费自己创建的用户和任务。读取测试无需排完整同步。超时先定位队列和慢用例，保留失败退出码。

## 更新文档

在[主题索引](docs/README.md#主题归属)找到唯一维护位置。新增指南须能从索引进入并返回，同步更新 `pyproject.toml` 和 `tools/check.py` 的源码包清单。相对链接要能在源码包中打开，仓库独有的测试与部署模板用代码路径标明。历史变更查 Git，待办放在[计划目录](docs/plan/README.md)。

| 改动 | 从源文件重新生成 |
| --- | --- |
| HTTP 客户端或 OpenAPI | 修改 `src/vitalis/api_client.py` 或路由，再运行 `uv run --locked --extra dev python tools/generate_api_reference.py` |
| 合成报告 | 运行 `uv run --locked --extra dev python tools/generate_report_examples.py`，对照 `tests/test_report_acceptance.py`，提交说明列出 `visible_text_length` 前后值 |

两条生成命令加 `--check` 可检查漂移。发布前按[安全要求](SECURITY.md)检查差异。
