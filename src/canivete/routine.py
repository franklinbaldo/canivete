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

import json
import os
import re
import subprocess
import uuid
from pathlib import Path

import typer
import yaml
from rich.table import Table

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


class RoutineSpec:
    """Parsed routine definition. Steps are 1-indexed."""

    def __init__(self, name: str, path: Path, meta: dict, steps: list[dict]) -> None:
        self.name = name
        self.path = path
        self.description: str = meta.get("description", "") or ""
        self.checks: list[dict] = meta.get("checks") or []
        self.steps = steps  # each: {"index": int, "title": str, "body": str, "directive": dict|None}

    def step(self, index: int) -> dict:
        if index < 1 or index > len(self.steps):
            raise IndexError(f"routine {self.name!r} has no step {index} (1..{len(self.steps)})")
        return self.steps[index - 1]


def _parse_spec(path: Path) -> RoutineSpec:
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
    name = meta.get("name") or path.stem

    body = text[m.end() :]
    headings = list(_STEP_HEADING_RE.finditer(body))
    if not headings:
        raise typer.BadParameter(f"{path}: no '## Step N: title' headings found")

    steps: list[dict] = []
    for i, h in enumerate(headings):
        start = h.end()
        end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
        chunk = body[start:end].strip("\n")
        directive: dict | None = None
        dm = _DIRECTIVE_RE.search(chunk)
        if dm:
            try:
                directive = yaml.safe_load(dm.group(1)) or {}
            except yaml.YAMLError as e:
                raise typer.BadParameter(f"{path} step {h.group(1)}: invalid directive: {e}") from e
            if not isinstance(directive, dict) or "call" not in directive:
                raise typer.BadParameter(
                    f"{path} step {h.group(1)}: routine directive must have 'call:'"
                )
            chunk = (chunk[: dm.start()] + chunk[dm.end() :]).strip("\n")
        steps.append(
            {
                "index": int(h.group(1)),
                "title": h.group(2),
                "body": chunk,
                "directive": directive,
            }
        )
    return RoutineSpec(name=name, path=path, meta=meta, steps=steps)


def _find_spec(name: str) -> RoutineSpec:
    path = _routines_dir() / f"{name}.md"
    if not path.exists():
        err_console.print(f"[red]No such routine:[/] {name} (looked in {path.parent})")
        raise typer.Exit(1)
    return _parse_spec(path)


# ─── Storage / replay ────────────────────────────────────────────────


def _log_path() -> Path:
    return _default_routine_log()


def _append(event: dict) -> None:
    p = _log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def _replay() -> dict[str, dict]:
    """Replay the JSONL log → {run_id: state}. State per run:
    ``{routine, run_id, parent_run_id, step, closed, closed_reason}``."""
    runs: dict[str, dict] = {}
    p = _log_path()
    if not p.exists():
        return runs
    for line in p.read_text().splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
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
            }
        elif rid in runs and not runs[rid]["closed"]:
            if action == "step":
                runs[rid]["step"] = ev["step"]
            elif action == "goto":
                runs[rid]["step"] = ev["step"]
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


def _render_step(spec: RoutineSpec, step: dict, run_id: str) -> None:
    """Print a step's body to stdout for the agent to read."""
    console.print(f"[bold cyan]{spec.name}[/]  ([yellow]{run_id}[/])  "
                  f"[dim]step {step['index']}/{len(spec.steps)} — {step['title']}[/]")
    console.print()
    if step["directive"]:
        d = step["directive"]
        call = d["call"]
        while_cond = d.get("while")
        console.print(
            f"[bold yellow]Loop step:[/] this step calls sub-routine "
            f"[cyan]{call}[/]"
            + (f" while [magenta]{while_cond}[/] (shell exit 0)" if while_cond else " once")
        )
        if step["body"]:
            console.print()
            console.print(step["body"])
        console.print()
        console.print(
            f"[dim]Next:[/] [green]canivete routine init {call} --parent {run_id}[/]"
        )
    else:
        if step["body"]:
            console.print(step["body"])
        if step["index"] >= len(spec.steps):
            console.print()
            console.print(
                f"[dim]Final step. When done, run:[/] "
                f"[green]canivete routine end --run {run_id}[/]"
            )
        else:
            console.print()
            console.print(
                f"[dim]Next:[/] [green]canivete routine next --run {run_id}[/]"
            )


def _eval_shell(cmd: str) -> tuple[int, str, str]:
    workspace = os.environ.get("WORKSPACE") or os.getcwd()
    proc = subprocess.run(
        cmd, shell=True, cwd=workspace, capture_output=True, text=True, check=False
    )
    return proc.returncode, proc.stdout, proc.stderr


def _advance_or_loop_parent(parent: dict) -> None:
    """Called after a sub-run ends successfully. Re-evaluates the
    parent's current loop step `while:` and either prints loop-again
    guidance or auto-advances the parent and prints its next step."""
    parent_spec = _find_spec(parent["routine"])
    cur = parent_spec.step(parent["step"])
    directive = cur["directive"] or {}
    while_cond = directive.get("while")
    keep_looping = False
    if while_cond:
        rc, _, _ = _eval_shell(while_cond)
        keep_looping = rc == 0
    if keep_looping:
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
            table.add_row(
                r["run_id"], r["routine"], str(r["step"]), r["parent_run_id"] or "-"
            )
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
        except typer.BadParameter as e:
            table.add_row(p.stem, "?", f"[red]parse error: {e}[/]")
    console.print(table)


@app.command("show", help="Pretty-print a routine spec without starting it.")
def cmd_show(name: str = typer.Argument(..., help="Routine name (stem of .md file).")) -> None:
    spec = _find_spec(name)
    console.print(f"[bold cyan]{spec.name}[/] — [dim]{spec.path}[/]")
    if spec.description:
        console.print(spec.description)
    console.print()
    for step in spec.steps:
        tag = " [yellow](loop)[/]" if step["directive"] else ""
        console.print(f"[bold]Step {step['index']}:[/] {step['title']}{tag}")
        if step["directive"]:
            console.print(f"  [dim]→ call:[/] {step['directive']['call']}")
            if step["directive"].get("while"):
                console.print(f"  [dim]→ while:[/] {step['directive']['while']}")
        if step["body"]:
            for line in step["body"].splitlines():
                console.print(f"  {line}")
        console.print()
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
        if parent not in runs:
            err_console.print(f"[red]Unknown --parent run id:[/] {parent}")
            raise typer.Exit(1)
        if runs[parent]["closed"]:
            err_console.print(f"[red]Parent run {parent} is closed.[/]")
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


@app.command("next", help="Advance the active run to its next step.")
def cmd_next(
    run: str | None = typer.Option(None, "--run", help="Run id (omit if only one active)."),
) -> None:
    runs = _replay()
    state = _pick_run(run, runs)
    spec = _find_spec(state["routine"])
    if state["step"] >= len(spec.steps):
        err_console.print(
            f"[red]Already on final step ({state['step']}/{len(spec.steps)}).[/] "
            f"Call [green]canivete routine end --run {state['run_id']}[/]."
        )
        raise typer.Exit(1)
    new_step = state["step"] + 1
    _append({"action": "step", "run_id": state["run_id"], "step": new_step})
    _render_step(spec, spec.step(new_step), state["run_id"])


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
) -> None:
    runs = _replay()
    state = _pick_run(run, runs)
    spec = _find_spec(state["routine"])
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
                f"  [red]✗[/] [magenta]{c.get('shell')}[/] "
                f"(exit {rc}) — {c.get('message', '')}"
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
