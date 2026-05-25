"""`canivete routine` — workspace-defined state machines for agents.

Solves the "scheduled prompt rots" problem: instead of cron-scheduling
a long prompt that goes stale, schedule a trivial entrypoint like
``canivete routine init weekly-review``. The routine definition lives
in the agent's workspace and can be edited between runs. The agent
advances turn-by-turn via ``routine next``, performs real work in
between, then calls ``routine end`` which verifies declared
completion checks before closing the run.

Routine spec format
-------------------

One markdown file per routine at
``$WORKSPACE/.canivete/routines/<name>.md`` (override
``CANIVETE_ROUTINES_DIR``). YAML frontmatter for metadata + checks,
body split by ``## Step N: <title>`` headings. A step may carry a
fenced ``routine`` directive block declaring a sub-routine loop::

    ---
    name: weekly-review
    description: Triage queue then rate posts.
    checks:
      - shell: "test -f .review-summary.md"
        message: "Must produce .review-summary.md before ending."
    ---

    ## Step 1: Triage
    Skim `inbox/`, archive stale items.

    ## Step 2: Rate batch
    ```routine
    call: rate-blogpost
    while: "test $(jq '.rated|length' .progress.json) -lt 5"
    ```
    Run the sub-routine until enough posts are rated.

Storage
-------

Append-only JSONL at the resolved log path (see
``_default_routine_log``). Events: ``start``, ``step``, ``goto``,
``end``, ``abort``. Each event carries a ``run_id`` and optionally a
``parent_run_id``. Multiple runs can be active at once; commands take
``--run <id>`` (or pick implicitly when exactly one is active).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

import typer
import yaml
from rich.table import Table

# `fcntl` is POSIX-only. Lazy + guarded so Windows installs don't blow up at
# import time — every subcommand (cron, tg, …) imports this module via cli.py.
try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover  (only fires on Windows)
    _fcntl = None

from canivete.ui import console, err_console

app = typer.Typer(
    name="routine",
    help="🔁 [cyan]Workspace-defined state machines for agents.[/]",
    no_args_is_help=True,
    rich_markup_mode="rich",
)


# ─── Path resolution ─────────────────────────────────────────────────


def _default_routine_log() -> Path:
    """Same writable cascade as ``cron._default_log_path``, different
    filename. Kept inline rather than refactored into a shared module
    to limit blast radius on cron.py."""
    if override := os.environ.get("ROUTINE_LOG"):
        return Path(override)
    if ws := os.environ.get("WORKSPACE"):
        return Path(ws) / ".routine.jsonl"
    if xdg := os.environ.get("XDG_DATA_HOME"):
        return Path(xdg) / "canivete" / "routine.jsonl"
    return Path.home() / ".local" / "share" / "canivete" / "routine.jsonl"


def _routines_dir() -> Path:
    if override := os.environ.get("CANIVETE_ROUTINES_DIR"):
        return Path(override)
    if ws := os.environ.get("WORKSPACE"):
        return Path(ws) / ".canivete" / "routines"
    return Path.cwd() / ".canivete" / "routines"


# ─── Spec parsing ────────────────────────────────────────────────────


_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_STEP_HEADING_RE = re.compile(r"^##\s+Step\s+(\d+)\s*:\s*(.*?)\s*$", re.MULTILINE)
_DIRECTIVE_RE = re.compile(r"^```routine\s*\n(.*?)\n```\s*$", re.DOTALL | re.MULTILINE)

# Routine names map straight to a filename in _routines_dir(); restrict to a
# safe charset to refuse `..`, slashes, and other path-traversal foot-guns.
# Run ids are minted by `init` as `r_` + 8 lowercase hex chars.
_NAME_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")
_RUN_ID_RE = re.compile(r"\Ar_[a-z0-9]+\Z")

# JSONL event schema version. Bump when the event shape changes in a way
# that older replay code can't handle; `_replay` ignores events whose v
# is higher than what it understands.
_EVENT_V = 1


class RoutineSpec:
    """Parsed routine definition. Steps are 1-indexed.

    `name` is the canonical identifier — always the file stem, never the
    frontmatter `name:` field. Storing the stem (not a mutable display
    string) in run-log events means `next`/`end`/`goto` can always find
    the spec on disk later even if a user retitles it.
    """

    def __init__(self, path: Path, meta: dict, steps: list[dict]) -> None:
        self.name = path.stem
        self.path = path
        self.description: str = meta.get("description", "") or ""
        self.checks: list[dict] = meta.get("checks") or []
        self.steps = (
            steps  # each: {"index": int, "title": str, "body": str, "directive": dict|None}
        )

    def step(self, index: int) -> dict:
        if index < 1 or index > len(self.steps):
            raise IndexError(f"routine {self.name!r} has no step {index} (1..{len(self.steps)})")
        return self.steps[index - 1]


def _parse_spec(path: Path) -> RoutineSpec:  # noqa: C901, PLR0912, PLR0915  validation is linear, splits hurt clarity
    text = path.read_text()
    m = _FRONTMATTER_RE.match(text)
    if not m:
        raise typer.BadParameter(f"{path}: missing YAML frontmatter (--- ... ---)")
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as e:
        raise typer.BadParameter(f"{path}: invalid YAML frontmatter: {e}") from e
    if not isinstance(meta, dict):
        raise typer.BadParameter(f"{path}: frontmatter must be a mapping")
    checks = meta.get("checks") or []
    if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
        raise typer.BadParameter(f"{path}: 'checks' must be a list of mappings")

    body = text[m.end() :]
    headings = list(_STEP_HEADING_RE.finditer(body))
    if not headings:
        raise typer.BadParameter(f"{path}: no '## Step N: title' headings found")

    steps: list[dict] = []
    for i, h in enumerate(headings):
        # Enforce contiguous 1..N numbering up-front: addressing by display
        # number and addressing by position must agree, or `goto`/`next`
        # diverge silently when a user edits a spec to skip numbers.
        expected = i + 1
        actual = int(h.group(1))
        if actual != expected:
            raise typer.BadParameter(
                f"{path}: step heading {actual} out of order — expected {expected}. "
                "Step headings must be a contiguous 1..N sequence."
            )
        start = h.end()
        end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
        chunk = body[start:end].strip("\n")
        directive: dict | None = None
        dm = _DIRECTIVE_RE.search(chunk)
        if dm:
            try:
                directive = yaml.safe_load(dm.group(1)) or {}
            except yaml.YAMLError as e:
                raise typer.BadParameter(f"{path} step {expected}: invalid directive: {e}") from e
            if not isinstance(directive, dict):
                raise typer.BadParameter(f"{path} step {expected}: directive must be a mapping")
            if "call" not in directive and "run" not in directive:
                raise typer.BadParameter(
                    f"{path} step {expected}: routine directive must have either 'call:' or 'run:'"
                )
            if "call" in directive and not isinstance(directive["call"], str):
                raise typer.BadParameter(
                    f"{path} step {expected}: directive 'call' must be a string"
                )
            if "run" in directive and not isinstance(directive["run"], str):
                raise typer.BadParameter(
                    f"{path} step {expected}: directive 'run' must be a string"
                )
            if "while" in directive and not isinstance(directive["while"], str):
                raise typer.BadParameter(
                    f"{path} step {expected}: directive 'while' must be a string"
                )
            if "inputs" in directive:
                if not isinstance(directive["inputs"], list):
                    raise typer.BadParameter(
                        f"{path} step {expected}: directive 'inputs' must be a list"
                    )
                for inp_idx, inp in enumerate(directive["inputs"]):
                    if not isinstance(inp, dict):
                        raise typer.BadParameter(
                            f"{path} step {expected}: directive 'inputs' item {inp_idx} must be a mapping"
                        )
                    if "name" not in inp:
                        raise typer.BadParameter(
                            f"{path} step {expected}: directive 'inputs' item {inp_idx} missing 'name'"
                        )
            chunk = (chunk[: dm.start()] + chunk[dm.end() :]).strip("\n")
        steps.append(
            {
                "index": expected,
                "title": h.group(2),
                "body": chunk,
                "directive": directive,
            }
        )
    return RoutineSpec(path=path, meta=meta, steps=steps)


def _find_spec(name: str) -> RoutineSpec:
    if not _NAME_RE.match(name):
        err_console.print(
            f"[red]Invalid routine name:[/] {name!r} (allowed: letters, digits, '_', '-')"
        )
        raise typer.Exit(1)
    path = _routines_dir() / f"{name}.md"
    if not path.exists():
        err_console.print(f"[red]No such routine:[/] {name} (looked in {path.parent})")
        raise typer.Exit(1)
    return _parse_spec(path)


# ─── Storage / replay ────────────────────────────────────────────────


def _log_path() -> Path:
    return _default_routine_log()


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def _append(event: dict) -> None:
    """Append an event with `v`/`ts` stamped in. Held under fcntl.flock so
    concurrent runs from sibling processes don't interleave even if a
    payload exceeds PIPE_BUF and O_APPEND atomicity stops applying."""
    p = _log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"v": _EVENT_V, "ts": _now_iso(), **event}
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with p.open("a") as f:
        if _fcntl is not None:
            with contextlib.suppress(OSError):
                _fcntl.flock(f.fileno(), _fcntl.LOCK_EX)
        try:
            f.write(line)
        finally:
            if _fcntl is not None:
                with contextlib.suppress(OSError):
                    _fcntl.flock(f.fileno(), _fcntl.LOCK_UN)


def _replay() -> dict[str, dict]:  # noqa: C901  small state-machine, splitting hurts clarity
    """Replay the JSONL log → {run_id: state}. State per run:
    ``{routine, run_id, parent_run_id, step, closed, closed_reason,
    started_ts}``. Events whose schema version is newer than what this
    code understands are skipped; corrupt lines are dropped."""
    runs: dict[str, dict] = {}
    p = _log_path()
    if not p.exists():
        return runs
    for line in p.read_text().splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("v", 1) > _EVENT_V:
            continue
        rid = ev.get("run_id")
        action = ev.get("action")
        if not rid:
            continue
        if action == "start":
            runs[rid] = {
                "run_id": rid,
                "routine": ev["routine"],
                "parent_run_id": ev.get("parent_run_id"),
                "step": 1,
                "closed": False,
                "closed_reason": None,
                "started_ts": ev.get("ts"),
            }
        elif rid not in runs:
            err_console.print(f"[dim]warning: skipping {action!r} for unknown run {rid}[/]")
            continue
        elif rid in runs and not runs[rid]["closed"]:
            if action in ("step", "goto"):
                runs[rid]["step"] = ev["step"]
            elif action == "loop_iter":
                # Pure audit event — state unchanged. Parent's step
                # cursor stays on the loop step across iterations.
                pass
            elif action == "end":
                runs[rid]["closed"] = True
                runs[rid]["closed_reason"] = "end"
            elif action == "abort":
                runs[rid]["closed"] = True
                runs[rid]["closed_reason"] = "abort"
    return runs


def _active_runs(runs: dict[str, dict]) -> dict[str, dict]:
    return {rid: r for rid, r in runs.items() if not r["closed"]}


def _pick_run(run: str | None, runs: dict[str, dict]) -> dict:
    """Resolve --run; if omitted, succeed only when exactly one run is
    active. Errors with the active-id list otherwise."""
    active = _active_runs(runs)
    if run:
        if run not in runs:
            err_console.print(f"[red]Unknown run id:[/] {run}")
            raise typer.Exit(1)
        if runs[run]["closed"]:
            err_console.print(
                f"[red]Run {run} is already closed ({runs[run]['closed_reason']}).[/]"
            )
            raise typer.Exit(1)
        return runs[run]
    if len(active) == 1:
        return next(iter(active.values()))
    if not active:
        err_console.print("[red]No active runs. Start one with `canivete routine init <name>`.[/]")
        raise typer.Exit(1)
    err_console.print(
        "[red]Multiple active runs — pass --run <id>:[/] " + ", ".join(sorted(active))
    )
    raise typer.Exit(1)


# ─── Rendering ───────────────────────────────────────────────────────


def _render_step(spec: RoutineSpec, step: dict, run_id: str) -> None:  # noqa: C901, PLR0912, PLR0915
    """Print a step's body to stdout for the agent to read."""
    console.print(
        f"[bold cyan]{spec.name}[/]  ([yellow]{run_id}[/])  "
        f"[dim]step {step['index']}/{len(spec.steps)} — {step['title']}[/]"
    )
    console.print()
    if step["directive"]:
        d = step["directive"]
        if "call" in d:
            call = d["call"]
            # If a loop condition is declared, evaluate it up-front so we don't ask the
            # agent to spawn a sub-run that would immediately satisfy
            # while-false on its first end. This lets the agent advance past
            # the loop step naturally when the condition is already met.
            should_skip = False
            has_cond = any(k in d for k in ("while", "while_exists", "while_not_exists", "while_json"))
            if has_cond:
                should_skip = not _eval_directive_condition(d)

            cond_desc = " once"
            if "while" in d:
                cond_desc = f" while [magenta]{d['while']}[/] (shell exit 0)"
            elif "while_exists" in d:
                cond_desc = f" while file [magenta]{d['while_exists']}[/] exists"
            elif "while_not_exists" in d:
                cond_desc = f" while file [magenta]{d['while_not_exists']}[/] does not exist"
            elif "while_json" in d:
                cond_desc = f" while JSON condition [magenta]{d['while_json']}[/] is met"

            console.print(
                f"[bold yellow]Loop step:[/] this step calls sub-routine "
                f"[cyan]{call}[/]" + cond_desc
            )
            if step["body"]:
                console.print()
                console.print(step["body"])
            console.print()
            if should_skip:
                console.print(
                    f"[dim]Loop condition already false — skip the sub-routine and run:[/] "
                    f"[green]canivete routine next --run {run_id}[/]"
                )
            else:
                console.print(f"[dim]Next:[/] [green]canivete routine init {call} --parent {run_id}[/]")
        elif "run" in d:
            run_cmd = d["run"]
            console.print(
                f"[bold yellow]Active step command:[/] [magenta]{run_cmd}[/]"
            )
            if "inputs" in d:
                console.print("[dim]Required inputs:[/]")
                for inp in d["inputs"]:
                    desc = inp.get("description") or inp["name"]
                    type_str = inp.get("type", "string")
                    limits = []
                    if "min" in inp:
                        limits.append(f"min={inp['min']}")
                    if "max" in inp:
                        limits.append(f"max={inp['max']}")
                    if "min_words" in inp:
                        limits.append(f"min_words={inp['min_words']}")
                    lim_str = f" ({', '.join(limits)})" if limits else ""
                    console.print(f"  • [cyan]{inp['name']}[/] ({type_str}){lim_str} — {desc}")
            if step["body"]:
                console.print()
                console.print(step["body"])
            console.print()
            console.print(
                f"[dim]To execute and advance, run:[/] [green]canivete routine next --run {run_id}[/]"
            )
    else:
        if step["body"]:
            console.print(step["body"])
        if step["index"] >= len(spec.steps):
            console.print()
            console.print(
                f"[dim]Final step. When done, run:[/] [green]canivete routine end --run {run_id}[/]"
            )
        else:
            console.print()
            console.print(f"[dim]Next:[/] [green]canivete routine next --run {run_id}[/]")


