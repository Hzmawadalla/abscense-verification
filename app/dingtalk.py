"""DingTalk dispatch of a TL's verification link, as a 1:1 chat message from the app's robot.

Two delivery paths, both addressed to one person by DingTalk userid:

  robot (the default)
      POST https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend
      header x-acs-dingtalk-access-token: <token>
      body   {"robotCode": <AppKey>, "userIds": [...], "msgKey": "sampleActionCard",
              "msgParam": "<json string>"}
      Lands as a normal 1:1 chat message from the app's robot. Max 20 userids per call.

  work_notification (the original behaviour, kept working)
      POST https://oapi.dingtalk.com/topapi/message/corpconversation/asyncsend_v2
      body   {"agent_id": <AgentId>, "userid_list": "...", "msg": <action_card>}
      Lands in DingTalk's 工作通知 tab.

Both need the same access token (GET /gettoken?appkey&appsecret, cached ~2h).

`send_mode` picks the path:
  "robot"             robot chat only (the default)
  "work_notification" 工作通知 only
  "auto"              robot chat first, 工作通知 if the robot call fails; the returned dict's
                      "channel" says which one carried it. Opt-in: a robot call that failed only on
                      the response (DingTalk accepted it, the network dropped the reply) would be
                      delivered twice in this mode.

The API response is the record. batchSend answers with a processQueryKey plus the userids it did
NOT deliver to (invalidStaffIdList, filteredStaffIdList, flowControlledStaffIdList); any non-empty
list raises DingTalkUndeliverable naming those userids, so the caller records a failed notification
with a real reason instead of a false "sent".

The HTTP transport is injectable so message building, chunking, response checking and token caching
are unit-testable without network. Configure DINGTALK_APP_KEY / DINGTALK_APP_SECRET /
DINGTALK_AGENT_ID in Streamlit secrets (robotCode is the AppKey), and DINGTALK_SEND_MODE to choose
the path; unset means "robot"."""
import json
import time

BASE = "https://oapi.dingtalk.com"
ROBOT_BASE = "https://api.dingtalk.com"
TITLE = "考勤确认 · Attendance Verification"
BUTTON = "Open verification"
ROBOT_MSG_KEY = "sampleActionCard"
MAX_USERIDS_PER_CALL = 20
SEND_MODES = ("robot", "work_notification", "auto")
DEFAULT_SEND_MODE = "robot"
# A 51Talk DingTalk userid is the work email's local part (hazemawadalla@51talk.com ->
# hazemawadalla). Only these domains are used for the email fallback below.
USERID_DOMAINS = ("51talk.com",)


class DingTalkError(RuntimeError):
    pass


class DingTalkUndeliverable(DingTalkError):
    """DingTalk answered, but not everyone got the message (invalid, filtered or flow-controlled
    userid). Retrying the same person on the other path would not help, so "auto" mode does not
    fall back on this; it is the caller's signal to record the failure and map the userid by hand."""


def send_mode_from(value) -> str:
    """The configured send mode (DINGTALK_SEND_MODE in Streamlit secrets or the environment).

    Unset means the default, "robot". An unknown value raises ValueError so the app can say so
    instead of quietly sending down a path nobody asked for."""
    mode = str(value).strip().lower() if value else DEFAULT_SEND_MODE
    if mode not in SEND_MODES:
        raise ValueError(f"unknown DingTalk send mode {mode!r}; use one of {', '.join(SEND_MODES)}")
    return mode


def userid_from_email(email, domains=USERID_DOMAINS) -> str:
    """FALLBACK DingTalk userid for a TL who has no entry in config/tl_dingtalk.json.

    The company's DingTalk userid is the work email's local part, lowercased
    (hazemawadalla@51talk.com -> hazemawadalla). An explicit mapping always wins over this; see
    resolve_userid. Returns "" when there is no company work address to derive from, so an unknown
    TL stays unmapped instead of being sent a link at a guessed id."""
    email = (email or "").strip().lower()
    local, _, domain = email.partition("@")
    allowed = {d.strip().lower() for d in domains}
    if not local or not domain or domain not in allowed:
        return ""
    return local


