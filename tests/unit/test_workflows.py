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
    xcheck = next((s for s in steps if s.get("id") == "qvix_xcheck"), None)
    assert xcheck is not None
    issue_step = next(s for s in steps if s.get("name") == "Create issue on failure")
    assert "steps.qvix_xcheck.outputs.mismatch" in issue_step["if"]
