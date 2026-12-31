"""cron_port: the old service user's crontab is PORTED by the cutover, not deleted.

Fixture = 18 invented jobs covering the line shapes an old box can hold (old
root/home as @ROOT@/@HOME@). Every job must get a verdict; none may vanish.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
INSTALL = REPO / "neo" / "install"
sys.path.insert(0, str(INSTALL))
import cron_port as cp  # noqa: E402
import neo_restore  # noqa: E402

OLD_ROOT, OLD_HOME = "/srv/oldroot", "/srv/oldhome"
FIX = (Path(__file__).parent / "cron_port_sample_crontab.txt").read_text() \
    .replace("@ROOT@", OLD_ROOT).replace("@HOME@", OLD_HOME)


def lay(tmp=None):
    base = Path(tmp or "/var/lib/neo")  # install-path-ok: expected cutover target
    return cp.Layout(OLD_ROOT, OLD_HOME, str(base), "/opt/neo/current", "/opt/neo", str(base / "home"), "",  # install-path-ok: expected cutover target
                     "/etc/neo", "neo")  # install-path-ok: expected cutover target


def plan():
    return cp.build_plan(FIX, lay())


def test_every_job_has_exactly_one_verdict_and_none_vanish():
    jobs = plan()
    assert len(jobs) == 18
    assert {j.verdict for j in jobs} <= {"PORT", "SPOOL", "REPLACE", "ROOT", "DROP"}
    for j in jobs:
        assert j.name and j.why
        if j.verdict in ("PORT", "SPOOL"):
            assert j.new_line
    by = {}
    for j in jobs:
        by.setdefault(j.verdict, []).append(j.name)
    assert "DROP" not in by                     # only a box's own rules file can say so
    assert sorted(by["REPLACE"]) == ["claude-update", "disk-reaper"]
    assert by["SPOOL"] == ["detach-spool"] and by["ROOT"] == ["cert-renew"]
    assert len(by["PORT"]) == 14


def test_unknown_line_is_ported_and_flagged_never_dropped():
    jobs = cp.build_plan("5 4 * * * /usr/bin/true\n", lay())
    assert [(j.verdict, j.unreviewed) for j in jobs] == [("PORT", True)]


def test_no_ported_line_names_the_old_layout_or_the_shared_tmp():
    for j in plan():
        if j.new_line:
            assert OLD_ROOT not in j.new_line and OLD_HOME not in j.new_line, j.new_line
            assert "/tmp/" not in j.new_line, j.new_line
            assert "sudo" not in j.new_line


def test_ported_lines_run_through_the_env_wrapper_and_keep_the_schedule():
    old = {j.name: j for j in cp.parse(FIX)}
    for j in plan():
        if j.verdict == "PORT":
            assert j.new_line.startswith(j.schedule + " /opt/neo/bin/neo-cron-env /bin/sh -c ")  # install-path-ok: expected cutover target
            assert f"# {cp.TAG}:{j.name}" in j.new_line


def test_path_remap_is_the_restores_remap():
    t = neo_restore.Target(data=Path("/var/lib/neo"), etc=Path("/etc/neo"), code=Path("/opt/neo/current"),  # install-path-ok: expected cutover target
                           creds=Path("/var/lib/neo/credentials"), apps=Path("/var/lib/neo/apps"),  # install-path-ok: expected cutover target
                           svc_home=Path("/var/lib/neo/home"), service_user="neo",  # install-path-ok: expected cutover target
                           src_root=OLD_ROOT, src_home=OLD_HOME)
    for p in (f"{OLD_ROOT}/slackbot/.venv/bin/python", f"{OLD_ROOT}/slackbot/workspaces/thread-web-1/x.py",
              f"{OLD_HOME}/echo-apps/example_app/collector.py", f"{OLD_HOME}/.echo-jobs/a.log",
              f"{OLD_ROOT}/tools/detach.py", f"{OLD_HOME}/bin/x.sh"):
        assert lay().remap(p) == t.remap(p), p


def test_spool_line_is_the_service_users_own_detach_line():
    line = cp.spool_line(lay())
    assert "NEO_DETACH_SPOOL=/var/lib/neo/jobs/spool" in line  # install-path-ok: expected cutover target
    assert "/opt/neo/current/tools/detach.py spool" in line and "# echo-detach-spool:/var/lib/neo/jobs/spool" in line  # install-path-ok: expected cutover target


def test_percent_is_escaped_for_cron():
    j = cp.build_plan("0 1 * * * date +%F >> @H/x.log\n".replace("@H", OLD_HOME), lay())[0]
    assert "\\%F" in j.new_line and "%F" not in j.new_line.replace("\\%F", "")


def test_wrapper_gives_a_job_the_units_environment(tmp_path):
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "neo.env").write_text('# c\nFOO=bar\nQ="a b"\nNEO_DATA=/should/not/win\n')
    L = cp.Layout(OLD_ROOT, OLD_HOME, "/d", "/c", str(tmp_path), "/h", "", str(etc), "neo")
    w = tmp_path / "neo-cron-env"
    w.write_text(cp.wrapper_source(L))
    w.chmod(0o755)
    out = subprocess.run([str(w), "/bin/sh", "-c", 'echo "$FOO|$Q|$NEO_DATA|$NEO_HOME|$HOME"'],
                         capture_output=True, text=True, env={})
    assert out.stdout.strip() == "bar|a b|/d|/c|/h", out
    bad = subprocess.run([str(w), "/bin/true"], capture_output=True, text=True, env={})
    assert bad.returncode == 0
    (etc / "neo.env").unlink()
    assert subprocess.run([str(w), "/bin/true"], capture_output=True).returncode == 78


def test_ported_block_roundtrips_and_leaves_other_lines():
    base = ["MAILTO=x", "1 2 * * * keepme", cp.BEGIN, "* * * * * a", cp.END]
    assert cp.strip_block(base) == ["MAILTO=x", "1 2 * * * keepme"]


def test_disk_reaper_ships_a_timer_in_the_reaper_group():
    assert (INSTALL / "units/optional/neo-disk-reaper.timer").is_file()
    sh = (INSTALL / "install.sh").read_text()
    assert 'reaper)  echo "neo-disk-reaper.service neo-disk-reaper.timer"' in sh
    assert (INSTALL / "units/neo-updater.timer").is_file()


def test_cutover_script_ports_instead_of_dropping():
    s = (INSTALL / "legacy_cutover_root.sh").read_text()
    assert "cron_port.py" in s and 'python3 -I "$CRON_PORT" apply' in s
    assert "Port the ones that must keep running, then pass --drop-crontab" not in s   # no longer a refusal
    # the old crontab is saved FIRST, then removed for the downtime window only
    assert s.index('cp -p "$CRON_TXT"') < s.index('crontab -u "$OLD_USER" -r')
    # rollback takes the port back out and restores the newest NON-EMPTY saved crontab
    assert 'cron_port.py" remove' in s.replace("$CP", "cron_port.py") or '"$CP" remove' in s
    assert "-size +0" in s
    r = subprocess.run(["bash", "-n", str(INSTALL / "legacy_cutover_root.sh")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_apps_land_where_the_restore_puts_them():
    """The default apps dir was <svc_home>/echo-apps, so ported
    cron lines cd'd into a dir the restore never creates (it writes <data>/apps)."""
    lay = cp.Layout(OLD_ROOT, OLD_HOME)
    out = lay.remap(f"cd {lay.old_home}/echo-apps/example_app && true")
    assert "cd /var/lib/neo/apps/example_app" in out  # install-path-ok: expected cutover target
    assert "echo-apps" not in out