def resolve_userid(mgr):
    """(userid, source) for a managers_overview row.

    source is "mapping" when config/tl_dingtalk.json has an entry for the TL, "derived" for the
    FALLBACK from the work email, and "" with an empty userid when neither applies."""
    explicit = (mgr.get("dingtalk_userid") or "").strip()
    if explicit:
        return explicit, "mapping"
    derived = userid_from_email(mgr.get("email"))
    if derived:
        return derived, "derived"
    return "", ""


def _link_markdown(name, case_count) -> str:
    who = name or "there"
    return (f"Hi {who},\n\n"
            f"You have **{case_count}** attendance case(s) awaiting your confirmation.\n\n"
            f"Please review and submit before the period closes.")


def link_action_card(name: str, link: str, case_count: int) -> dict:
    """The work-notification actionCard body with a single button opening the TL's unique link."""
    return {
        "msgtype": "action_card",
        "action_card": {
            "title": TITLE,
            "markdown": _link_markdown(name, case_count),
            "single_title": BUTTON,
            "single_url": link,
        },
    }


def link_msg_param(name: str, link: str, case_count: int) -> dict:
    """The robot-chat equivalent: msgParam for msgKey "sampleActionCard". Same title, markdown,
    button label and link as the work-notification card."""
    return {
        "title": TITLE,
        "text": _link_markdown(name, case_count),
        "singleTitle": BUTTON,
        "singleURL": link,
    }


