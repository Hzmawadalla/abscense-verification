"""Contract for the DingTalk client: message shape, both send paths, response checking, chunking,
the email-to-userid fallback, token caching and error handling. No network: every call goes to an
injected fake, and a socket guard fails the test if anything tries to reach out."""
import json
import socket

import pytest

from app.dingtalk import (DingTalkClient, DingTalkError, DingTalkUndeliverable,
                          MAX_USERIDS_PER_CALL, link_action_card, link_msg_param, resolve_userid,
                          send_mode_from, userid_from_email)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **kw):
        raise AssertionError("a DingTalk test tried to open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


TOKEN_OK = {"errcode": 0, "access_token": "T", "expires_in": 7200}
ROBOT_OK = {"processQueryKey": "pqk-1", "invalidStaffIdList": [], "filteredStaffIdList": [],
            "flowControlledStaffIdList": []}


class FakeResp:
    def __init__(self, payload, status_code=200):
        self._p = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self._p, Exception):
            raise self._p
        return self._p


class FakeHttp:
    """Records every call. `send_payload` answers the message POST; a list answers one per call."""

    def __init__(self, token_payload, send_payload):
        self.token_payload = token_payload
        self.send_payload = send_payload
        self.get_calls = 0
        self.post_calls = []

    def get(self, url, params=None):
        self.get_calls += 1
        return FakeResp(self.token_payload)

    def post(self, url, params=None, json=None, headers=None):
        self.post_calls.append({"url": url, "params": params, "json": json, "headers": headers})
        if isinstance(self.send_payload, list):
            return FakeResp(self.send_payload[len(self.post_calls) - 1])
        return FakeResp(self.send_payload)


def _client(http, clock=None, **kw):
    return DingTalkClient("k", "s", 42, http=http, clock=(clock or (lambda: 1000.0)), **kw)


def _robot_calls(http):
    return [c for c in http.post_calls if c["url"].endswith("/v1.0/robot/oToMessages/batchSend")]


def _work_calls(http):
    return [c for c in http.post_calls if c["url"].endswith("/asyncsend_v2")]


# --------------------------------------------------------------------------- message content
def test_action_card_contains_link_and_count():
    msg = link_action_card("Ahmed", "https://app/?t=abc", 3)
    assert msg["msgtype"] == "action_card"
    assert msg["action_card"]["single_url"] == "https://app/?t=abc"
    assert "3" in msg["action_card"]["markdown"]


def test_robot_msg_param_carries_the_same_card():
    card = link_action_card("Ahmed", "https://app/?t=abc", 3)["action_card"]
    param = link_msg_param("Ahmed", "https://app/?t=abc", 3)
    assert param["singleURL"] == card["single_url"]
    assert param["singleTitle"] == card["single_title"]
    assert param["title"] == card["title"]
    assert param["text"] == card["markdown"]


# --------------------------------------------------------------------------- robot path
def test_robot_is_the_default_and_posts_the_expected_body():
    http = FakeHttp(TOKEN_OK, ROBOT_OK)
    out = _client(http).send_link("user123", "Ahmed", "https://app/?t=abc", 2)
    call, = _robot_calls(http)
    assert call["url"] == "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend"
    assert call["headers"]["x-acs-dingtalk-access-token"] == "T"
    body = call["json"]
    assert body["robotCode"] == "k"          # robotCode is the AppKey
    assert body["userIds"] == ["user123"]
    assert body["msgKey"] == "sampleActionCard"
    assert json.loads(body["msgParam"]) == link_msg_param("Ahmed", "https://app/?t=abc", 2)
    assert out["channel"] == "robot"
    assert out["provider_message_id"] == "pqk-1"
    assert not _work_calls(http)


def test_a_robot_send_can_go_to_an_explicit_userid():
    http = FakeHttp(TOKEN_OK, ROBOT_OK)
    out = _client(http).send_link("hazemawadalla", "Hazem", "https://app/?t=x", 1)
    assert _robot_calls(http)[0]["json"]["userIds"] == ["hazemawadalla"]
    assert out["processQueryKey"] == "pqk-1"