def test_collector_scripts_get_old_root_paths_remapped(tmp_path):
    """example_app/collector.py hardcodes DB = <old root>/slackbot/state.db;
    the restore copies apps verbatim, so the ported cron job died 'unable to open database file'."""
    L = lay(tmp_path)
    app = tmp_path / "apps" / "example_app"
    app.mkdir(parents=True)
    (app / "collector.py").write_text(f'DB = "{OLD_ROOT}/slackbot/state.db"\nsys.path.insert(0, "{OLD_ROOT}")\n')
    (app / "notes.txt").write_text(OLD_ROOT)
    job = cp.Job.__new__(cp.Job)
    job.__dict__.update(dict(verdict="PORT", name="example-app-collector",
                             new_line=f"* * * * * {L.wrapper} /bin/sh -c 'cd {app} && python collector.py'"))
    out = cp.rewrite_scripts([job], L)
    body = (app / "collector.py").read_text()
    assert OLD_ROOT not in body
    assert f'DB = "{L.code}/slackbot/state.db"' in body or "/state.db" in body
    assert f'sys.path.insert(0, "{L.code}")' in body                              # the bare root too
    assert (app / "collector.py.pre-cutover").read_text().count(OLD_ROOT) == 2   # original kept
    assert (app / "notes.txt").read_text() == OLD_ROOT                           # only .py/.sh touched
    assert len(out) == 1 and "remapped" in out[0]
    assert cp.rewrite_scripts([job], L) == []                                    # idempotent


# -- a box's own rules file ----------------------------------------------------
def _rules(tmp_path, doc, mode=0o600):
    p = tmp_path / cp.RULES_FILE
    p.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    p.chmod(mode)
    return p


RULE = {"match": r"check_a\.sh", "verdict": "DROP", "name": "check-a", "why": "what it checked is gone"}


def test_a_boxs_own_rules_come_first_and_are_found_in_its_settings_folder(tmp_path):
    _rules(tmp_path, {"version": 1, "rules": [
        RULE,
        {"match": r"key_refresh\.sh", "verdict": "PORT", "name": "key-refresh", "why": "sends a key", "outward": True,
         "needs": ["file:key_refresh.sh", "file:.ssh/example_key"]},
        {"match": "systemctl start example-disk-reaper", "verdict": "PORT"}]})
    rules, source = cp.find_rules("", str(tmp_path))
    assert source == str(tmp_path / cp.RULES_FILE)
    jobs = cp.build_plan(FIX, lay(), rules)
    by = {j.name: j for j in jobs}
    assert len(jobs) == 18
    assert (by["check-a"].verdict, by["check-a"].why, by["check-a"].new_line) == ("DROP", RULE["why"], "")
    assert by["key-refresh"].outward and by["key-refresh"].needs == ["file:key_refresh.sh", "file:.ssh/example_key"]
    assert "disk-reaper" not in by          # its own rule wins over the built-in one
    assert "[OUTWARD]" in cp.render(jobs)


