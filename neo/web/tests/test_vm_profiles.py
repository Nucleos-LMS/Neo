"""Home VM browser PROFILES: one Chromium --user-data-dir per
account, so one account's sign-in never lands in another's cookie jar.

What these pin:
  * a tab with no profile lands in the shared ``scratch`` profile, never the
    original ``default`` one; a named profile is reached only by naming it;
  * a tab carries its profile (lease row, ``tabs``);
  * a Mac still on the pre-profile homevm.sh cannot hand back the wrong jar:
    the window is closed and the call refused;
  * a Google sign-in in a profile an app record owns is refused (409) and
    logged, from a thread or another app; the owning app may sign in;
  * app records take a ``vm_profile`` (validated, ``scratch`` reserved);
  * an app run with a ``vm_profile`` works in a window of THAT profile, and a
    run without one keeps the legacy front-window behaviour;
  * ``neo vm --profile`` reaches the routes.
"""
from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import org_apps, vm_lease, vm_pool, vm_profiles, vm_windows  # noqa: E402
from neo.domain.home_vm import HomeVMError, VmRelay  # noqa: E402
from neo.web.tests.test_vm_core import ALEX, DEV, FakeVM  # noqa: E402

SPECS = [
    {"slug": "photos_app", "vm_profile": "photos"},
    {"slug": "old_app", "vm_profile": "default"},
    {"slug": "gone_app", "vm_profile": "retired", "_archived": True},
    {"slug": "plain_app"},
]
SIGNIN = "https://accounts.google.com/v3/signin/identifier?continue=x"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_VM_LEASE_DIR", str(tmp_path / "leases"))
    vm_windows._focused.clear()
    vm_pool._healthy.clear()
    monkeypatch.setattr(vm_profiles, "_specs_default", lambda who: list(SPECS))


# --- names -------------------------------------------------------------------

def test_names_resolve_and_map_to_dirs():
    assert vm_profiles.resolve() == "scratch"
    assert vm_profiles.resolve(None, {"vm_profile": "photos"}) == "photos"
    assert vm_profiles.resolve("Work-1", {"vm_profile": "photos"}) == "work-1"
    assert vm_profiles.user_data_dir("default") == ".config/chromium"
    assert vm_profiles.user_data_dir("photos") == ".neo-profiles/photos"
    for bad in ("../x", "a b", "-x", "x" * 41, "a/b"):
        with pytest.raises(ValueError):
            vm_profiles.valid(bad)
    assert vm_profiles.run_profile({}) is None
    assert vm_profiles.run_profile({"vm_profile": "photos"}) == "photos"


def test_signin_detection():
    assert vm_profiles.is_signin(SIGNIN)
    assert vm_profiles.is_signin("https://accounts.google.com/ServiceLogin?x=1")
    assert vm_profiles.is_signin("https://accounts.google.com/AccountChooser")
    assert vm_profiles.is_signin("https://accounts.google.com/o/oauth2/v2/auth?c=1")
    assert not vm_profiles.is_signin("https://photos.google.com/")
    assert not vm_profiles.is_signin("https://accounts.google.com/SignOutOptions")
    assert not vm_profiles.is_signin("https://evil.example/accounts.google.com/signin")
    assert not vm_profiles.is_signin("https://accounts.google.com.evil.example/signin")


# --- the guard ---------------------------------------------------------------

def test_guard_refuses_a_thread_signin_in_an_app_profile(caplog):
    with caplog.at_level(logging.WARNING, logger="neo.domain.vm_profiles"):
        with pytest.raises(vm_profiles.ProfileRefused) as e:
            vm_profiles.check_signin("photos", SIGNIN, requester=ALEX, task=7)
    assert e.value.code == 409 and "photos_app" in str(e.value)
    assert any("refused a Google sign-in" in r.message for r in caplog.records)
    # another app: refused too
    with pytest.raises(vm_profiles.ProfileRefused):
        vm_profiles.check_signin("photos", SIGNIN, requester=ALEX, app="plain_app")