@pytest.mark.parametrize("field, value", [
    ("invalidStaffIdList", "ghost"),
    ("filteredStaffIdList", "outsider"),
    ("flowControlledStaffIdList", "flooded"),
])
def test_an_undelivered_userid_raises_and_is_named(field, value):
    payload = {**ROBOT_OK, field: [value]}
    http = FakeHttp(TOKEN_OK, payload)
    with pytest.raises(DingTalkError) as err:
        _client(http).send_link(value, "n", "https://app/?t=x", 1)
    assert value in str(err.value)
    assert field in str(err.value)


def test_an_error_body_without_process_query_key_raises():
    http = FakeHttp(TOKEN_OK, {"code": "invalidParameter", "message": "robotCode is required"})
    with pytest.raises(DingTalkError) as err:
        _client(http).send_link("u", "n", "https://app/?t=x", 1)
    assert "invalidParameter" in str(err.value)


def test_a_400_status_raises():
    http = FakeHttp(TOKEN_OK, {"code": "Forbidden.AccessDenied", "message": "no permission"})
    http.post = lambda url, params=None, json=None, headers=None: FakeResp(
        {"code": "Forbidden.AccessDenied", "message": "no permission"}, status_code=403)
    with pytest.raises(DingTalkError) as err:
        _client(http).send_link("u", "n", "https://app/?t=x", 1)
    assert "403" in str(err.value)


def test_an_unreadable_body_raises_rather_than_counting_as_sent():
    http = FakeHttp(TOKEN_OK, ValueError("not json"))
    with pytest.raises(DingTalkError):
        _client(http).send_link("u", "n", "https://app/?t=x", 1)


def test_a_batch_is_chunked_at_twenty():
    http = FakeHttp(TOKEN_OK, ROBOT_OK)
    ids = [f"u{i}" for i in range(45)]
    out = _client(http).send_robot_chat_many(ids, "sampleActionCard", link_msg_param("n", "l", 1))
    calls = _robot_calls(http)
    assert [len(c["json"]["userIds"]) for c in calls] == [20, 20, 5]
    assert [u for c in calls for u in c["json"]["userIds"]] == ids
    assert out["calls"] == 3 and len(out["processQueryKeys"]) == 3


def test_an_empty_batch_is_refused():
    http = FakeHttp(TOKEN_OK, ROBOT_OK)
    with pytest.raises(DingTalkError):
        _client(http).send_robot_chat_many([], "sampleActionCard", {})
    assert not http.post_calls


def test_one_call_refuses_more_than_twenty():
    http = FakeHttp(TOKEN_OK, ROBOT_OK)
    with pytest.raises(DingTalkError) as err:
        _client(http).send_robot_chat([f"u{i}" for i in range(21)], "sampleActionCard", {})
    assert str(MAX_USERIDS_PER_CALL) in str(err.value)
    assert not http.post_calls


def test_a_failing_chunk_says_how_many_already_went_out():
    bad = {**ROBOT_OK, "invalidStaffIdList": ["u41"]}
    http = FakeHttp(TOKEN_OK, [ROBOT_OK, ROBOT_OK, bad])
    with pytest.raises(DingTalkError) as err:
        _client(http).send_robot_chat_many([f"u{i}" for i in range(45)], "sampleActionCard", {})
    assert "u41" in str(err.value)
    assert "40" in str(err.value)       # the two earlier chunks reached 40 userids


# --------------------------------------------------------------------------- work-notification path
def test_work_notification_path_still_posts_the_old_body():
    http = FakeHttp(TOKEN_OK, {"errcode": 0, "task_id": 99})
    out = _client(http, send_mode="work_notification").send_link(
        "user123", "Ahmed", "https://app/?t=abc", 2)
    call, = _work_calls(http)
    assert call["params"]["access_token"] == "T"
    assert call["json"]["agent_id"] == 42
    assert call["json"]["userid_list"] == "user123"
    assert call["json"]["msg"]["action_card"]["single_url"].endswith("t=abc")
    assert out["task_id"] == 99
    assert out["channel"] == "work_notification"
    assert out["provider_message_id"] == "99"
    assert not _robot_calls(http)