class DingTalkClient:
    def __init__(self, app_key, app_secret, agent_id, http=None, base=BASE, robot_base=ROBOT_BASE,
                 clock=time.time, send_mode=DEFAULT_SEND_MODE):
        if send_mode not in SEND_MODES:
            raise ValueError(f"unknown DingTalk send mode {send_mode!r}; use one of {SEND_MODES}")
        self.app_key = app_key
        self.app_secret = app_secret
        self.agent_id = agent_id
        self.base = base
        self.robot_base = robot_base
        self.clock = clock
        self.send_mode = send_mode
        self._http = http
        self._token = None
        self._token_exp = 0.0

    def _session(self):
        if self._http is None:
            import requests
            self._http = requests
        return self._http

    def access_token(self) -> str:
        now = self.clock()
        if self._token and now < self._token_exp - 60:
            return self._token
        r = self._session().get(f"{self.base}/gettoken",
                                params={"appkey": self.app_key, "appsecret": self.app_secret})
        data = r.json()
        if data.get("errcode"):
            raise DingTalkError(f"gettoken failed: {data}")
        self._token = data["access_token"]
        self._token_exp = now + data.get("expires_in", 7200)
        return self._token

    # ---------------------------------------------------------------- robot chat (1:1)
    @staticmethod
    def _robot_response(r) -> dict:
        """The batchSend response, or DingTalkError if any addressee did not get the message."""
        status = getattr(r, "status_code", None)
        try:
            data = r.json()
        except Exception:  # noqa: BLE001 - an unreadable body is a failed send, never a success
            raise DingTalkError(f"batchSend returned no JSON body (HTTP {status})")
        if not isinstance(data, dict):
            raise DingTalkError(f"batchSend returned an unexpected body (HTTP {status}): {data!r}")
        if not data.get("processQueryKey") or (status is not None and status >= 400):
            code = data.get("code") or data.get("errcode")
            why = data.get("message") or data.get("errmsg") or data
            raise DingTalkError(f"batchSend failed (HTTP {status}, code {code}): {why}")
        for field, why in (
                ("invalidStaffIdList", "is not a DingTalk userid in this org"),
                ("filteredStaffIdList", "exists but is outside the app's visible range"),
                ("flowControlledStaffIdList",
                 "was flow-controlled by DingTalk and not delivered")):
            undelivered = data.get(field) or []
            if undelivered:
                raise DingTalkUndeliverable(
                    f"batchSend did not deliver to {', '.join(str(u) for u in undelivered)}: "
                    f"each {why} ({field}); processQueryKey={data.get('processQueryKey')}")
        return data

    def send_robot_chat(self, userids, msg_key: str, msg_param: dict) -> dict:
        """One batchSend call (max 20 userids). Returns the response as DingTalk sent it."""
        ids = [userids] if isinstance(userids, str) else list(userids)
        if not ids:
            raise DingTalkError("batchSend: no DingTalk userid to send to")
        if len(ids) > MAX_USERIDS_PER_CALL:
            raise DingTalkError(f"batchSend takes at most {MAX_USERIDS_PER_CALL} userids per call, "
                                f"got {len(ids)}; use send_robot_chat_many() to chunk a batch")
        r = self._session().post(
            f"{self.robot_base}/v1.0/robot/oToMessages/batchSend",
            headers={"x-acs-dingtalk-access-token": self.access_token(),
                     "Content-Type": "application/json"},
            json={"robotCode": self.app_key, "userIds": ids, "msgKey": msg_key,
                  "msgParam": json.dumps(msg_param, ensure_ascii=False)})
        return self._robot_response(r)

    def send_robot_chat_many(self, userids, msg_key: str, msg_param: dict) -> dict:
        """The same robot chat message to any number of userids, 20 per call.

        Returns {"processQueryKeys": [...], "calls": n}. A call that reports undelivered userids
        raises, and the error says how many userids earlier calls already reached, so the caller
        never records a whole batch as sent or failed by mistake."""
        ids = [userids] if isinstance(userids, str) else list(userids)
        if not ids:
            raise DingTalkError("batchSend: no DingTalk userid to send to")
        keys, reached = [], 0
        for i in range(0, len(ids), MAX_USERIDS_PER_CALL):
            chunk = ids[i:i + MAX_USERIDS_PER_CALL]
            try:
                data = self.send_robot_chat(chunk, msg_key, msg_param)
            except DingTalkError as e:
                if reached:
                    raise DingTalkError(f"{e} (earlier calls in this batch already reached "
                                        f"{reached} userid(s))") from e
                raise
            keys.append(data.get("processQueryKey"))
            reached += len(chunk)
        return {"processQueryKeys": keys, "calls": len(keys)}

    # ---------------------------------------------------------------- work notification (工作通知)
    def send_work_notification(self, userid: str, msg: dict) -> dict:
        r = self._session().post(
            f"{self.base}/topapi/message/corpconversation/asyncsend_v2",
            params={"access_token": self.access_token()},
            json={"agent_id": self.agent_id, "userid_list": userid, "msg": msg})
        data = r.json()
        if data.get("errcode"):
            raise DingTalkError(f"asyncsend failed: {data}")
        return data

    # ---------------------------------------------------------------- the TL link, either path
    def _send_link_robot(self, userid: str, name: str, link: str, case_count: int) -> dict:
        data = self.send_robot_chat(userid, ROBOT_MSG_KEY, link_msg_param(name, link, case_count))
        return {**data, "channel": "robot", "provider_message_id": data.get("processQueryKey")}

    def _send_link_work_notification(self, userid: str, name: str, link: str,
                                     case_count: int) -> dict:
        data = self.send_work_notification(userid, link_action_card(name, link, case_count))
        task_id = data.get("task_id")
        return {**data, "channel": "work_notification",
                "provider_message_id": str(task_id) if task_id is not None else None}

    def send_link(self, userid: str, name: str, link: str, case_count: int,
                  mode=None) -> dict:
        """Send one TL their link. Returns DingTalk's response plus "channel" (which path carried it)
        and "provider_message_id" (processQueryKey or task_id)."""
        mode = mode or self.send_mode
        if mode == "work_notification":
            return self._send_link_work_notification(userid, name, link, case_count)
        if mode == "robot":
            return self._send_link_robot(userid, name, link, case_count)
        if mode == "auto":
            try:
                return self._send_link_robot(userid, name, link, case_count)
            except DingTalkUndeliverable:
                raise  # the userid itself is the problem: the work-notification path won't fix it
            except DingTalkError as e:
                resp = self._send_link_work_notification(userid, name, link, case_count)
                resp["fallback_reason"] = str(e)
                return resp
        raise ValueError(f"unknown DingTalk send mode {mode!r}; use one of {SEND_MODES}")