def test_guard_lets_the_owner_and_unowned_profiles_through():
    vm_profiles.check_signin("photos", SIGNIN, requester=ALEX, app="photos_app")
    vm_profiles.check_signin("scratch", SIGNIN, requester=ALEX)
    vm_profiles.check_signin("work", SIGNIN, requester=ALEX)        # unclaimed
    vm_profiles.check_signin("retired", SIGNIN, requester=ALEX)     # archived owner
    vm_profiles.check_signin("photos", "https://photos.google.com/", requester=ALEX)


def test_guard_owner_lookup_failure_is_not_a_crash(monkeypatch):
    def boom(who):
        raise RuntimeError("db locked")
    monkeypatch.setattr(vm_profiles, "_specs_default", boom)
    assert vm_profiles.owners("photos", ALEX) == set()


# --- threads' tabs -----------------------------------------------------------

def test_new_tab_defaults_to_scratch_and_carries_it():
    vm = FakeVM()
    s = vm_pool.Session(vm, 7)
    out = s.new_tab("https://x.example/")
    assert out["profile"] == "scratch"
    assert ("newwin", "https://x.example/", "scratch") in vm.log
    assert vm_lease.tab_profile(DEV, ALEX, out["tab"]) == "scratch"
    rows = {r["id"]: r for r in s.tabs()}
    assert rows[out["tab"]]["profile"] == "scratch" and rows[out["tab"]]["mine"]
    assert rows["500"]["profile"] == "default"


def test_default_profile_only_when_named():
    vm = FakeVM()
    s = vm_pool.Session(vm, 7)
    out = s.new_tab("https://x.example/", "default")
    assert out["profile"] == "default"
    assert ("newwin", "https://x.example/") in vm.log      # the old 1-arg call
    with pytest.raises(vm_pool.VmRefused) as e:
        s.new_tab("https://x.example/", "../etc")
    assert e.value.code == 400


def test_a_pre_profile_homevm_cannot_hand_back_the_wrong_jar():
    vm = FakeVM()
    vm.legacy = True
    s = vm_pool.Session(vm, 7)
    with pytest.raises(HomeVMError) as e:
        s.new_tab("https://x.example/")
    assert "predates profiles" in str(e.value)
    assert any(x[0] == "closewin" for x in vm.log)
    assert vm_lease.tabs_of(DEV, ALEX, 7) == []


def test_thread_signin_in_an_app_profile_is_409():
    vm = FakeVM()
    s = vm_pool.Session(vm, 7)
    with pytest.raises(vm_pool.VmRefused) as e:
        s.new_tab(SIGNIN, "photos")
    assert e.value.code == 409
    assert not any(x[0] == "newwin" for x in vm.log)     # refused before the VM
    # the same thread's own scratch tab may sign in
    tab = s.new_tab(SIGNIN)["tab"]
    s.act("goto", {"url": SIGNIN}, tab)
    # a tab it opened in the app's profile may browse but not sign in
    ptab = s.new_tab("https://photos.google.com/", "photos")["tab"]
    s.act("goto", {"url": "https://photos.google.com/albums"}, ptab)
    with pytest.raises(vm_pool.VmRefused) as e:
        s.act("goto", {"url": SIGNIN}, ptab)
    assert e.value.code == 409


def test_a_tab_from_before_profiles_counts_as_default():
    vm = FakeVM()
    vm_lease.add_tab(DEV, ALEX, "500", 7, "https://photos.google.com/")   # no profile
    s = vm_pool.Session(vm, 7)
    with pytest.raises(vm_pool.VmRefused):     # old_app owns "default"
        s.act("goto", {"url": SIGNIN}, "500")


def test_whole_screen_goto_checks_the_front_window():
    vm = FakeVM()                              # front window 500 = default
    s = vm_pool.Session(vm, 7)
    s.lease("sign-in", 60, 0)
    with pytest.raises(vm_pool.VmRefused):
        s.act("goto", {"url": SIGNIN})


# --- app records -------------------------------------------------------------

def test_record_field_is_validated():
    base = {"slug": "acme_photos", "display_name": "Acme", "identity_mode": "personal",
            "kind": "browser_session"}
    assert "vm_profile" in org_apps.ALLOWED_FIELDS
    assert org_apps.validate_spec({**base, "vm_profile": "photos"}) == []
    assert org_apps.validate_spec({**base, "vm_profile": "default"}) == []
    assert any("reserved" in e for e in org_apps.validate_spec({**base, "vm_profile": "scratch"}))
    assert any("vm_profile" in e for e in org_apps.validate_spec({**base, "vm_profile": "../x"}))