def test_a_work_notification_errcode_raises():
    http = FakeHttp(TOKEN_OK, {"errcode": 40001, "errmsg": "bad agent"})
    with pytest.raises(DingTalkError):
        _client(http, send_mode="work_notification").send_link("u", "n", "l", 1)


# --------------------------------------------------------------------------- auto (fallback) mode
def test_auto_falls_back_to_the_work_notification_when_the_robot_fails():
    http = FakeHttp(TOKEN_OK, {"code": "Forbidden.AccessDenied", "message": "robot off"})
    client = _client(http, send_mode="auto")

    def post(url, params=None, json=None, headers=None):
        http.post_calls.append({"url": url, "params": params, "json": json, "headers": headers})
        if url.endswith("/batchSend"):
            return FakeResp({"code": "Forbidden.AccessDenied", "message": "robot off"})
        return FakeResp({"errcode": 0, "task_id": 7})

    http.post = post
    out = client.send_link("u", "n", "https://app/?t=x", 1)
    assert out["channel"] == "work_notification"
    assert "robot off" in out["fallback_reason"]
    assert len(_robot_calls(http)) == 1 and len(_work_calls(http)) == 1


def test_auto_does_not_fall_back_when_the_userid_itself_is_rejected():
    # A bad userid is bad for both paths: falling back would only produce a second failure.
    http = FakeHttp(TOKEN_OK, {**ROBOT_OK, "invalidStaffIdList": ["ghost"]})
    with pytest.raises(DingTalkUndeliverable):
        _client(http, send_mode="auto").send_link("ghost", "n", "https://app/?t=x", 1)
    assert not _work_calls(http)


def test_auto_does_not_fall_back_when_the_robot_succeeds():
    http = FakeHttp(TOKEN_OK, ROBOT_OK)
    out = _client(http, send_mode="auto").send_link("u", "n", "https://app/?t=x", 1)
    assert out["channel"] == "robot"
    assert not _work_calls(http)


@pytest.mark.parametrize("raw, expected", [
    (None, "robot"),
    ("", "robot"),
    ("robot", "robot"),
    (" AUTO ", "auto"),
    ("Work_Notification", "work_notification"),
])
def test_the_configured_mode_is_normalised(raw, expected):
    assert send_mode_from(raw) == expected


def test_an_unknown_configured_mode_is_refused():
    with pytest.raises(ValueError) as err:
        send_mode_from("chat")
    assert "chat" in str(err.value)


def test_an_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        DingTalkClient("k", "s", 42, http=FakeHttp(TOKEN_OK, ROBOT_OK), send_mode="chat")


# --------------------------------------------------------------------------- token + errors
def test_token_is_cached_across_calls():
    http = FakeHttp(TOKEN_OK, ROBOT_OK)
    c = _client(http)
    c.send_link("u", "n", "l", 1)
    c.send_link("u", "n", "l", 1)
    assert http.get_calls == 1  # token fetched once, reused by both sends


def test_gettoken_errcode_raises():
    http = FakeHttp({"errcode": 40001, "errmsg": "bad secret"}, {})
    with pytest.raises(DingTalkError):
        _client(http).access_token()


# --------------------------------------------------------------------------- userid fallback
@pytest.mark.parametrize("email, expected", [
    ("hazemawadalla@51talk.com", "hazemawadalla"),
    ("HazemAwadalla@51Talk.com ", "hazemawadalla"),
    ("first.last@51talk.com", "first.last"),
    ("someone@gmail.com", ""),          # not a company address: never guessed
    ("hazemawadalla", ""),
    ("", ""),
    (None, ""),
])
def test_userid_from_email(email, expected):
    assert userid_from_email(email) == expected


def test_explicit_mapping_wins_over_the_derived_userid():
    assert resolve_userid({"dingtalk_userid": "mapped", "email": "hazem@51talk.com"}) == (
        "mapped", "mapping")


def test_the_email_fallback_is_used_when_nothing_is_mapped():
    assert resolve_userid({"dingtalk_userid": None, "email": "hazem@51talk.com"}) == (
        "hazem", "derived")


def test_a_row_with_neither_stays_unresolved():
    assert resolve_userid({"dingtalk_userid": None, "email": None}) == ("", "")