def _eval_json_condition(cond: dict) -> bool:  # noqa: C901, PLR0911, PLR0912
    filepath = cond.get("file")
    if not filepath:
        return False
    workspace = Path(os.environ.get("WORKSPACE") or str(Path.cwd()))
    full_path = workspace / filepath
    if not full_path.exists():
        return False
    try:
        data = json.loads(full_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False

    for k, v in cond.items():
        if k == "file":
            continue
        if k not in data:
            return False
        val = data[k]
        v_str = str(v).strip()

        m = re.match(r"^([<>=!]+)\s*(.+)$", v_str)
        if m:
            op = m.group(1)
            target_key = m.group(2).strip("'\"")
            if target_key in data:
                target_val = data[target_key]
            else:
                try:
                    target_val = float(target_key) if "." in target_key else int(target_key)
                except ValueError:
                    target_val = target_key

            try:
                if op == "<" and val >= target_val:
                    return False
                if op == "<=" and val > target_val:
                    return False
                if op == ">" and val <= target_val:
                    return False
                if op == ">=" and val < target_val:
                    return False
                if op == "==" and val != target_val:
                    return False
                if op == "!=" and val == target_val:
                    return False
            except TypeError:
                return False
        else:
            if isinstance(val, bool):
                v_coerced = str(v).lower() in ("true", "1", "yes")
            elif isinstance(val, (int, float)):
                try:
                    v_coerced = type(val)(v)
                except ValueError:
                    v_coerced = v
            else:
                v_coerced = v
            if val != v_coerced:
                return False
    return True


def _eval_directive_condition(directive: dict) -> bool:
    """Evaluate loop conditions in a directive block. Returns True if loop should continue."""
    if "while_exists" in directive:
        filepath = directive["while_exists"]
        workspace = Path(os.environ.get("WORKSPACE") or str(Path.cwd()))
        return (workspace / filepath).exists()

    if "while_not_exists" in directive:
        filepath = directive["while_not_exists"]
        workspace = Path(os.environ.get("WORKSPACE") or str(Path.cwd()))
        return not (workspace / filepath).exists()

    if "while_json" in directive:
        cond = directive["while_json"]
        if isinstance(cond, dict):
            return _eval_json_condition(cond)

    if "while" in directive:
        rc, _, _ = _eval_shell(directive["while"])
        return rc == 0

    return False


def _prompt_single_input(inp: dict) -> Any:  # noqa: C901
    desc = inp.get("description") or inp["name"]
    type_str = inp.get("type", "string")
    prompt_text = f"Digite o valor para [bold cyan]{desc}[/]"

    while True:
        val_raw = typer.prompt(prompt_text)
        if type_str == "float":
            try:
                val = float(val_raw)
            except ValueError:
                err_console.print(f"[red]Erro: formato inválido. Esperado {type_str}.[/]")
                continue
            if "min" in inp and val < float(inp["min"]):
                err_console.print(f"[red]Erro: valor mínimo é {inp['min']}[/]")
                continue
            if "max" in inp and val > float(inp["max"]):
                err_console.print(f"[red]Erro: valor máximo é {inp['max']}[/]")
                continue
            return val
        if type_str == "int":
            try:
                val = int(val_raw)
            except ValueError:
                err_console.print(f"[red]Erro: formato inválido. Esperado {type_str}.[/]")
                continue
            if "min" in inp and val < int(inp["min"]):
                err_console.print(f"[red]Erro: valor mínimo é {inp['min']}[/]")
                continue
            if "max" in inp and val > int(inp["max"]):
                err_console.print(f"[red]Erro: valor máximo é {inp['max']}[/]")
                continue
            return val

        val = str(val_raw)
        if "min_words" in inp:
            wc = len(val.strip().split())
            if wc < int(inp["min_words"]):
                err_console.print(f"[red]Erro: mínimo de {inp['min_words']} palavras (recebido: {wc})[/]")
                continue
        return val


def _prompt_and_validate_inputs(inputs_def: list[dict]) -> dict[str, Any]:
    resolved = {}
    for inp in inputs_def:
        name = inp.get("name")
        if not name:
            continue
        resolved[name] = _prompt_single_input(inp)
    return resolved


def _eval_shell(cmd: str) -> tuple[int, str, str]:
    workspace = os.environ.get("WORKSPACE") or str(Path.cwd())
    if os.name == "nt":
        # Handle 'test -f <file>'
        m_f = re.match(r"^test -f\s+(.+)$", cmd.strip())
        if m_f:
            filename = m_f.group(1).strip("\"'")
            cmd = f'if exist "{filename}" (exit 0) else (exit 1)'

        # Handle 'test ! -f <file>'
        m_nf = re.match(r"^test !\s+-f\s+(.+)$", cmd.strip())
        if m_nf:
            filename = m_nf.group(1).strip("\"'")
            cmd = f'if not exist "{filename}" (exit 0) else (exit 1)'

    proc = subprocess.run(  # noqa: S602  user-authored routine checks; shell=True is the point
        cmd,
        shell=True,
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


def _advance_or_loop_parent(parent: dict) -> None:
    """Called after a sub-run ends successfully. Re-evaluates the
    parent's current loop step `while:` and either prints loop-again
    guidance or auto-advances the parent and prints its next step."""
    parent_spec = _find_spec(parent["routine"])
    cur = parent_spec.step(parent["step"])
    directive = cur["directive"] or {}
    has_cond = any(k in directive for k in ("while", "while_exists", "while_not_exists", "while_json"))
    keep_looping = False
    if has_cond:
        keep_looping = _eval_directive_condition(directive)
    if keep_looping:
        # Persist a `loop_iter` event so the JSONL has an explicit
        # record of every loop iteration (not just the child runs). The
        # parent's `step` doesn't change, so replaying these events is
        # a no-op for state — they're audit metadata.
        _append({"action": "loop_iter", "run_id": parent["run_id"], "step": parent["step"]})
        console.print(
            f"[bold yellow]Loop again[/] for parent [yellow]{parent['run_id']}[/]: "
            f"[green]canivete routine init {directive['call']} --parent {parent['run_id']}[/]"
        )
        return
    if parent["step"] >= len(parent_spec.steps):
        console.print(
            f"[bold green]Parent {parent['run_id']} finished loop on its final step.[/] "
            f"Call [green]canivete routine end --run {parent['run_id']}[/] to close it."
        )
        return
    new_step = parent["step"] + 1
    _append({"action": "step", "run_id": parent["run_id"], "step": new_step})
    parent["step"] = new_step
    console.print(f"[bold green]Auto-advanced parent {parent['run_id']}.[/]")
    console.print()
    _render_step(parent_spec, parent_spec.step(new_step), parent["run_id"])


# ─── Commands ────────────────────────────────────────────────────────


@app.command("list", help="List routines on disk, or active runs with --active.")
def cmd_list(
    active: bool = typer.Option(False, "--active", help="Show active runs instead of specs."),
) -> None:
    if active:
        runs = _active_runs(_replay())
        if not runs:
            console.print("[dim](no active runs)[/]")
            raise typer.Exit(0)
        table = Table(show_header=True, header_style="bold cyan", border_style="dim")
        table.add_column("RUN", style="yellow", no_wrap=True)
        table.add_column("ROUTINE", style="cyan")
        table.add_column("STEP", style="green", no_wrap=True)
        table.add_column("PARENT", style="dim")
        for r in sorted(runs.values(), key=lambda x: x["run_id"]):
            table.add_row(r["run_id"], r["routine"], str(r["step"]), r["parent_run_id"] or "-")
        console.print(table)
        return
    d = _routines_dir()
    if not d.exists():
        console.print(f"[dim](no routines dir at {d})[/]")
        raise typer.Exit(0)
    specs = sorted(d.glob("*.md"))
    if not specs:
        console.print(f"[dim](no routines in {d})[/]")
        raise typer.Exit(0)
    table = Table(show_header=True, header_style="bold cyan", border_style="dim")
    table.add_column("NAME", style="cyan", no_wrap=True)
    table.add_column("STEPS", style="green", no_wrap=True)
    table.add_column("DESCRIPTION")
    for p in specs:
        try:
            s = _parse_spec(p)
            table.add_row(s.name, str(len(s.steps)), s.description)
        except typer.BadParameter as e:  # noqa: PERF203  per-file recovery, list stays best-effort
            table.add_row(p.stem, "?", f"[red]parse error: {e}[/]")
    console.print(table)


def _show_step(step: dict) -> None:  # noqa: C901
    tag = ""
    if step["directive"]:
        if "call" in step["directive"]:
            tag = " [yellow](loop)[/]"
        elif "run" in step["directive"]:
            tag = " [green](active)[/]"
    console.print(f"[bold]Step {step['index']}:[/] {step['title']}{tag}")
    if step["directive"]:
        d = step["directive"]
        if "call" in d:
            console.print(f"  [dim]→ call:[/] {d['call']}")
        if "run" in d:
            console.print(f"  [dim]→ run:[/] {d['run']}")
        for k in ("while", "while_exists", "while_not_exists", "while_json"):
            if k in d:
                console.print(f"  [dim]→ {k}:[/] {d[k]}")
        if "inputs" in d:
            console.print("  [dim]→ inputs:[/]")
            for inp in d["inputs"]:
                desc = inp.get("description") or inp["name"]
                type_str = inp.get("type", "string")
                console.print(f"    • {inp['name']} ({type_str}) — {desc}")
    if step["body"]:
        for line in step["body"].splitlines():
            console.print(f"  {line}")
    console.print()


@app.command("show", help="Pretty-print a routine spec without starting it.")
def cmd_show(name: str = typer.Argument(..., help="Routine name (stem of .md file).")) -> None:
    spec = _find_spec(name)
    console.print(f"[bold cyan]{spec.name}[/] — [dim]{spec.path}[/]")
    if spec.description:
        console.print(spec.description)
    console.print()
    for step in spec.steps:
        _show_step(step)
    if spec.checks:
        console.print("[bold]End checks:[/]")
        for c in spec.checks:
            console.print(f"  • [magenta]{c.get('shell', '')}[/]  — {c.get('message', '')}")


@app.command("init", help="Start a new run of a routine.")
def cmd_init(
    name: str = typer.Argument(..., help="Routine name."),
    parent: str | None = typer.Option(
        None, "--parent", help="Parent run id (for sub-routine loop steps)."
    ),
) -> None:
    spec = _find_spec(name)
    runs = _replay()
    if parent:
        if not _RUN_ID_RE.match(parent):
            err_console.print(f"[red]Invalid --parent run id:[/] {parent!r} (expected r_<hex>).")
            raise typer.Exit(1)
        if parent not in runs:
            err_console.print(f"[red]Unknown --parent run id:[/] {parent}")
            raise typer.Exit(1)
        if runs[parent]["closed"]:
            err_console.print(f"[red]Parent run {parent} is closed.[/]")
            raise typer.Exit(1)
        # The parent must be sitting on a loop step whose `call:` names
        # this child routine. Otherwise `init --parent <X>` is a misuse
        # and the auto-advance/loop-eval logic in `end` would do nothing
        # sensible when the child closes.
        parent_spec = _find_spec(runs[parent]["routine"])
        parent_step = parent_spec.step(runs[parent]["step"])
        directive = parent_step["directive"] or {}
        if directive.get("call") != spec.name:
            err_console.print(
                f"[red]Parent {parent} ({runs[parent]['routine']}) "
                f"step {runs[parent]['step']} does not call {spec.name!r}.[/]"
            )
            raise typer.Exit(1)
    rid = "r_" + uuid.uuid4().hex[:8]
    _append(
        {
            "action": "start",
            "run_id": rid,
            "routine": spec.name,
            "parent_run_id": parent,
        }
    )
    console.print(f"[green]✓[/] started [yellow]{rid}[/] → [cyan]{spec.name}[/]")
    console.print()
    _render_step(spec, spec.step(1), rid)


def _execute_run_directive(state: dict, spec: RoutineSpec, cur: dict) -> None:
    d = cur["directive"]
    inputs = _prompt_and_validate_inputs(d.get("inputs", []))
    cmd_template = d["run"]
    formatted_cmd = cmd_template
    for k, v in inputs.items():
        formatted_cmd = formatted_cmd.replace(f"<{k}>", str(v)).replace(f"{{{k}}}", str(v))
    console.print(f"[bold yellow]Executing command:[/] {formatted_cmd}")
    rc, out, err = _eval_shell(formatted_cmd)
    if out:
        console.print(out)
    if err:
        err_console.print(err)
    if rc != 0:
        err_console.print(f"[red]Command failed with exit code {rc}[/]")
        raise typer.Exit(rc)
    console.print("[green]✓ Command executed successfully.[/]")

    if state["step"] >= len(spec.steps):
        console.print()
        console.print(
            f"[bold green]✓ Active step command executed successfully on the final step.[/]\n"
            f"[dim]Final step. When done, run:[/] [green]canivete routine end --run {state['run_id']}[/]"
        )
        return
    new_step = state["step"] + 1
    _append({"action": "step", "run_id": state["run_id"], "step": new_step})
    _render_step(spec, spec.step(new_step), state["run_id"])


@app.command("next", help="Advance the active run to its next step.")
def cmd_next(
    run: str | None = typer.Option(None, "--run", help="Run id (omit if only one active)."),
    skip_loop: bool = typer.Option(
        False,
        "--skip-loop",
        help="Allow advancing past a loop step whose while: is still satisfied.",
    ),
) -> None:
    runs = _replay()
    state = _pick_run(run, runs)
    spec = _find_spec(state["routine"])
    cur = spec.step(state["step"])

    if cur["directive"] and "run" in cur["directive"]:
        _execute_run_directive(state, spec, cur)
        return

    # Guard: if the current step is a loop directive, refuse to advance.
    if cur["directive"] and "call" in cur["directive"] and not skip_loop:
        has_cond = any(k in cur["directive"] for k in ("while", "while_exists", "while_not_exists", "while_json"))
        if has_cond:
            keep_looping = _eval_directive_condition(cur["directive"])
            if keep_looping:
                cond_name = next(k for k in ("while", "while_exists", "while_not_exists", "while_json") if k in cur["directive"])
                cond_val = cur["directive"][cond_name]
                err_console.print(
                    f"[red]Step {cur['index']} is a loop calling "
                    f"{cur['directive']['call']!r} and its loop condition ({cond_name}: {cond_val}) is still true.[/]\n"
                    f"Run [green]canivete routine init {cur['directive']['call']} "
                    f"--parent {state['run_id']}[/] or pass --skip-loop."
                )
                raise typer.Exit(1)
        else:
            err_console.print(
                f"[red]Step {cur['index']} is a one-shot sub-routine call. "
                f"Run[/] [green]canivete routine init {cur['directive']['call']} "
                f"--parent {state['run_id']}[/] [red]first, or pass --skip-loop.[/]"
            )
            raise typer.Exit(1)

    if state["step"] >= len(spec.steps):
        err_console.print(
            f"[red]Already on final step ({state['step']}/{len(spec.steps)}).[/] "
            f"Call [green]canivete routine end --run {state['run_id']}[/]."
        )
        raise typer.Exit(1)
    new_step = state["step"] + 1
    _append({"action": "step", "run_id": state["run_id"], "step": new_step})
    _render_step(spec, spec.step(new_step), state["run_id"])


@app.command("current", help="Re-print the active run's current step body without advancing.")
def cmd_current(
    run: str | None = typer.Option(None, "--run"),
) -> None:
    runs = _replay()
    state = _pick_run(run, runs)
    spec = _find_spec(state["routine"])
    _render_step(spec, spec.step(state["step"]), state["run_id"])


@app.command("goto", help="Jump the active run to a specific step (e.g. for loops).")
def cmd_goto(
    step: int = typer.Argument(..., help="Step number to jump to (1-indexed)."),
    run: str | None = typer.Option(None, "--run"),
) -> None:
    runs = _replay()
    state = _pick_run(run, runs)
    spec = _find_spec(state["routine"])
    if step < 1 or step > len(spec.steps):
        err_console.print(f"[red]step {step} out of range (1..{len(spec.steps)}).[/]")
        raise typer.Exit(1)
    _append({"action": "goto", "run_id": state["run_id"], "step": step})
    _render_step(spec, spec.step(step), state["run_id"])


@app.command("status", help="Show active runs (or a single run with --run).")
def cmd_status(
    run: str | None = typer.Option(None, "--run"),
) -> None:
    runs = _replay()
    if run:
        if run not in runs:
            err_console.print(f"[red]Unknown run id:[/] {run}")
            raise typer.Exit(1)
        r = runs[run]
        state = "closed" if r["closed"] else "active"
        console.print(
            f"[yellow]{r['run_id']}[/] [cyan]{r['routine']}[/] "
            f"step={r['step']} state={state} parent={r['parent_run_id'] or '-'}"
        )
        return
    active = _active_runs(runs)
    if not active:
        console.print("[dim](no active runs)[/]")
        return
    for r in sorted(active.values(), key=lambda x: x["run_id"]):
        console.print(
            f"[yellow]{r['run_id']}[/] [cyan]{r['routine']}[/] "
            f"step={r['step']} parent={r['parent_run_id'] or '-'}"
        )


@app.command("end", help="Close the run after verifying its declared checks.")
def cmd_end(
    run: str | None = typer.Option(None, "--run"),
    force: bool = typer.Option(
        False,
        "--force",
        help="Close even if not on the final step (skips the step-completeness guard).",
    ),
) -> None:
    runs = _replay()
    state = _pick_run(run, runs)
    spec = _find_spec(state["routine"])
    # State-machine guarantee: a run is "done" only after the final step.
    # Without this guard `routine init demo && routine end` would close
    # the run after step 1 if checks happen to pass (or trivially if
    # there are no checks). --force is escape hatch for early termination
    # when the agent legitimately decides the goal is already met.
    if not force and state["step"] < len(spec.steps):
        err_console.print(
            f"[red]Refusing to end {state['run_id']} at step "
            f"{state['step']}/{len(spec.steps)}.[/] "
            f"Advance to the final step, or pass --force."
        )
        raise typer.Exit(1)
    failures: list[tuple[dict, int, str]] = []
    for c in spec.checks:
        shell = c.get("shell")
        if not shell:
            continue
        rc, _out, errout = _eval_shell(shell)
        if rc != 0:
            failures.append((c, rc, errout.strip()))
    if failures:
        err_console.print(
            f"[red]End refused for {state['run_id']} ({spec.name}): "
            f"{len(failures)} check(s) failed.[/]"
        )
        for c, rc, errout in failures:
            err_console.print(
                f"  [red]✗[/] [magenta]{c.get('shell')}[/] (exit {rc}) — {c.get('message', '')}"
            )
            if errout:
                err_console.print(f"    [dim]{errout}[/]")
        raise typer.Exit(1)
    _append({"action": "end", "run_id": state["run_id"]})
    console.print(f"[green]✓[/] closed [yellow]{state['run_id']}[/] ({spec.name})")
    parent_id = state["parent_run_id"]
    if parent_id and parent_id in runs and not runs[parent_id]["closed"]:
        # Refresh parent state after append (closing event doesn't affect parent).
        parent = _replay()[parent_id]
        console.print()
        _advance_or_loop_parent(parent)


@app.command("abort", help="Abort a run (or all runs with --all).")
def cmd_abort(
    run: str | None = typer.Option(None, "--run"),
    all_: bool = typer.Option(False, "--all", help="Abort every active run."),
) -> None:
    runs = _replay()
    if all_:
        for rid in list(_active_runs(runs)):
            _append({"action": "abort", "run_id": rid})
            console.print(f"[yellow]✗[/] aborted [yellow]{rid}[/]")
        return
    state = _pick_run(run, runs)
    _append({"action": "abort", "run_id": state["run_id"]})
    console.print(f"[yellow]✗[/] aborted [yellow]{state['run_id']}[/]")
