#!/usr/bin/env python3
"""Fan one Neo task out into concurrent, gated sub-lanes.

One parent task spawns N lanes. Each lane is its own task (a thread of
record), its own selfmod worktree (never shared — a shared tree is how two
workers clobber each other), and its own headless worker running on the org
API key. A per-minute cron tick supervises the fleet: cron's cgroup survives
the sessions-unit restarts that promotions trigger, which is the whole reason
this is cron and not nohup (first proven on an earlier task).

Guard rails, all enforced here rather than in the brief:
  * lanes never share a worktree (fan_out refuses a duplicate cwd);
  * the parent caps concurrency (tick launches only while alive < cap);
  * a lane whose gate fails twice is BLOCKED: it reports to the parent
    thread and stops (the `gate` subcommand is the counter's choke point);
  * a worker that keeps dying without finishing is BLOCKED after
    MAX_ATTEMPTS relaunches, same as the hand-rolled keepalive did.

CLI:
  fan_out  --swarm-dir D --parent N --owner EMAIL --cap K \
           --lane name=brieffile [--lane ...] [--status-feed PATH]
  tick     D            # the crontab line; idempotent, self-removing
  gate     LANE_DIR --branch B    # run neo_promote --check for the lane

fan_out and gate open the store directly, so from inside a turn run them
with `env -u NEO_TURN_TOKEN` (same rule as pytest); the cron tick has no
token to begin with.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path



sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # neo.core.paths
from neo.core import paths  # noqa: E402  (stdlib-only)

REPO = paths.home()
MAX_ATTEMPTS = 4
GATE_FAIL_LIMIT = 2
CRON_TAG = "# echo-swarm:"
# The tasks.task_kind column carries a CHECK over a closed set that does not
# include 'swarm_lane'; any value outside it makes fan_out's INSERT fail on a
# live DB. 'unknown' is the schema's deliberate permissive catch-all.
LANE_TASK_KIND = "unknown"


# --------------------------------------------------------------------------
# small file helpers — every piece of lane state is one file, one fact

def _read(p: Path, default: str = "") -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return default


def _read_int(p: Path) -> int:
    try:
        return int(_read(p) or 0)
    except ValueError:
        return 0


def _config(swarm_dir: Path) -> dict:
    return json.loads((swarm_dir / "config.json").read_text())


def _lanes(swarm_dir: Path) -> list[Path]:
    root = swarm_dir / "lanes"
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


def _alive(pid: str) -> bool:
    # /proc, never ps: ps returned None inside the async app 9x in 40min.
    return bool(pid) and os.path.exists(f"/proc/{pid}")


def _open_store():
    """The swarm supervisor's store. Explicitly unscoped: the cron tick runs
    under no principal and reads/writes lane subtasks belonging to whichever
    owner launched the swarm, so it declares itself a system context rather
    than pretending to be a tenant."""
    if str(REPO) not in sys.path:  # neo.* lives at the repo root
        sys.path.insert(0, str(REPO))
    from neo.core.storage import Store, default_state_db  # noqa: PLC0415

    return Store.system(Path(default_state_db()), reason="swarm lane supervisor")


# --------------------------------------------------------------------------
# defaults for the injectable edges

def _default_cut_worktree(name: str) -> str:
    out = subprocess.run(
        ["bash", str(REPO / "tools" / "selfmod_worktree.sh"), name],
        capture_output=True, text=True, cwd=str(REPO),
    )
    if out.returncode != 0:
        raise RuntimeError(f"selfmod_worktree.sh {name} failed: {out.stderr.strip()}")
    return out.stdout.splitlines()[0].strip()


def _cron_line(swarm_dir: Path) -> str:
    log = swarm_dir / "keepalive.log"
    return (
        f"* * * * * cd {REPO} && /usr/bin/env python3 tools/swarm_lanes.py "
        f"tick {swarm_dir} >> {log} 2>&1 {CRON_TAG}{swarm_dir}"
    )


def _default_install_cron(swarm_dir: Path) -> None:
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    lines = cur.stdout.splitlines() if cur.returncode == 0 else []
    if any(f"{CRON_TAG}{swarm_dir}" in ln for ln in lines):
        return
    lines.append(_cron_line(swarm_dir))
    subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", text=True, check=True)


def _default_remove_cron(swarm_dir: Path) -> None:
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if cur.returncode != 0:
        return
    kept = [ln for ln in cur.stdout.splitlines() if f"{CRON_TAG}{swarm_dir}" not in ln]
    subprocess.run(["crontab", "-"], input="\n".join(kept) + "\n", text=True, check=True)


def _default_launch(lane_dir: Path, cfg: dict) -> int:
    """Start one headless worker; return its pid. Detached + niced so a
    swarm never starves prod — the CPU-cap discipline from an earlier task."""
    cwd = _read(lane_dir / "cwd")
    # A lane is a Claude with a shell. Started here it would have the service's
    # account and with it every key, so it only starts where the administrator
    # accepted one shared account. Elsewhere: `neo detach`, which keeps the account
    # of the turn that asks.
    from neo.core import turn_user  # noqa: PLC0415
    if turn_user.enabled() and not turn_user.shared_account_accepted():
        with open(lane_dir / "run.log", "a") as f:
            f.write("=== REFUSED: a lane would run under Neo's own account. Start it from "
                    "the task with `neo detach launch <name> -- <command>` instead\n")
        return 0
    prompt = (
        f"Read {lane_dir}/BRIEF.md and execute it completely. Maintain "
        f"PROGRESS.md at your worktree root; if it exists a previous attempt "
        f"was killed mid-run — read it and git log/status first, then "
        f"CONTINUE, never redo finished work. Gate your branch ONLY via "
        f"`python3 {REPO}/tools/swarm_lanes.py gate {lane_dir} --branch "
        f"<your branch>` (it posts the approval card to the parent task and "
        f"enforces the two-strikes rule). When the gate passes, write "
        f"{lane_dir}/DONE with one line saying branch + sha + verdict."
    )
    # THE ROUTER picks the credential: the requester's seat
    # first, the org key only when it is parked, seat_only honoured -- the
    # same decision a turn gets. WHO is read from the parent task's row in
    # the service store (_lane_requester), never from config.json, which any
    # process that can write the swarm dir could edit. A refused decision is
    # not started on the box login file; it is a failed attempt in run.log.
    from neo.core import spawn_options as so  # noqa: PLC0415
    from neo.core.paths import service_home  # noqa: PLC0415
    try:
        store = _open_store()
    except Exception:  # noqa: BLE001 — no store: the router refuses below
        store = None
    guards = so.guard_settings()     # raises before an attempt is opened
    d = so.auth_env(dict(os.environ, HOME=service_home()),
                    _lane_requester(store, cfg), store)
    if not d.authorized:
        with open(lane_dir / "run.log", "a") as f:
            f.write(f"=== REFUSED: no authorized Claude credential ({d.reason})"
                    " -- never the login file\n")
        return 0
    env, meter = d
    env = {k: v for k, v in env.items() if k not in so.HOOKLESS_ENV}
    (lane_dir / "attempt_id").write_text(d.attempt_id + "\n")
    (lane_dir / "meter").write_text(meter + "\n")
    try:
        (lane_dir / "log_offset").write_text(
            str((lane_dir / "run.log").stat().st_size) + "\n")
    except OSError:
        (lane_dir / "log_offset").write_text("0\n")
    log = open(lane_dir / "run.log", "ab")
    proc = subprocess.Popen(
        ["nice", "-n", "19", "ionice", "-c3", "claude", "-p", prompt,
         "--model", cfg.get("model", "opus"), "--dangerously-skip-permissions",
         # json: the final result event carries cost + usage for the ledger
         "--output-format", "json", "--strict-mcp-config", "--settings", guards],
        cwd=cwd, env=env, stdout=log, stderr=log,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    return proc.pid


# --------------------------------------------------------------------------
# parent-thread reporting

def _settle(lane_dir: Path, store, cfg: dict) -> None:
    """A lane worker that has exited: its cost on THE ledger and its meter on
    THE seat log (spawn_options.settle_cli_run, the helper turns share). A
    rate-limited seat is parked there, so the relaunch's auth_env takes the
    org key. Once per pid; a lane without a meter file was never ours."""
    pid, meter = _read(lane_dir / "pid"), _read(lane_dir / "meter")
    if not pid or not meter or _alive(pid) or _read(lane_dir / "settled_pid") == pid:
        return
    try:
        with open(lane_dir / "run.log", "rb") as f:
            f.seek(_read_int(lane_dir / "log_offset"))
            out = f.read().decode("utf-8", "replace")
    except OSError:
        out = ""
    from neo.core import spawn_options as so  # noqa: PLC0415
    # SETTLE, THEN MARK SETTLED: a tick that dies between the two settles
    # again next pass, and the launch's attempt id makes that a no-op.
    done = so.settle_cli_run(store, requester=_lane_requester(store, cfg),
                             meter=meter, output=out, failed=None,
                             task_number=cfg.get("parent_task"),
                             source="swarm_lane",
                             attempt_id=_read(lane_dir / "attempt_id") or None)
    if not done.committed:
        # Ledger row not stored (store down, write failed): NOT settled —
        # the next tick retries under the same attempt id (no double row).
        return
    (lane_dir / "settled_pid").write_text(pid + "\n")


def _lane_requester(store, cfg: dict) -> str | None:
    """WHO a lane works for, from a verified source: the parent task's row in
    the service store (its newest human author, else its owner — the same
    resolution a turn on that task gets). None (no store, no task) makes the
    router refuse: an unknown principal never bills the org."""
    try:
        if store is None:
            return None
        task = store.get_task(int(cfg["parent_task"]))
        if not task:
            return None
        from neo.core.workspace_guard import turn_requester  # noqa: PLC0415
        who = turn_requester(store, dict(task)) or task.get("owner_email")
        return (who or "").strip().lower() or None
    except Exception:  # noqa: BLE001
        return None


def _post_parent(store, cfg: dict, body: str) -> None:
    store.append_vulcan_message(
        task_number=int(cfg["parent_task"]), author="swarm", source="swarm",
        body=body, kind="message", now=int(time.time()),
    )


def _block(lane_dir: Path, reason: str, store, cfg: dict) -> None:
    """Stop a lane for good and tell the parent thread why. Idempotent:
    DONE existing means the report already went out."""
    done = lane_dir / "DONE"
    if done.exists():
        return
    done.write_text(f"BLOCKED: {reason}\n")
    _post_parent(store, cfg, f"Swarm lane `{lane_dir.name}` stopped: {reason}.")


# --------------------------------------------------------------------------
# fan_out

def fan_out(
    swarm_dir: Path,
    parent_task: int,
    owner: str,
    lanes: list[dict],
    cap: int,
    *,
    status_feed: str | None = None,
    model: str = "opus",
    store=None,
    cut_worktree=_default_cut_worktree,
    install_cron=_default_install_cron,
) -> dict:
    """Create the lane layout, one sub-task and one worktree per lane, and
    install the cron keepalive. Returns {lane: {cwd, subtask}}."""
    if cap < 1:
        raise ValueError("cap must be >= 1")
    names = [l["name"] for l in lanes]
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate lane names: {names}")
    store = store or _open_store()
    swarm_dir.mkdir(parents=True, exist_ok=True)
    created: dict[str, dict] = {}
    seen_cwds: set[str] = set()
    for lane in lanes:
        name, brief = lane["name"], lane["brief"]
        lane_dir = swarm_dir / "lanes" / name
        if lane_dir.exists():
            raise ValueError(f"lane dir already exists: {lane_dir}")
        cwd = cut_worktree(name)
        # Never share a worktree: two workers in one tree clobber each other.
        if cwd in seen_cwds or any(
            _read(d / "cwd") == cwd for d in _lanes(swarm_dir)
        ):
            raise ValueError(f"worktree {cwd} is already owned by another lane")
        seen_cwds.add(cwd)
        subtask, _ = store.get_or_create_task(
            thread_ts=f"swarm-{parent_task}-{name}-{uuid.uuid4().hex[:8]}",
            session_uuid=f"swarm-{uuid.uuid4().hex}",
            conversation_id=f"swarm-{parent_task}",
            local_task_id=name,
            user_message=brief.splitlines()[0][:200] if brief else name,
            now=int(time.time()),
            task_kind=LANE_TASK_KIND,
            owner_email=owner,
        )
        lane_dir.mkdir(parents=True)
        (lane_dir / "BRIEF.md").write_text(brief)
        (lane_dir / "cwd").write_text(cwd + "\n")
        (lane_dir / "subtask").write_text(str(subtask) + "\n")
        created[name] = {"cwd": cwd, "subtask": subtask}
    cfg = {
        "parent_task": parent_task, "owner": owner, "cap": cap,
        "model": model, "status_feed": status_feed,
    }
    (swarm_dir / "config.json").write_text(json.dumps(cfg, indent=1))
    install_cron(swarm_dir)
    _post_parent(
        store, cfg,
        f"Swarm fanned out: {len(created)} lane(s) "
        f"({', '.join(sorted(created))}), concurrency cap {cap}. "
        f"Each lane gates its own branch; cards land in this thread.",
    )
    return created


# --------------------------------------------------------------------------
# tick

def _lane_state(lane_dir: Path) -> str:
    if (lane_dir / "DONE").exists():
        head = _read(lane_dir / "DONE").splitlines()
        return "failed" if head and head[0].startswith("BLOCKED") else "done"
    if _alive(_read(lane_dir / "pid")):
        return "running"
    return "paused" if _read_int(lane_dir / "attempts") else "queued"


def _write_status_feed(swarm_dir: Path, cfg: dict) -> None:
    path = cfg.get("status_feed")
    if not path:
        return
    stages = []
    for d in _lanes(swarm_dir):
        st = _lane_state(d)
        note = _read(d / "DONE").splitlines()[0][:140] if st in ("done", "failed") \
            else f"attempt {_read_int(d / 'attempts')}"
        stages.append({"key": d.name, "label": d.name, "state": st,
                       "done": 1 if st == "done" else 0, "total": 1, "note": note})
    ndone = sum(1 for s in stages if s["state"] in ("done", "failed"))
    feed = {
        "updated": int(time.time()),
        "done": ndone == len(stages),
        "headline": f"Swarm: {ndone}/{len(stages)} lanes finished.",
        "stats": [{"label": "Lanes", "value": f"{ndone}/{len(stages)}"}],
        "stages": stages,
    }
    tmp = Path(path).with_suffix(".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(feed, indent=1))
    os.replace(tmp, path)


def tick(
    swarm_dir: Path,
    *,
    store=None,
    launch=_default_launch,
    remove_cron=_default_remove_cron,
) -> dict:
    """One supervision pass. Launch queued lanes up to the cap, block lanes
    that exhausted their attempts or their gate strikes, keep the status
    feed fresh, and when everything is finished remove the cron line and
    post the summary. Returns {lane: state} for observability."""
    cfg = _config(swarm_dir)
    store = store or _open_store()
    cap = int(cfg["cap"])
    lanes = _lanes(swarm_dir)

    # Pass 0: settle every exited worker's spend + meter (even a DONE one).
    for d in lanes:
        _settle(d, store, cfg)

    # Pass 1: enforce the stop rules before counting capacity.
    for d in lanes:
        if (d / "DONE").exists():
            continue
        if _read_int(d / "gate_fails") >= GATE_FAIL_LIMIT:
            _block(d, f"gate failed {GATE_FAIL_LIMIT} times — see {d}/run.log",
                   store, cfg)
        elif not _alive(_read(d / "pid")) and \
                _read_int(d / "attempts") >= MAX_ATTEMPTS:
            _block(d, f"worker died {MAX_ATTEMPTS} times without finishing — "
                      f"see {d}/run.log", store, cfg)

    # Pass 2: launch while there is headroom.
    running = sum(1 for d in lanes if not (d / "DONE").exists()
                  and _alive(_read(d / "pid")))
    for d in lanes:
        if running >= cap:
            break
        if (d / "DONE").exists() or _alive(_read(d / "pid")):
            continue
        n = _read_int(d / "attempts")
        (d / "attempts").write_text(str(n + 1) + "\n")
        pid = launch(d, cfg)
        (d / "pid").write_text(str(pid) + "\n")
        with open(d / "launches.log", "a") as f:
            f.write(f"{time.strftime('%FT%TZ', time.gmtime())} "
                    f"attempt {n + 1} pid {pid}\n")
        running += 1

    _write_status_feed(swarm_dir, cfg)

    states = {d.name: _lane_state(d) for d in lanes}
    if lanes and all((d / "DONE").exists() for d in lanes):
        marker = swarm_dir / "SUMMARY_POSTED"
        if not marker.exists():
            lines = [f"- `{d.name}`: {_read(d / 'DONE').splitlines()[0]}"
                     for d in lanes]
            _post_parent(store, cfg,
                         "Swarm finished — every lane is done:\n" + "\n".join(lines))
            marker.write_text(str(int(time.time())) + "\n")
        remove_cron(swarm_dir)
    return states


# --------------------------------------------------------------------------
# gate — the two-strikes choke point

def record_gate_result(lane_dir: Path, ok: bool, *, store=None) -> bool:
    """Count a gate verdict for this lane. Returns True while the lane may
    keep going; False once the second failure has blocked it."""
    if ok:
        return True
    store = store or _open_store()
    cfg = _config(lane_dir.parent.parent)
    n = _read_int(lane_dir / "gate_fails") + 1
    (lane_dir / "gate_fails").write_text(str(n) + "\n")
    if n >= GATE_FAIL_LIMIT:
        _block(lane_dir, f"gate failed {GATE_FAIL_LIMIT} times — see "
                         f"{lane_dir}/run.log", store, cfg)
        return False
    return True


def run_gate(lane_dir: Path, branch: str) -> int:
    cfg = _config(lane_dir.parent.parent)
    cmd = (
        f"set -a; . ./.env; set +a; "
        f"python3 tools/neo_promote.py --branch {shlex.quote(branch)} "
        f"--check --task {int(cfg['parent_task'])}"
    )
    rc = subprocess.run(["bash", "-c", cmd], cwd=str(REPO)).returncode
    may_continue = record_gate_result(lane_dir, rc == 0)
    return rc if may_continue else 86  # 86: blocked, stop for good


# --------------------------------------------------------------------------
# CLI

def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "tick":
        states = tick(Path(rest[0]))
        print(json.dumps(states))
        return 0
    if cmd == "gate":
        import argparse
        ap = argparse.ArgumentParser()
        ap.add_argument("lane_dir")
        ap.add_argument("--branch", required=True)
        a = ap.parse_args(rest)
        return run_gate(Path(a.lane_dir), a.branch)
    if cmd == "fan_out":
        import argparse
        ap = argparse.ArgumentParser()
        ap.add_argument("--swarm-dir", required=True)
        ap.add_argument("--parent", type=int, required=True)
        ap.add_argument("--owner", required=True)
        ap.add_argument("--cap", type=int, default=2)
        ap.add_argument("--model", default="opus")
        ap.add_argument("--status-feed")
        ap.add_argument("--lane", action="append", required=True,
                        metavar="name=brieffile")
        a = ap.parse_args(rest)
        lanes = []
        for spec in a.lane:
            name, _, brief_file = spec.partition("=")
            lanes.append({"name": name, "brief": Path(brief_file).read_text()})
        created = fan_out(Path(a.swarm_dir), a.parent, a.owner, lanes, a.cap,
                          status_feed=a.status_feed, model=a.model)
        print(json.dumps(created, indent=1))
        return 0
    print(f"unknown command {cmd!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
