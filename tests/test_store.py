import pytest

from trailmice.domain import NewInquiry, Outcome, State
from trailmice.store.state_machine import InvalidTransition


def _new(ref=None):
    return NewInquiry(contact_email="a@example.com", body="Need help with backups", external_ref=ref)


def test_duplicate_external_ref_is_ignored(rt):
    first, created1 = rt.store.add(_new("note-1"))
    second, created2 = rt.store.add(_new("note-1"))
    assert created1 and not created2
    assert first.id == second.id
    assert len(rt.store.list_inquiries()) == 1


def test_illegal_transition_is_rejected(rt):
    inq, _ = rt.store.add(_new())
    with pytest.raises(InvalidTransition):
        rt.store.review(inq.id, State.APPROVED, "sam")


def test_claim_takes_lease_and_blocks_second_claim(rt):
    rt.store.add(_new())
    claimed = rt.store.claim_next(lease_seconds=300, max_attempts=3)
    assert claimed.state is State.PROCESSING and claimed.attempts == 1
    assert rt.store.claim_next(lease_seconds=300, max_attempts=3) is None


def test_expired_lease_is_retaken(rt, clock):
    rt.store.add(_new())
    rt.store.claim_next(lease_seconds=300, max_attempts=3)
    clock.advance(301)
    again = rt.store.claim_next(lease_seconds=300, max_attempts=3)
    assert again is not None and again.attempts == 2


def test_failed_inquiry_retries_until_max_attempts(rt):
    inq, _ = rt.store.add(_new())
    for _ in range(3):
        claimed = rt.store.claim_next(lease_seconds=300, max_attempts=3)
        assert claimed.id == inq.id
        rt.store.fail(inq.id, "boom")
    assert rt.store.claim_next(lease_seconds=300, max_attempts=3) is None
    assert rt.store.get(inq.id).state is State.FAILED


def test_full_happy_path_is_logged(rt):
    inq, _ = rt.store.add(_new())
    rt.store.claim_next(300, 3)
    run_id = rt.store.start_run(inq.id, "m", "v1")
    rt.store.complete(inq.id, outcome=Outcome.CLARIFY, run_id=run_id, reviewer_summary="vague request")
    rt.store.review(inq.id, State.APPROVED, "sam")
    rt.store.review(inq.id, State.HANDED_OFF, "sam")
    states = [t["to_state"] for t in rt.store.transitions(inq.id)]
    assert states == ["RECEIVED", "PROCESSING", "PENDING_REVIEW", "APPROVED", "HANDED_OFF"]