def test_no_rules_file_is_fine_but_a_named_one_must_be_there(tmp_path):
    assert cp.find_rules("", str(tmp_path)) == ([], "")
    with pytest.raises(cp.RulesError):
        cp.find_rules(str(tmp_path / "gone.json"), str(tmp_path))


@pytest.mark.parametrize("doc", [
    "{", "[]", {"version": 2, "rules": []}, {"version": 1, "rules": ["x"]},
    *({"version": 1, "rules": [{**RULE, **bad}]} for bad in (
        {"match": ""}, {"match": "("}, {"verdict": "ROOT"}, {"why": " "}, {"name": "a\nb"}, {"name": "a b"},
        {"outward": "yes"}, {"needs": "file:x"}, {"needs": ["file:/etc/x"]}, {"needs": ["tree:../x"]},
        {"needs": ["tree:."]}, {"needs": ["unit:x"]}, {"needs": [1]}, {"extra": 1}))])
def test_a_rules_file_that_is_not_right_is_refused(tmp_path, doc):
    with pytest.raises(cp.RulesError):
        cp.load_rules(_rules(tmp_path, doc))


def test_a_rules_file_others_can_write_or_a_link_is_refused(tmp_path):
    good = {"version": 1, "rules": [RULE]}
    assert len(cp.load_rules(_rules(tmp_path, good, 0o644))) == 1
    for mode in (0o620, 0o602):
        with pytest.raises(cp.RulesError):
            cp.load_rules(_rules(tmp_path, good, mode))
    p = _rules(tmp_path, good)
    link = tmp_path / "link.json"
    link.symlink_to(p)
    with pytest.raises(cp.RulesError):
        cp.load_rules(link)
    os.mkfifo(tmp_path / "pipe.json")
    with pytest.raises(cp.RulesError):
        cp.load_rules(tmp_path / "pipe.json")


def test_the_program_says_which_rules_it_used_and_stops_on_a_bad_file(tmp_path):
    tab = tmp_path / "tab"
    tab.write_text(FIX)

    def run(*more):
        return subprocess.run([sys.executable, "-I", str(INSTALL / "cron_port.py"), "plan", "--crontab", str(tab),
                               "--etc", str(tmp_path), *more], capture_output=True, text=True)
    both = ("--old-root", OLD_ROOT, "--old-home", OLD_HOME)
    assert "own rules: none" in run(*both).stdout
    f = _rules(tmp_path, {"version": 1, "rules": [RULE]})
    got = run(*both)
    assert got.returncode == 0 and f"own rules: {f}" in got.stdout and "DROP    check-a" in got.stdout
    f.write_text("{")
    got = run(*both)
    assert got.returncode == 2 and "REFUSED" in got.stderr and "job(s)" not in got.stdout
    # the old box's folders are never assumed
    assert run("--old-root", OLD_ROOT).returncode == 2 and "--old-home is required" in run("--old-root", OLD_ROOT).stderr


def test_the_scripts_a_line_names_in_the_old_home_are_found_by_themselves():
    by = {j.name: j.needs for j in plan()}
    assert by["key_refresh.sh"] == ["file:key_refresh.sh"]
    assert by["carrier"] == ["tree:.example_tool/ops"]
    assert by["example-app-collector"] == []            # the restore brings app folders itself
    assert by["stock-sync"] == []
    assert cp.scripts_in_home(f"{OLD_HOME}/../x.sh; cd {OLD_HOME} && ls", lay()) == []


def test_rollback_finds_the_carried_units_whatever_they_are_called(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "UNIT_DIR", tmp_path)
    ran = []
    monkeypatch.setattr(cp, "_run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 1, "", ""))
    for name, body in cp.root_timer_units(lay()).items():
        (tmp_path / name).write_text(body)
    # what an earlier release wrote, under a name this one does not know
    (tmp_path / "neo-earlier-name.service").write_text("[Unit]\nDescription=A renewal (carried from the old crontab; x)\n")
    (tmp_path / "neo-earlier-name.timer").write_text("[Unit]\nDescription=A renewal\n")
    (tmp_path / "neo-web.service").write_text("[Unit]\nDescription=Neo web\n# carried from the old crontab\n")
    cp.remove("neo")
    assert [p.name for p in tmp_path.iterdir()] == ["neo-web.service"]
    stopped = [c[-1] for c in ran if c[:3] == ["systemctl", "disable", "--now"]]
    assert stopped == ["neo-cert-renew.timer", "neo-cert-renew.service", "neo-earlier-name.timer",
                       "neo-earlier-name.service", "neo-disk-reaper.timer"]


def test_an_unclosed_quote_does_not_stop_the_plan():
    assert cp.build_plan("1 1 * * * echo 'x\n", lay())[0].verdict == "PORT"
