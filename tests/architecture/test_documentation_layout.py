"""Enforce one current owner per documentation topic."""

from pathlib import Path
import re

from tools.check import sdist_sources
from vitalis.entrypoints.api.app import app
from tools.check_docs import check_links


ROOT = Path(__file__).parents[2]
CANONICAL = {
    "docs/plan/README.md", "docs/deployment.md",
    "docs/quickstart.md", "docs/architecture.md", "docs/data-contracts.md",
    "docs/zepp.md", "docs/agents.md", "docs/operations.md", "docs/reports.md",
    "docs/reference/zepp-data.md", "docs/reference/charts.md",
    "docs/reference/recovery.md", "docs/reference/training.md",
    "AGENTS.md", "CONTRIBUTING.md", "SECURITY.md",
}


def _read(relative: str) -> str:
    return ROOT.joinpath(relative).read_text(encoding="utf-8")


def test_documentation_navigation_has_one_owner_per_current_topic():
    hub = _read("docs/README.md")
    ownership = hub.split("## 主题归属\n", 1)[1]
    rows = re.findall(r"^\| ([^|]+) \| \[[^]]+\]\(([^)]+)\) \|$", ownership, re.M)
    assert len(rows) >= 10
    assert len(rows) == len({topic.strip() for topic, _ in rows})
    assert len(rows) == len({target for _, target in rows})
    for relative in CANONICAL:
        assert (ROOT / relative).is_file()
        target = relative.removeprefix("docs/") if relative.startswith("docs/") else "../" + relative
        assert f"]({target})" in ownership
    assert "旧版迁移" not in hub


def test_all_guides_are_indexed_packaged_and_have_a_route_back():
    docs = ROOT / "docs"
    hub = _read("docs/README.md")
    packaged = sdist_sources()
    guides = [
        path for path in docs.rglob("*.md")
        if path != docs / "README.md" and path.relative_to(docs).parts[0] not in {"examples", "plan"}
    ]
    for path in guides:
        relative = path.relative_to(docs)
        assert f"]({relative.as_posix()})" in hub, relative
        assert path.relative_to(ROOT).as_posix() in packaged, relative
        parent = "../" * (len(relative.parts) - 1)
        assert f"]({parent}README.md)" in path.read_text(encoding="utf-8"), relative


def test_each_reference_is_reachable_from_its_related_guide():
    for page, guide in (
        ("charts", "reports"), ("recovery", "data-contracts"),
        ("training", "data-contracts"), ("zepp-data", "zepp"),
    ):
        assert f"](reference/{page}.md)" in _read(f"docs/{guide}.md")
    assert check_links(sorted((ROOT / "docs/reference").glob("*.md")), ROOT) == []


def test_handbook_links_work_with_only_the_source_package_files(tmp_path):
    pages = []
    for relative in sdist_sources():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.suffix == ".md":
            target.write_bytes((ROOT / relative).read_bytes())
            pages.append(target)
        else:
            # Only the path is needed for links to code, images and HTML.
            target.touch()
    assert check_links(pages, tmp_path, skill_dir=tmp_path / "skills/vitalis") == []


def test_first_use_and_developer_routes_are_short_and_current():
    hub = _read("docs/README.md")
    readme = _read("README.md")
    english = _read("README.en.md")
    rules = _read("AGENTS.md")
    assert "](quickstart.md)" in hub and "](architecture.md)" in hub
    assert "](docs/quickstart.md)" in readme
    assert "](docs/architecture.md)" in readme
    assert "](CONTRIBUTING.md)" in rules
    assert len(english.splitlines()) <= 20
    assert len(rules.splitlines()) <= 100
    assert len(_read("skills/vitalis/SKILL.md").splitlines()) <= 150