# --- app runs ----------------------------------------------------------------

def test_run_with_a_profile_works_in_its_own_window():
    vm = FakeVM()                               # only window: 500 in default
    r = VmRelay(vm, domains={"photos.google.com"}, requester=ALEX, profile="photos",
                app="photos_app", start_url="https://photos.google.com/")
    r.call("click", {"x": 1, "y": 2})
    new = [x for x in vm.log if x[0] == "newwin"]
    assert new == [("newwin", "https://photos.google.com/", "photos")]
    wid = vm.front
    assert vm.profiles[wid] == "photos"
    assert ("click", wid, 1, 2) in vm.log
    # someone else brings window 500 forward; the next step goes back to ours
    vm.front = "500"
    vm_windows.forget_focus(DEV)
    r.call("key", {"keys": ["Return"]})
    assert ("key", wid, "Return") in vm.log
    # the owner app may sign in in its own profile
    r2 = VmRelay(vm, domains={"accounts.google.com"}, requester=ALEX, profile="photos",
                 app="photos_app")
    r2.call("open", {"url": SIGNIN})
    assert ("open", wid, SIGNIN) in vm.log


def test_run_open_creates_the_window_at_that_url():
    vm = FakeVM()
    r = VmRelay(vm, domains={"photos.google.com"}, requester=ALEX, profile="photos",
                app="photos_app")
    got = r.call("open", {"url": "https://photos.google.com/a"})
    assert got["step"] == "open"
    assert ("newwin", "https://photos.google.com/a", "photos") in vm.log
    assert not any(x[0] == "open" for x in vm.log)


def test_run_signin_in_another_apps_profile_is_refused():
    vm = FakeVM()
    r = VmRelay(vm, domains={"accounts.google.com"}, requester=ALEX, profile="photos",
                app="plain_app")
    with pytest.raises(ValueError) as e:
        r.call("open", {"url": SIGNIN})
    assert "photos_app" in str(e.value)
    # a legacy run (no profile) is checked against the front window's profile
    legacy = VmRelay(vm, domains={"accounts.google.com"}, requester=ALEX, app="plain_app")
    with pytest.raises(ValueError):
        legacy.call("open", {"url": SIGNIN})


def test_run_without_a_profile_keeps_the_front_window():
    vm = FakeVM()
    r = VmRelay(vm, domains={"photos.google.com"}, requester=ALEX, app="plain_app")
    r.call("click", {"x": 3, "y": 4})
    r.call("open", {"url": "https://photos.google.com/"})
    assert ("click", "500", 3, 4) in vm.log and ("open", "500", "https://photos.google.com/") in vm.log
    assert not any(x[0] in ("newwin", "focus", "call") for x in vm.log)


def test_app_runner_start_url():
    from neo.domain import app_runner
    assert app_runner._vm_start_url({"warm_url": "https://a.example/w"}, set()) == "https://a.example/w"
    assert app_runner._vm_start_url({}, {"b.example", "a.example"}) == "https://a.example/"
    assert app_runner._vm_start_url({}, set()) is None


# --- the CLI -----------------------------------------------------------------

def _load(name):
    spec = importlib.util.spec_from_file_location("_tp_" + name, _REPO / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_profile(monkeypatch):
    cli = _load("neo_vm")
    calls = []
    monkeypatch.setattr(cli, "_call", lambda m, p, payload=None, *, timeout: (
        calls.append((m, p, payload)) or {"ok": True}))
    monkeypatch.setattr(cli, "scrub", lambda o: o)
    assert cli.main(["new-tab", "https://x.example/", "--profile", "work", "--task", "5"]) == 0
    assert calls[-1] == ("POST", "/api/vm/5/tabs", {"url": "https://x.example/", "profile": "work"})
    assert cli.main(["new-tab", "https://x.example/", "--task", "5"]) == 0
    assert "profile" not in calls[-1][2]
    assert cli.main(["pilot", "do it", "--url", "https://x.example/", "--profile", "work",
                     "--task", "5"]) == 0
    assert calls[-1][2]["profile"] == "work"
