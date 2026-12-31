"""One live hands-free session per account (routes/handsfree_lease)."""
from neo.web.routes import handsfree_lease as hl

A, B = "copyAAAAAAAA", "copyBBBBBBBB"


def setup_function(_):
    hl._reset()


def test_second_copy_claim_supersedes_first():
    assert hl.lease("n@x", A, True, now=0)
    assert hl.lease("n@x", A, False, now=3)          # heartbeat keeps it
    assert hl.lease("n@x", B, True, now=5)           # new session elsewhere
    assert hl.lease("n@x", A, False, now=6) is False  # old copy must stop
    assert hl.lease("n@x", B, False, now=8)


def test_loser_heartbeat_never_steals_back():
    hl.lease("n@x", A, True, now=0)
    hl.lease("n@x", B, True, now=1)
    for t in range(2, 20):
        assert hl.lease("n@x", A, False, now=t) is False
        hl.lease("n@x", B, False, now=t)
    assert hl.lease("n@x", B, False, now=21)


def test_stale_holder_and_restart_free_lease_are_adopted():
    assert hl.lease("n@x", A, False, now=0)  # nothing held (server restarted)
    hl.lease("n@x", B, True, now=1)
    assert hl.lease("n@x", A, False, now=1 + hl.STALE_SECS + 1)


def test_accounts_are_independent_and_release_frees():
    hl.lease("n@x", A, True, now=0)
    assert hl.lease("m@x", B, True, now=0)
    assert hl.lease("n@x", A, False, now=1)
    hl.release("n@x", A)
    assert hl.lease("n@x", B, False, now=2)
