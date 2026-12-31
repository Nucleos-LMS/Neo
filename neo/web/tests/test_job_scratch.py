"""Every background job gets a temporary folder that goes when the job ends.
The real job runner (tools/detach.py) in a process of its own, temp folders only."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from neo.core import job_scratch as js
from neo.web.tests.storage_box import DAY, box, git, old, raw_policy, save, store  # noqa: F401

REPO = Path(__file__).resolve().parents[3]
DETACH = str(REPO / "tools" / "detach.py")


def env(box, **more):
    keep = {k: v for k, v in os.environ.items() if k in (
        "PATH", "LANG", "NEO_DATA", "NEO_STATE_DB", "WORKSPACE_BASE", "NEO_SCRATCH_DIR",
        "NEO_APPS_ROOT", "NEO_ENV_FILE")}
    return {**keep, "HOME": str(box.root), "PYTHONPATH": str(REPO), "TMPDIR": str(box.root),
            "NEO_DETACH_MEM": "0", "PYTHONDONTWRITEBYTECODE": "1", **more}


def job(box, name, script, jobs=None):
    jd = (jobs or box.wss / "thread-1" / ".echo-jobs") / name
    jd.mkdir(parents=True)
    (jd / "job.json").write_text(json.dumps({
        "name": name, "cmd": ["bash", "-c", script], "cwd": str(jd), "state": "running",
        "created_at": int(time.time())}))
    return jd


def start(box, jd, **more):
    return subprocess.Popen([sys.executable, DETACH, "_run", str(jd)], env=env(box, **more),
                            stdout=open(jd / "log", "w"), stderr=subprocess.STDOUT,
                            start_new_session=True)


def run(box, name, script, **more):
    jd = job(box, name, script)
    start(box, jd, **more).wait(50)
    return jd, (jd / "log").read_text()


def wait_for(what, secs=20):
    end = time.time() + secs
    while time.time() < end:
        if what():
            return
        time.sleep(0.1)
    raise AssertionError("waited too long")


def spool(box):
    sp = box.root / "spool"
    sp.mkdir(exist_ok=True)
    subprocess.run([sys.executable, DETACH, "spool"], check=True, timeout=50,
                   env=env(box, NEO_DETACH_SPOOL=str(sp)), capture_output=True)


WORK = ('echo "at=$TMPDIR same=$NEO_JOB_SCRATCH"; test -d "$TMPDIR" && echo there; '
        'mktemp; head -c 200000 /dev/zero > "$TMPDIR/big"; echo kept > "$NEO_JOB_RESULTS/r.txt"; ')


@pytest.mark.parametrize("end,code", [("exit 0", "0"), ("echo it broke; exit 3", "3")])
def test_the_folder_goes_when_the_job_ends_and_results_and_log_stay(box, store, end, code):
    jd, log = run(box, "j", WORK + end)
    at = log.split("\nat=")[1].split()[0]
    assert Path(at).parent == box.scratch and f"same={at}" in log and "there" in log
    assert f"\n{at}/tmp." in log                       # tools that ask for a temp file use it
    assert not Path(at).exists() and js.folders() == []
    assert (jd / "exit").read_text().strip() == code and "temporary folder deleted" in log
    assert (jd / "results/r.txt").read_text() == "kept\n"
    assert code == "0" or "it broke" in log


def test_a_killed_job_and_its_runner(box, store):
    jd = job(box, "j", WORK + "sleep 60")
    p = start(box, jd)
    wait_for(lambda: (jd / "results/r.txt").exists())
    d = js.folders()[0]
    assert js.drop(d) == "its job is still running" and d.exists()
    os.killpg(p.pid, signal.SIGKILL)                   # as a restart or an OOM kill does
    p.wait()
    for pid in filter(str.isdigit, os.listdir("/proc")):   # and what it had started
        try:
            if d.name.encode() in Path("/proc", pid, "environ").read_bytes():
                os.kill(int(pid), signal.SIGKILL)
        except OSError:
            pass
    wait_for(lambda: not js._in_process(d))
    spool(box)                                         # the runner's own minute tick
    assert not d.exists() and (jd / "log").exists() and (jd / "results/r.txt").exists()


def test_a_terminated_command_only(box, store):
    jd = job(box, "j", WORK + 'echo $$ > "$NEO_JOB_RESULTS/pid"; exec sleep 60')
    p = start(box, jd)
    wait_for(lambda: (jd / "results/pid").exists() and (jd / "results/pid").read_text().strip())
    os.kill(int((jd / "results/pid").read_text()), signal.SIGTERM)
    p.wait(40)
    assert js.folders() == [] and (jd / "exit").read_text().strip() != "0"


def test_two_jobs_never_share_and_a_neighbour_in_use_stays(box, store):
    slow = job(box, "slow", WORK + "sleep 60")
    p = start(box, slow)
    try:
        wait_for(lambda: (slow / "results/r.txt").exists())
        mine = js.folders()
        run(box, "quick", WORK)
        assert js.folders() == mine and (mine[0] / "big").exists()
        # A finished job whose folder a running job works in stays too.
        done, _ = run(box, "done", f'ln -s "$TMPDIR" "{box.root}/apps/lib"')
        kept = [d for d in js.folders() if d not in mine]
        assert len(kept) == 1 and "a link points into it" in (done / "log").read_text()
        os.rename(box.root / "apps/lib", box.root / "apps/node_modules")
        assert "a link points into it" in js.why_kept(kept[0], done)
        (box.root / "apps/node_modules").unlink()
        used = subprocess.Popen(["sleep", "60"], cwd=kept[0])
        assert "works in it" in js.why_kept(kept[0], done)
        used.kill()
        used.wait()
        assert js.why_kept(kept[0], done) == ""
        # Queued, not started: named in its command.
        q = job(box, "queued", f"cat {kept[0]}/big")
        assert "another job" in js.why_kept(kept[0], done)
        (q / "DONE").write_text("1")
        assert js.why_kept(kept[0], done) == ""
    finally:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()


def test_what_an_app_or_schedule_names_stays(box, store):
    from neo.domain import org_apps
    from neo.web.tests.storage_box import add_row
    jd, _ = run(box, "j", f'mkdir "$TMPDIR/x"; echo "$TMPDIR" > "{box.root}/apps/conf.txt"')
    d = js.folders()[0]
    assert "app's files" in (jd / "log").read_text()
    (box.root / "apps/conf.txt").unlink()
    org_apps._conn().close()
    add_row(box.db, "org_apps", slug="a", spec_json=json.dumps({"argv": [f"{d}/run"]}))
    assert js.why_kept(d, jd) == "an app or schedule names it"


def test_code_saved_nowhere_else_stays_until_it_is_pushed(box, store):
    up = box.root / "up.git"
    git(box.root, "init", "-q", "--bare", "-b", "main", str(up))
    jd, log = run(box, "j", (
        f'cd "$TMPDIR" && git clone -q {up} c && cd c && git checkout -q -b main; '
        'echo 1 > a && git add a && git -c user.name=t -c user.email=t@example.com commit -qm x'))
    d = js.folders()[0]
    assert "saved nowhere else" in log and (d / "c/a").exists()
    assert js.sweep() == 0                             # looked at a moment ago
    git(d / "c", "push", "-q", "origin", "main")
    assert js.drop(d, now=time.time() + DAY) == "gone" and not d.exists()


def test_looking_again_gets_rarer(box, store):
    run(box, "j", f'ln -s "$TMPDIR" "{box.root}/apps/lib"')
    d, now, waits = js.folders()[0], time.time(), []
    for _ in range(14):
        now = js.ss.read_json(d / js.MARKER)["again"] + 1
        js.drop(d, now=now)
        waits.append(js.ss.read_json(d / js.MARKER)["again"] - now)
    assert waits == sorted(waits) and waits[-1] == DAY


def test_a_job_starts_even_without_a_folder(box, store):
    jd, log = run(box, "j", "echo ran", NEO_SCRATCH_DIR=str(box.root / "missing"))
    assert "ran" in log and (jd / "exit").read_text().strip() == "0"


def test_a_job_started_by_a_job_gets_its_own_folder(box):
    import importlib.util
    spec = importlib.util.spec_from_file_location("detach_t", DETACH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    e = {"NEO_JOB_SCRATCH": "/tmp/neo-job-a", "NEO_JOB_RESULTS": "/x", "TMPDIR": "/tmp/neo-job-a",
         "TMP": "/elsewhere"}
    m._forget_scratch(e)
    assert e == {"TMP": "/elsewhere"}


@pytest.mark.parametrize("why", ["rule off", "delay", "unreadable"])
def test_settings_decide_and_unreadable_ones_delete_nothing(box, store, why):
    if why == "rule off":
        save(store, clean_jobs=False)
    elif why == "delay":
        save(store, job_delay_minutes=10)
    else:
        raw_policy(box.db, "{oops")
    _, log = run(box, "j", WORK)
    d, later = js.folders()[0], time.time() + 11 * 60
    assert (d / "big").exists() and "temporary folder kept" in log
    js.sweep()
    assert js.drop(d) != "gone" and d.exists()
    assert (js.drop(d, now=later) == "gone") is (why == "delay")


def test_only_its_own_kind_of_folder(box, store):
    other = box.scratch / "someone"
    other.mkdir()
    unproven = box.scratch / (js.PREFIX + "x")
    unproven.mkdir()
    old(box.scratch, 400)
    js.sweep()
    assert js.drop(other) == "not a job folder" and js.drop(unproven) != "gone"
    assert other.exists() and unproven.exists()
