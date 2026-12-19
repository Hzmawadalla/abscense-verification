"""app.reminders: who a TL reminder goes to and with what count (option A, 2026-10-16). Pure —
nothing here can send: the module has no sender, and the network guard below fails any attempt."""
import socket

import pytest

from app import reminders as r


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **kw):
        raise AssertionError("a reminder test tried to open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def _tl(crm, open_cases, remind_cases, email=None, dingtalk=None):
    return {"id": crm, "crm": crm, "name": crm, "email": email, "dingtalk_userid": dingtalk,
            "open_cases": open_cases, "remind_cases": remind_cases}


OVERVIEW = [
    _tl("A", 3, 1, email="a@test.invalid", dingtalk="dA"),   # 2 of 3 left open by a close
    _tl("B", 2, 0, email="b@test.invalid", dingtalk="dB"),   # all left open by a close
    _tl("C", 1, 1),                                           # no email, no DingTalk
    _tl("D", 0, 0, email="d@test.invalid"),                   # nothing open
    _tl("E", 4, 4, dingtalk="dE"),                            # DingTalk only
]


def test_only_tls_with_cases_to_remind_are_targets():
    t = r.reminder_targets(OVERVIEW)
    assert [m["crm"] for m in t["links"]] == ["A", "C", "E"]
    assert [m["crm"] for m in t["email"]] == ["A"]
    assert [m["crm"] for m in t["no_email"]] == ["C", "E"]
    assert [m["crm"] for m in t["dingtalk"]] == ["A", "E"]


def test_a_tl_without_a_mapping_is_still_a_dingtalk_target_via_the_work_email():
    # FALLBACK: 51Talk userids are the work email's local part, so an unmapped TL with a company
    # address still has somewhere to go; a non-company address is never guessed.
    rows = [_tl("A", 2, 2, email="a.tl@51talk.com"),
            _tl("B", 2, 2, email="b@test.invalid"),
            _tl("C", 2, 2, email="c.tl@51talk.com", dingtalk="mapped")]
    assert [m["crm"] for m in r.reminder_targets(rows)["dingtalk"]] == ["A", "C"]


def _row(crm, remind=1, email=None, dingtalk=None):
    return {"id": crm, "crm": crm, "name": crm, "email": email, "dingtalk_userid": dingtalk,
            "open_cases": remind, "remind_cases": remind}


def test_only_ticked_tls_that_can_be_sent_to_are_selected():
    overview = [_row("A", email="a@51talk.com"), _row("B", email="b@51talk.com"),
                _row("C", email="c@51talk.com"), _row("D", dingtalk="dD")]
    targets = r.reminder_targets(overview)["dingtalk"]
    picked = r.selected_dingtalk_targets(overview, targets, {"A", "C"})
    assert [m["crm"] for m in picked] == ["A", "C"]


def test_a_tick_on_a_row_that_cannot_be_sent_to_is_ignored():
    # no case to remind (0), or no email and no mapping: nowhere to send, so never a recipient
    overview = [_row("A", email="a@51talk.com"), _row("B", remind=0, email="b@51talk.com"),
                _row("C")]
    targets = r.reminder_targets(overview)["dingtalk"]
    assert [m["crm"] for m in targets] == ["A"]
    picked = r.selected_dingtalk_targets(overview, targets, {"A", "B", "C"})
    assert [m["crm"] for m in picked] == ["A"]


def test_nothing_ticked_selects_nobody():
    overview = [_row("A", email="a@51talk.com")]
    targets = r.reminder_targets(overview)["dingtalk"]
    assert r.selected_dingtalk_targets(overview, targets, set()) == []


def test_selected_rows_carry_the_reminder_count():
    overview = [_row("A", email="a@51talk.com", remind=2)]
    targets = r.reminder_targets(overview)["dingtalk"]
    picked = r.selected_dingtalk_targets(overview, targets, {"A"})
    assert picked[0]["open_cases"] == 2


def test_target_rows_carry_the_reminder_count_not_the_open_count():
    t = r.reminder_targets(OVERVIEW)
    assert {m["crm"]: m["open_cases"] for m in t["links"]} == {"A": 1, "C": 1, "E": 4}


def test_counts_and_recipients_agree():
    t = r.reminder_targets(OVERVIEW)
    assert sum(m["open_cases"] for m in t["links"]) == sum(r.remind_count(m) for m in OVERVIEW)
    assert len(t["email"]) + len(t["no_email"]) == len(t["links"])
    assert all(r.remind_count(m) > 0 for k in t for m in t[k])


def test_the_overview_rows_are_not_changed():
    before = [dict(m) for m in OVERVIEW]
    r.reminder_targets(OVERVIEW)
    r.with_remind_count(OVERVIEW[0])
    assert OVERVIEW == before


@pytest.mark.parametrize("value", [None, "3", -1, 2.5])
def test_a_missing_or_malformed_count_reminds_nobody(value):
    row = {**_tl("X", 3, 0, email="x@test.invalid"), "remind_cases": value}
    assert r.remind_count(row) == 0
    assert r.reminder_targets([row])["links"] == []
    no_field = {k: v for k, v in row.items() if k != "remind_cases"}
    assert r.remind_count(no_field) == 0


def test_with_remind_count_keeps_everything_else():
    m = r.with_remind_count(OVERVIEW[0])
    assert m == {**OVERVIEW[0], "open_cases": 1}


def test_with_remind_count_is_idempotent():
    # the senders re-apply it to whatever row they get, so applying it twice must change nothing
    once = r.with_remind_count(OVERVIEW[0])
    assert r.with_remind_count(once) == once
