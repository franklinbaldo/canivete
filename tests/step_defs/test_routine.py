"""Bind routine feature scenarios + routine-specific steps."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

scenarios("../features/routine.feature")


# ── fixtures ─────────────────────────────────────────────────────────


@pytest.fixture
def routine_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated workspace: routines dir, log path, WORKSPACE all under
    tmp_path so scenarios don't bleed into each other."""
    ws = tmp_path / "ws"
    (ws / ".canivete" / "routines").mkdir(parents=True)
    monkeypatch.setenv("WORKSPACE", str(ws))
    monkeypatch.setenv("CANIVETE_ROUTINES_DIR", str(ws / ".canivete" / "routines"))
    monkeypatch.setenv("ROUTINE_LOG", str(ws / ".routine.jsonl"))
    return ws


@pytest.fixture
def routine_state() -> dict:
    return {"run_ids": [], "last_result": None}


def _canivete(args: list[str], ws: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["WORKSPACE"] = str(ws)
    env["CANIVETE_ROUTINES_DIR"] = str(ws / ".canivete" / "routines")
    env["ROUTINE_LOG"] = str(ws / ".routine.jsonl")
    return subprocess.run(
        [sys.executable, "-m", "canivete", *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        env=env,
    )


def _last_run_id(stdout: str) -> str:
    import re

    m = re.search(r"r_[a-z0-9]+", stdout)
    assert m, f"no run id in output:\n{stdout}"
    return m.group(0)


# ── givens ───────────────────────────────────────────────────────────


@given("the routine workspace is empty")
def _empty_ws(routine_workspace: Path) -> None:
    log = routine_workspace / ".routine.jsonl"
    if log.exists():
        log.unlink()


@given(
    parsers.parse(
        'a routine "{name}" exists with steps "{steps}" and check "{check}"'
    )
)
def _seed_spec(routine_workspace: Path, name: str, steps: str, check: str) -> None:
    titles = [s.strip() for s in steps.split(",")]
    body_parts = []
    for i, t in enumerate(titles, start=1):
        body_parts.append(f"## Step {i}: {t}\nBody for {t}.\n")
    text = (
        "---\n"
        f"name: {name}\n"
        f"description: Test routine {name}.\n"
        "checks:\n"
        f'  - shell: "{check}"\n'
        f'    message: "needs {check}"\n'
        "---\n\n"
        + "\n".join(body_parts)
    )
    (routine_workspace / ".canivete" / "routines" / f"{name}.md").write_text(text)


@given(parsers.parse('a run of "{name}" has been started'))
def _started(routine_workspace: Path, routine_state: dict, name: str) -> None:
    r = _canivete(["routine", "init", name], routine_workspace)
    assert r.returncode == 0, r.stderr or r.stdout
    routine_state["run_ids"].append(_last_run_id(r.stdout))


@given(parsers.parse('the file "{filename}" exists in the workspace'))
def _seed_file(routine_workspace: Path, filename: str) -> None:
    (routine_workspace / filename).write_text("x")


# ── whens ────────────────────────────────────────────────────────────


@when("I advance the active run", target_fixture="result")
def _advance(routine_workspace: Path, routine_state: dict) -> subprocess.CompletedProcess:
    rid = routine_state["run_ids"][-1]
    return _canivete(["routine", "next", "--run", rid], routine_workspace)


@when("I end the active run", target_fixture="result")
def _end(routine_workspace: Path, routine_state: dict) -> subprocess.CompletedProcess:
    rid = routine_state["run_ids"][-1]
    return _canivete(["routine", "end", "--run", rid], routine_workspace)


@when(parsers.parse("I goto step {step:d} in the active run"), target_fixture="result")
def _goto(
    routine_workspace: Path, routine_state: dict, step: int
) -> subprocess.CompletedProcess:
    rid = routine_state["run_ids"][-1]
    return _canivete(["routine", "goto", str(step), "--run", rid], routine_workspace)


# The "I run canivete with arguments ..." + "the command exits with code N"
# + "the output contains ..." steps come from conftest.py, but they use the
# cron_log fixture for env, not WORKSPACE/CANIVETE_ROUTINES_DIR. The
# routine_workspace fixture monkeypatches the same envs at session scope,
# so the conftest invocations inherit them via os.environ.copy().
