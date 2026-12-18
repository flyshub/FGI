"""workflow 结构自检：步骤 id 唯一、名字齐全、`steps.<id>` 引用都能对上。

起因：在 daily_update 里插步骤时把上一行注释和 `- name:` 拼到了同一行，YAML 仍然能解析，
但两个步骤被合并成一个 —— 结果是新加的「新鲜度巡检」没有输出，开单条件永远为假。
这类错误解析器不报、人工看 step 列表也容易漏，所以固定成测试。
"""

import re
from pathlib import Path

import yaml

WORKFLOW_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _workflows() -> list[Path]:
    return sorted(WORKFLOW_DIR.glob("*.yml"))


def _steps(path: Path) -> list[dict]:
    data = yaml.safe_load(path.read_text())
    return [step for job in data["jobs"].values() for step in job.get("steps", [])]


def test_step_ids_unique():
    for path in _workflows():
        ids = [step["id"] for step in _steps(path) if "id" in step]
        assert len(ids) == len(set(ids)), f"{path.name}: 重复的 step id {ids}"


def test_step_references_resolve():
    """`steps.X.outputs` / `steps.X.outcome` 中的 X 必须是已声明的 id。"""
    for path in _workflows():
        declared = {step["id"] for step in _steps(path) if "id" in step}
        referenced = set(re.findall(r"steps\.([A-Za-z0-9_-]+)\.", path.read_text()))
        missing = sorted(referenced - declared)
        assert not missing, f"{path.name}: 引用了不存在的 step id {missing}"


def test_xcheck_step_wired_to_issue_condition():
    """交叉校验的输出必须真的接在开单条件上（否则检查了也没人看）。"""
    data = yaml.safe_load((WORKFLOW_DIR / "daily_update.yml").read_text())
    steps = [s for job in data["jobs"].values() for s in job.get("steps", [])]
    xcheck = next((s for s in steps if s.get("id") == "v4_xcheck"), None)
    assert xcheck is not None
    issue_step = next(s for s in steps if s.get("name") == "Create issue on failure")
    assert "steps.v4_xcheck.outputs.mismatch" in issue_step["if"]
    assert "steps.v4_xcheck.outputs.sse_error" in issue_step["if"]


def test_xcheck_step_failures_are_visible():
    """交叉校验步骤不能 continue-on-error：环境故障在脚本里跳过，崩溃必须让 job 失败。"""
    data = yaml.safe_load((WORKFLOW_DIR / "daily_update.yml").read_text())
    steps = [s for job in data["jobs"].values() for s in job.get("steps", [])]
    xcheck = next((s for s in steps if s.get("id") == "v4_xcheck"), None)
    assert xcheck is not None
    assert xcheck.get("continue-on-error") in (None, False)
    # 交叉校验只提醒、不改数据：必须放在写回（web / DB 快照 / artifact）之后，崩溃不拦当天写回
    names = [s.get("name") or s.get("id") or "" for s in steps]
    assert names.index("Export web data") < names.index("Cross-check V4 IV against SSE official IV")
    assert names.index("Upload DB snapshot to release") < names.index(
        "Cross-check V4 IV against SSE official IV"
    )
    assert names.index("Upload run artifacts") < names.index(
        "Cross-check V4 IV against SSE official IV"
    )
    assert names.index("Cross-check V4 IV against SSE official IV") < names.index(
        "Create issue on failure"
    )
    # 交叉校验在 check_result 之后，所以不能依赖 check_result（需在 ordering 中将 check_result 置于前）
    assert "steps.check_result.outputs.failed" in xcheck["if"]


def test_issue_branch_distinguishes_pipeline_failure_from_xcheck():
    """failure() 单独触发时不能落进 xcheck 分支；脚本先判 pipeline aborted 再判 xcheck。"""
    data = yaml.safe_load((WORKFLOW_DIR / "daily_update.yml").read_text())
    steps = [s for job in data["jobs"].values() for s in job.get("steps", [])]
    issue_step = next(s for s in steps if s.get("name") == "Create issue on failure")
    assert issue_step["env"]["PIPELINE_FAILED"] == "${{ steps.pipeline.outputs.failed }}"
    assert issue_step["env"]["XCHECK_SSE_ERROR"] == "${{ steps.v4_xcheck.outputs.sse_error }}"
    mark = next(s for s in steps if s.get("id") == "pipeline")
    assert mark["if"] == "failure()"
    assert "failed=true" in mark["run"]
    script = issue_step["with"]["script"]
    assert "const aborted = process.env.PIPELINE_FAILED === 'true';" in script
    assert "else if (!aborted)" in script
    assert script.index("else if (!aborted)") < script.index("else if (xcheck)")
    assert script.index("else if (xcheck)") < script.index("else if (sseError)")
    assert "else if (aborted)" not in script
    assert "else {" not in script  # 无死分支：默认即 pipeline aborted 文案


def test_freshness_step_present():
    """新鲜度巡检步骤必须仍在 workflow 中（序列清单测试不能替代接线测试）。"""
    data = yaml.safe_load((WORKFLOW_DIR / "daily_update.yml").read_text())
    steps = [s for job in data["jobs"].values() for s in job.get("steps", [])]
    freshness = next((s for s in steps if s.get("id") == "freshness"), None)
    assert freshness is not None
    assert (
        freshness.get("run")
        == 'python -m fgi.output.freshness --date "$TARGET_DATE" >> "$GITHUB_OUTPUT"'
    )