def test_landing_pages_link_readable_examples_and_use_the_isolated_generator():
    for name in ("README.md", "README.en.md"):
        page = _read(name)
        for report in ("morning", "daily", "evening", "weekly", "monthly", "insufficient-data"):
            assert f"](docs/examples/reports/{report}.md)" in page
        assert "](docs/examples/recovery-review.svg)" in page
        assert "tools/generate_report_examples.py --output .tmp/" in page
        assert "](docs/quickstart.md)" in page
        assert "](docs/agents.md" in page


def test_quickstart_provisions_read_access_before_starting_the_demo_api():
    guide = _read("docs/quickstart.md")
    assert guide.index("vitalis demo") < guide.index("token issue --user demo --scope read") < guide.index("vitalis serve")
    assert "VITALIS_ACCESS_TOKEN_FILE" in guide
    assert r"C:\Users\Public" not in guide


def test_zepp_entry_points_to_the_fixed_page_without_extension_setup():
    guide = _read("docs/zepp.md")
    hub = _read("docs/README.md")
    assert "connect-zepp --device --qr" in guide
    assert "`/zepp`" in guide and "认领" in guide and "移除此设备" in guide
    assert "clients/browser_extension" not in guide + hub
    paths = app.openapi()["paths"]
    for path in ("/api/connect/zepp/device-invites", "/api/connect/zepp/device-revocations"):
        assert path in guide and "post" in paths[path]


def test_runtime_examples_track_api_worker_and_authentication():
    paths = app.openapi()["paths"]
    assert "/api/data-status" in paths
    assert "/api/reports/{kind}" in paths
    assert not any(path.startswith("/api/v1") for path in paths)
    assert "start_scheduler()" in _read("src/vitalis/entrypoints/worker.py")
    assert "start_scheduler()" not in _read("src/vitalis/entrypoints/api/app.py")
    from vitalis.application.access_scopes import ACCESS_SCOPES
    assert ACCESS_SCOPES == {"read", "analyze", "sync", "feedback", "manage", "coach", "source_raw"}
    assert all(f"`{scope}`" in _read("docs/agents.md") for scope in ACCESS_SCOPES)
    assert "/api/reports/daily" in _read("docs/quickstart.md")
    assert "Bearer" in _read("docs/agents.md")
    assert "X-User-Id" in _read("docs/agents.md")


def test_repository_rules_and_product_skill_have_distinct_roles():
    rules = _read("AGENTS.md")
    skill = _read("skills/vitalis/SKILL.md")
    integration = _read("docs/agents.md")
    assert not rules.startswith("---\n")
    assert skill.startswith("---\nname: vitalis\n")
    assert "tools/check.py" in rules
    assert "docs/plan/README.md" in rules
    assert "docs/deployment.md" in rules
    assert "tools/check.py" not in skill
    assert "../../" not in skill
    assert "仓库开发" in rules
    assert "根" in integration and "Skill" in integration


def test_plan_folder_indexes_exactly_its_open_items():
    index = _read("docs/plan/README.md")
    listed = re.findall(r"\]\(([a-z0-9-]+\.md)\)", index)
    present = {path.name for path in (ROOT / "docs" / "plan").glob("*.md")} - {"README.md"}
    assert sorted(listed) == sorted(present)
    assert not (ROOT / "docs" / "plan.md").exists()


def test_open_plan_links_are_valid_before_staging():
    plans = sorted((ROOT / "docs" / "plan").glob("*.md"))
    assert check_links(plans, ROOT) == []


def test_plan_index_separates_implementation_validation_and_user_choices():
    index = _read("docs/plan/README.md")
    for heading in ("## 需要改代码", "## 功能已有，等实际验证", "## 等用户选择"):
        assert heading in index


def test_open_plans_explain_status_next_step_and_completion():
    for path in sorted((ROOT / "docs" / "plan").glob("*.md")):
        if path.name == "README.md":
            continue
        content = path.read_text(encoding="utf-8")
        assert "状态：" in content, path.name
        for heading in ("## 现在是什么情况", "## 接下来做什么", "## 怎样算完成"):
            assert heading in content, f"{path.name}: missing {heading}"
