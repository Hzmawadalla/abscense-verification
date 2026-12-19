"""Attendance Verification — Streamlit app (SPEC §2).

Two access layers, routed at entry:
  • TL layer   — opened via unique link  …/?t=<token>  (no login; token is the credential)
  • HRBP layer — per-user email+password (streamlit-authenticator, backed by hrbp_users)

Run locally:  SUPABASE_DB_URL=postgresql://... streamlit run streamlit_app.py
On Streamlit Community Cloud, set SUPABASE_DB_URL (and cookie secrets) in the app's Secrets.
"""
# Deploy marker: 2026-07-12 — force Community Cloud to rebuild onto the Line-Manager mapping.
import hashlib
import io
import logging
import os

import streamlit as st

from app import data, export_gate, ingest_flow, reminders, tl_links
from app.dingtalk import (DingTalkClient, DingTalkError, resolve_userid,
                          send_mode_from)
from app.mailer import SMTPMailer
from app.report import build_links_workbook, reconcile
from app.attachments import (EXPORT_EXPIRES_IN, evidence_columns, filter_by_crm,
                             group_by_case)
from app.storage import StorageClient, object_path, validate_upload
from app.tl_labels import tl_case_line, tl_done_line
from app.effective import UNRESOLVED_STATES
from app.verdicts import (HRBP_OVERRIDE_VERDICTS, PROOF_REQUIRED, VERDICT_LABEL, VERDICTS,
                          blocked_cases, is_blocked, unanswered, verdict_choices)
from app.version import build_stamp
from app import waive_panel
from app.dbconn import UNAVAILABLE_MESSAGE as DB_UNAVAILABLE_MESSAGE, open_connection
from ingestion.config import load_aliases, load_dingtalk_ids
from ingestion.reference import parse_reference_any
from ingestion.summary import UnsafeWorkbookError, ingest_summary

st.set_page_config(page_title="Attendance Verification", page_icon="🗓️", layout="wide")

# Mirror the TL-link encryption key from Streamlit Secrets into the environment so the pure
# security module (no Streamlit dependency) can read it via os.environ.
_enc_key = st.secrets.get("TOKEN_ENC_KEY", os.environ.get("TOKEN_ENC_KEY"))
if _enc_key:
    os.environ["TOKEN_ENC_KEY"] = _enc_key

# VERDICTS (label -> stored enum code) and VERDICT_LABEL (code -> label, incl. retired leave
# codes) live in app/verdicts.py so the CRM-proof gate can be unit-tested without Streamlit.


@st.cache_resource
def get_conn():
    import psycopg
    dsn = st.secrets.get("SUPABASE_DB_URL", os.environ.get("SUPABASE_DB_URL"))
    if not dsn:
        st.error("SUPABASE_DB_URL is not configured (Streamlit Secrets or env).")
        st.stop()
    # autocommit=True so reads/writes never leave an idle-in-transaction session: if the app
    # process is killed (reboot/redeploy), the pooled connection would otherwise linger holding
    # locks and block later writes until statement_timeout. Multi-statement writes that need
    # atomicity use explicit `with conn.transaction()` blocks (see the ingest tab).
    # Bounded connect wait + TCP keepalives (app/dbconn.py): a slow or resuming database now shows
    # a clear message instead of leaving every new visitor on an endless spinner.
    try:
        cn = open_connection(dsn)
    except psycopg.OperationalError:
        st.error(DB_UNAVAILABLE_MESSAGE)
        st.stop()
    # Safety net for any transaction that does linger (e.g. process killed mid-ingest): make the
    # server auto-abort it (and release its locks) quickly instead of holding until the timeout.
    cn.execute("set idle_in_transaction_session_timeout = '30s'")
    return cn


def conn():
    c = get_conn()
    try:  # revive a dropped idle connection (Supabase closes idle sockets)
        c.execute("select 1")
    except Exception:
        get_conn.clear()
        c = get_conn()
    return c


def dingtalk_client():
    ak = st.secrets.get("DINGTALK_APP_KEY", os.environ.get("DINGTALK_APP_KEY"))
    sk = st.secrets.get("DINGTALK_APP_SECRET", os.environ.get("DINGTALK_APP_SECRET"))
    ag = st.secrets.get("DINGTALK_AGENT_ID", os.environ.get("DINGTALK_AGENT_ID"))
    if not (ak and sk and ag):
        return None
    # Which DingTalk pipe carries a TL link: "robot" (default, a 1:1 chat from the app's robot),
    # "work_notification" (the old 工作通知 tab) or "auto" (robot, falling back to 工作通知).
    try:
        mode = send_mode_from(st.secrets.get("DINGTALK_SEND_MODE")
                              or os.environ.get("DINGTALK_SEND_MODE"))
    except ValueError as e:
        st.warning(f"{e} Sending as a 1:1 robot chat; fix DINGTALK_SEND_MODE to choose the path.")
        mode = "robot"
    return DingTalkClient(ak, sk, ag, send_mode=mode)


def storage_client():
    url = st.secrets.get("SUPABASE_URL", os.environ.get("SUPABASE_URL"))
    key = st.secrets.get("SUPABASE_SERVICE_ROLE_KEY", os.environ.get("SUPABASE_SERVICE_ROLE_KEY"))
    if not (url and key):
        return None
    return StorageClient(url, key)


def mailer_client():
    host = st.secrets.get("SMTP_HOST", os.environ.get("SMTP_HOST"))
    user = st.secrets.get("SMTP_USER", os.environ.get("SMTP_USER"))
    pw = st.secrets.get("SMTP_PASSWORD", os.environ.get("SMTP_PASSWORD"))
    sender = st.secrets.get("MAIL_FROM", os.environ.get("MAIL_FROM"))
    if not (host and user and pw and sender):
        return None
    port = st.secrets.get("SMTP_PORT", os.environ.get("SMTP_PORT", "587"))
    reply_to = st.secrets.get("MAIL_REPLY_TO", os.environ.get("MAIL_REPLY_TO"))
    return SMTPMailer(host, port, user, pw, sender, reply_to=reply_to)


def send_tl_link(c, client, mgr, base):
    """Rotate a link and DM it to the TL over DingTalk; record the attempt either way. The count
    sent and recorded is always the reminder count (app.reminders), whatever row is passed.

    The userid is the TL's config/tl_dingtalk.json entry, or (FALLBACK) one derived from their work
    email, so an unmapped TL is still reached. A userid DingTalk rejects comes back in the send's
    invalidStaffIdList and is recorded here as a failed notification naming it. Returns
    (ok, error, link_issued, channel)."""
    mgr = reminders.with_remind_count(mgr)
    token, issued = data.issue_manager_link(c, mgr["id"])
    link = f"{base}/?t={token}"
    userid, _source = resolve_userid(mgr)
    try:
        if not userid:
            raise DingTalkError("no DingTalk userid: no config/tl_dingtalk.json entry and no "
                                "51talk.com work email to derive one from")
        resp = client.send_link(userid, mgr["name"], link, mgr["open_cases"])
        provider_id = resp.get("provider_message_id") or resp.get("task_id")
        data.record_notification(c, mgr["id"], "dingtalk", mgr["open_cases"], "sent",
                                 provider_message_id=str(provider_id) if provider_id else None)
        return True, None, issued, resp.get("channel")
    except Exception as e:  # noqa: BLE001 — surface any dispatch failure, never silently drop
        data.record_notification(c, mgr["id"], "dingtalk", mgr["open_cases"], "failed", error=str(e))
        return False, str(e), issued, None


def send_dingtalk_batch(c, client, mgrs, base) -> str:
    """Send each TL their link over DingTalk, recording every attempt, and describe the batch in one
    line: sent, failed, links newly issued, and any that had to go out as a work notification."""
    sent = fail = issued = fallbacks = 0
    for mgr in mgrs:
        ok, _, new, channel = send_tl_link(c, client, mgr, base)
        sent += ok
        fail += (not ok)
        issued += new
        fallbacks += bool(ok and channel == "work_notification" and client.send_mode == "auto")
    return (f"DingTalk ({client.send_mode}): sent {sent}, failed {fail}."
            + (f" {issued} TL link(s) were newly issued (the previous link stopped working)."
               if issued else "")
            + (f" {fallbacks} went out as a work notification instead of a robot chat."
               if fallbacks else ""))


def send_tl_email(c, mailer, mgr, base, smtp=None):
    """Rotate a link and email it to the TL; record the attempt either way. Pass an open `smtp`
    session to reuse one connection across a batch. The count sent and recorded is always the
    reminder count (app.reminders), whatever row is passed."""
    mgr = reminders.with_remind_count(mgr)
    token, issued = data.issue_manager_link(c, mgr["id"])
    link = f"{base}/?t={token}"
    try:
        mailer.send_link(mgr["email"], mgr["name"], link, mgr["open_cases"], smtp=smtp)
        data.record_notification(c, mgr["id"], "email", mgr["open_cases"], "sent")
        return True, None, issued
    except Exception as e:  # noqa: BLE001 — surface any dispatch failure, never silently drop
        data.record_notification(c, mgr["id"], "email", mgr["open_cases"], "failed", error=str(e))
        return False, str(e), issued


# ============================================================ TL LAYER (token link)
def render_tl(token: str):
    c = conn()
    access = data.tl_access(c, token)
    if access.status == "expired":           # nothing about the TL, team or cases is shown
        st.error(tl_links.EXPIRED_MESSAGE)
        return
    if access.status != "ok":
        st.error(tl_links.INVALID_MESSAGE)
        return
    mgr = access.manager

    st.title("Attendance Verification")
    st.caption(f"Team Leader: **{mgr['name'] or mgr['crm']}** — please confirm each flagged day for your team.")

    thanks = st.session_state.pop("tl_thanks", None)  # set on the previous run, survives the rerun
    if thanks:
        parts = (mgr["name"] or mgr["crm"] or "").split()
        first = parts[0] if parts else ""
        st.success(f"✅ Thanks, {first}! Your submission has been recorded." if first
                   else "✅ Thanks for your submission!")
        st.caption(thanks)

    rejected = st.session_state.pop("tl_rejected", None)  # unproven Present days, survives the rerun
    if rejected:
        st.error(rejected)

    still_open = st.session_state.pop("tl_unanswered", None)  # never answered, survives the rerun
    if still_open:
        st.warning(still_open)

    cases = data.tl_cases_for_manager(c, mgr)    # TL-safe rows: approved labels only
    pending = [cs for cs in cases if cs["status"] == "open"]        # not yet validated — editable
    done = [cs for cs in cases if cs["status"] == "manager_responded"]  # validated once — locked
    if not cases:
        st.success("You're all caught up — no open cases. Thank you!")
        return

    if pending:
        st.write(f"**{len(pending)}** case(s) awaiting your confirmation. "
                 "Each can be submitted **once** — review carefully before submitting.")
        st.info("Marking a day **Present** requires a screenshot of that employee's CRM calls "
                "for the day. **Absent** needs no attachment.")
        sc = storage_client()
        if sc is None:
            st.error("Attachments are unavailable right now, so days cannot be marked Present. "
                     "Please contact HR before submitting.")
        # Deliberately NOT an st.form: form widgets don't rerun on change, so the "upload a
        # screenshot" alert below could never appear until submit. Plain widgets rerun the script
        # on every edit, which is what makes the warning live. Values are read back from the
        # widgets on the run where "Submit all" is pressed.
        choices, gate = {}, {}
        for cs in pending:
            st.markdown(tl_case_line(cs))
            col1, col2 = st.columns([1, 2])
            verdict = col1.selectbox("Verdict", verdict_choices(), key=f"v{cs['id']}")
            comment = col2.text_input("Comment (optional)", key=f"c{cs['id']}")
            upl = col2.file_uploader("CRM calls screenshot — required to mark Present",
                                     type=["png", "jpg", "jpeg", "pdf"], key=f"f{cs['id']}")
            code = VERDICTS.get(verdict)  # None while the case is still on the placeholder
            has_proof = upl is not None and sc is not None
            if is_blocked(code, has_proof):  # same rule the submit gate applies — never diverges
                st.error("⚠️ **Please upload a screenshot of the employee's CRM Call Duration for "
                         "that day** — otherwise this employee will be considered **Absent**.")
            choices[cs["id"]] = (code, comment, upl)
            gate[cs["id"]] = (code, has_proof)
            st.divider()

        if st.button("Submit all", type="primary"):
            actor = data.tl_actor(mgr)
            # Gate first, write second. A Present verdict without a CRM screenshot behind it is
            # never submitted, so the case stays 'open' and the TL can attach proof and resubmit
            # on this same link. dict (not set) to keep the blocked order stable.
            blocked = dict.fromkeys(blocked_cases(gate))
            skipped = dict.fromkeys(unanswered(gate))  # never answered — not a rejection
            ok = stale = files = 0
            for cid, (ms, cm, upl) in choices.items():
                if cid in blocked or cid in skipped:
                    continue
                if upl is not None and sc is not None:
                    # Store the proof BEFORE the verdict: submit_verdict closes the case one-way,
                    # so a failure here must not leave it locked without evidence.
                    try:
                        validate_upload(upl.type, upl.size)
                        path = sc.upload(object_path(cid, upl.name), upl.getvalue(), upl.type)
                        data.add_attachment(c, cid, path, upl.name, upl.type, upl.size)
                        files += 1
                    except Exception as e:  # noqa: BLE001 — show the TL why an attachment didn't stick
                        if ms in PROOF_REQUIRED:
                            blocked[cid] = None  # unproven Present — leave it open
                            continue
                        # Never show the raw error to a TL; the detail goes to the server log.
                        logging.getLogger(__name__).warning("TL attachment failed for case %s: %s",
                                                            cid, e)
                        st.warning("The attachment for one case could not be saved. Your answer "
                                   "was still recorded; contact HR if they need the file.")
                if not data.submit_verdict(c, cid, ms, None, cm, actor):
                    stale += 1  # already validated or closed since the page loaded
                    continue
                ok += 1
            by_id = {cs["id"]: cs for cs in pending}

            def name_lines(ids):
                return "\n".join(f"- **{by_id.get(i, {}).get('employee_name', i)}** — "
                                 f"{by_id.get(i, {}).get('work_date', '')}" for i in ids)

            if blocked:
                st.session_state["tl_rejected"] = (
                    "**Not saved — a CRM calls screenshot is required to mark someone Present.** "
                    "These days are still open; attach the screenshot and submit again:\n"
                    + name_lines(blocked))
            if skipped:
                st.session_state["tl_unanswered"] = (
                    "**You haven't answered these yet.** Choose Present or Absent for each, then "
                    "submit again:\n" + name_lines(skipped))
            msg = f"Saved {ok} response(s)."
            msg += f" {files} attachment(s)." if files else ""
            msg += f" {stale} were already submitted or closed." if stale else ""
            if ok or stale:
                st.session_state["tl_thanks"] = msg  # shown after the rerun (top of render_tl)
                st.rerun()
            # Nothing landed — skip the rerun so the notices and the TL's own picks stay on
            # screen instead of being cleared by a fresh page.
            rejected_now = st.session_state.pop("tl_rejected", None)
            if rejected_now:
                st.error(rejected_now)
            unanswered_now = st.session_state.pop("tl_unanswered", None)
            if unanswered_now:
                st.warning(unanswered_now)
    else:
        st.success("You've validated all your cases — thank you!")

    if done:
        st.divider()
        st.subheader("✓ Already submitted (locked)")
        st.caption("These are locked to one submission each — contact HR if a correction is needed.")
        for cs in done:
            st.markdown(tl_done_line(cs))


# ============================================================ HRBP LAYER (login)
def hrbp_authenticator():
    import streamlit_authenticator as stauth
    creds = data.hrbp_credentials(conn())
    if not creds["usernames"]:
        st.warning("No HRBP users exist yet. Create the first one with tools/create_hrbp.py.")
        st.stop()
    cookie = st.secrets.get("AUTH_COOKIE_KEY", os.environ.get("AUTH_COOKIE_KEY", "change-me"))
    return stauth.Authenticate(creds, "attendance_auth", cookie, cookie_expiry_days=1)


def override_layers(r) -> list[str]:
    """The four layers of one case for HRBP, as markdown bullets: Original, TL, Override, Effective."""
    current = r["active_raw"] or ("blank" if r["active_bucket"] == "blank" else "—")
    tl = VERDICT_LABEL.get(r["manager_status"], r["manager_status"] or "—")
    override = (VERDICT_LABEL.get(r["final_status"], r["final_status"])
                if r.get("hrbp_override_at") else "—")
    return [f"- **Original:** {r['source_status'] or '—'} (current source: {current})",
            f"- **TL response:** {tl} · TL comment: {r['manager_comment'] or '—'}",
            f"- **HRBP override:** {override}",
            f"- **Effective:** **{r['effective_status']}** (decided by {r['effective_source']})"
            + (" · ⚠️ needs review: the source changed" if r["needs_review"] else "")]


def _show_reconcile_summary(result):
    """What the export actually did: written vs kept vs missing, not just a case count."""
    st.success(f"**{result.overwritten}** cell(s) updated to the final verdict "
               f"(period {result.period.replace('_to_', ' → ')}).")
    if result.skipped_not_absent:
        st.info(f"**{result.skipped_not_absent}** case(s) kept HR's value — the cell is no longer "
                "Absent / No Show (e.g. a leave was approved since). See *Overwritten?* in Changes.")
    if result.not_in_workbook:
        st.warning(f"**{result.not_in_workbook}** case(s) in this period have no row or column in "
                   "this file — listed in Changes as *not in workbook*.")
    if result.other_period:
        st.caption(f"{result.other_period} closed case(s) from other periods were left out.")
    if result.unresolved:
        st.warning(f"⚠️ **{result.unresolved}** unresolved case(s) in this period — nobody has "
                   f"decided them yet. **{result.pending_marked}** Absent / No Show cell(s) now read "
                   "**Pending** (never Absent); the rest are listed in Changes with After = Pending.")
    if result.blank_cells:
        st.info(f"ℹ️ **{result.blank_cells}** empty cell(s) in this file (CRM rows × date "
                "columns) — left blank, never counted as Absent. Some are normal (before a join "
                "date, after an exit); check any that should hold attendance.")
    if result.other_period and not (result.overwritten or result.skipped_not_absent
                                    or result.not_in_workbook or result.unresolved):
        st.warning("No closed case falls inside this file's dates — check the Year, or that this "
                   "is the right period's workbook.")


def render_hrbp():
    authenticator = hrbp_authenticator()
    authenticator.login(location="main")
    status = st.session_state.get("authentication_status")
    if status is False:
        st.error("Incorrect email or password.")
        return
    if status is None:
        st.info("Please log in to access the HRBP dashboard.")
        return

    actor = f"hrbp:{st.session_state.get('username')}"
    with st.sidebar:
        st.write(f"Signed in as **{st.session_state.get('name')}**")
        authenticator.logout("Log out", "sidebar")
        # Which commit this container is serving — compare against `git rev-parse --short
        # origin/master` to tell a current deploy from a warm container running stale code.
        st.caption(build_stamp())

    tab_dash, tab_ingest, tab_exc, tab_links, tab_close, tab_export, tab_uploads = st.tabs(
        ["📋 Dashboard", "⬆️ Ingest", "⚠️ Exceptions", "🔗 TL links", "🔒 Period close",
         "📤 Export", "🗂️ Uploads"])
    c = conn()

    with tab_dash:
        counts = data.counts_by_status(c)
        m = st.columns(3)
        m[0].metric("Open", counts.get("open", 0))
        m[1].metric("Responded", counts.get("manager_responded", 0))
        m[2].metric("Closed", counts.get("closed", 0))
        status_filter = st.selectbox("Show", ["manager_responded", "open", "closed", "(all)",
                                              "(needs review)", "(undecided)"],
                                     help="(undecided) = Pending or Review required, including "
                                          "cases the old period close stored as Absent.")
        st.caption("Cases the old period close (before 2026-10) stored as Absent count as "
                   "**Closed** above but read **Pending**: they are not on the TL link, so only an "
                   "HRBP Override decides them. Use *(undecided)* to list them.")
        listed = None if status_filter.startswith("(") else status_filter
        rows = data.list_cases(c, status=listed)
        if status_filter == "(needs review)":
            rows = [r for r in rows if r["needs_review"]]
        elif status_filter == "(undecided)":
            rows = [r for r in rows if r["effective_status"] in UNRESOLVED_STATES]
        review_n = sum(1 for r in rows if r["needs_review"])
        if review_n:
            st.warning(f"⚠️ {review_n} case(s) shown need HRBP review: a newer upload changed or no "
                       "longer flags the day. Nothing was voided — decide them with an override.")

        # Search by CRM, never by name — names collide and re-spell; the CRM is the stable key.
        crm_q = st.text_input("Search by CRM", placeholder="e.g. EGLP-hamedem",
                              help="Case-insensitive; matches any part of the CRM.")
        rows = filter_by_crm(rows, crm_q)

        # Evidence counts come from ONE query and are always shown. Links are not: signing is an
        # HTTP round-trip per file, so a page with hundreds of rows only signs when asked.
        by_case = group_by_case(data.attachments_for_cases(c, [r["id"] for r in rows]))
        with_files = [r for r in rows if by_case.get(r["id"])]
        sc_view = storage_client()

        cols = st.columns([2, 3])
        if sc_view is None:
            cols[0].caption("⚠️ Storage not configured — links unavailable.")
        elif cols[0].button(f"🔗 Prepare links ({len(with_files)} with evidence)",
                            disabled=not with_files):
            signed, failed = {}, 0
            for r in with_files:
                path = by_case[r["id"]][0]["storage_path"]
                try:
                    signed[path] = sc_view.signed_url(path, expires_in=EXPORT_EXPIRES_IN)
                except Exception:  # noqa: BLE001 — one unsignable file must not lose the rest
                    failed += 1
            st.session_state["evidence_links"] = signed
            if failed:
                st.warning(f"{failed} file(s) could not be signed.")
        links = st.session_state.get("evidence_links", {})
        if links:
            cols[1].caption(f"🔗 {len(links)} link(s) ready — valid 7 days. "
                            "Use the ⬇ icon on the table to download the list.")

        table = evidence_columns(rows, by_case, links)
        st.dataframe(table, use_container_width=True, hide_index=True,
                     column_config={
                         "screenshot": st.column_config.LinkColumn(
                             "Screenshot", display_text="open",
                             help="TL's CRM-calls proof. Press 'Prepare links' to fill this in."),
                         "evidence": st.column_config.NumberColumn(
                             "Files", help="Screenshots attached by the TL."),
                         "employee_crm": st.column_config.TextColumn("CRM"),
                         "source_status": st.column_config.TextColumn(
                             "Original (flagged)", help="The cell text the case was created from."),
                         "active_raw": st.column_config.TextColumn(
                             "Current source", help="The newest upload's cell for this day."),
                         "manager_status": st.column_config.TextColumn("TL response"),
                         "final_status": st.column_config.TextColumn("Final (stored)"),
                         "effective_status": st.column_config.TextColumn(
                             "Effective", help="HRBP Override > TL Response > Original Attendance."),
                         "effective_source": st.column_config.TextColumn("Decided by"),
                         "needs_review": st.column_config.CheckboxColumn("Needs review"),
                         "active_bucket": None, "active_status": None,
                     })
        st.caption("A case with more than one file links to the first — **Files** shows the total.")

        st.subheader("HRBP Override (optional)")
        st.caption("TL verdicts finalize automatically — use this to correct a case, or to decide "
                   "one that is still Pending or needs review.")
        overridable = data.list_cases(c)
        if overridable:
            label = {f"{r['employee_name']} · {r['employee_crm']} · {r['work_date']} · "
                     f"effective: {r['effective_status']}"
                     + (" · ⚠️ review" if r["needs_review"] else ""): r
                     for r in overridable}
            pick = st.selectbox("Case", list(label))
            r = label[pick]
            st.markdown("\n".join(override_layers(r)))
            if r.get("hrbp_override_at"):
                st.write(f"HRBP Override by **{r['hrbp_override_by']}** at "
                         f"{r['hrbp_override_at']:%Y-%m-%d %H:%M} — {r['hrbp_override_note'] or '—'}")
            sc = storage_client()

            def _file_line(a, suffix=""):
                if sc:
                    try:
                        st.markdown(f"📎 [{a['filename']}]({sc.signed_url(a['storage_path'])}){suffix}")
                    except Exception as e:  # noqa: BLE001
                        st.caption(f"📎 {a['filename']}{suffix} (link error: {e})")
                else:
                    st.caption(f"📎 {a['filename']}{suffix} (storage not configured)")

            for a in data.list_attachments(c, r["id"]):
                _file_line(a)
            voided = [a for a in data.list_attachments(c, r["id"], include_voided=True)
                      if a["voided_at"]]
            if voided:
                with st.expander(f"Voided evidence ({len(voided)}) — audit history"):
                    for a in voided:
                        _file_line(a, f" · voided {a['voided_at']:%Y-%m-%d} by {a['voided_by']}")
            ov = st.selectbox("Override to", list(HRBP_OVERRIDE_VERDICTS.keys()), key="ov")
            ovc = st.text_input("Reason (required for override)", key="ovc")
            if st.button("Override"):
                if not ovc.strip():
                    st.error("Override requires a reason.")
                else:
                    try:
                        data.close_case(c, r["id"], actor,
                                        final_status=HRBP_OVERRIDE_VERDICTS[ov], comment=ovc)
                    except ValueError:
                        st.error("That override value is not supported.")
                    else:
                        st.success("HRBP Override saved.")
                        st.rerun()
        else:
            st.caption("No cases yet.")

    with tab_ingest:
        st.write("Upload this period's workbooks to create verification cases. The **HC** and "
                 "**Structure** tabs come from the HR export; the **Summary Report** tab comes from "
                 "the attendance tool. If you have one combined workbook, upload it in either box.")
        st.caption("⚠️ Fix TL mapping in **Structure** (and clear Exceptions) *before* sending links — "
                   "a case's TL is set when it's created and won't change on re-ingest.")
        ref_up = st.file_uploader("Reference workbook — HC + Structure tabs (.xlsx)",
                                  type=["xlsx"], key="ref_wb")
        att_up = st.file_uploader("Attendance report — Summary Report tab (.xlsx)",
                                  type=["xlsx"], key="att_wb")
        year = st.number_input(
            "Year of the FIRST date column", 2024, 2100, 2026,
            help="The year of the left-most date column. A 15-Dec → 14-Jan sheet rolls into the next "
                 "year automatically — enter the December year. You will see the resolved dates "
                 "before anything is loaded.")
        st.caption("Step 1: **Parse** (nothing is saved) → Step 2: check the resolved dates → "
                   "Step 3: **Confirm & load**.")
        ref_bytes = ref_up.getvalue() if ref_up else None
        att_bytes = (att_up or ref_up).getvalue() if (att_up or ref_up) else None
        current_key = ingest_flow.preview_key(ref_bytes, att_bytes, year)
        pending = st.session_state.get("ingest_preview")
        if pending and pending["key"] != current_key:      # file or year changed: stale preview
            st.session_state.pop("ingest_preview", None)
            pending = None

        if st.button("Parse", type="primary"):
            st.session_state.pop("ingest_preview", None)
            pending = None
            if not (ref_up or att_up):
                st.warning("Upload at least one workbook.")
                st.stop()
            ref_src = ref_up or att_up      # single combined workbook → use it for both
            att_src = att_up or ref_up

            def _save(uploaded):
                path = f"/tmp/{uploaded.name}"
                with open(path, "wb") as f:
                    f.write(uploaded.getbuffer())
                return path

            ref_path = _save(ref_src)
            att_path = ref_path if att_src is ref_src else _save(att_src)

            try:
                ref = parse_reference_any(ref_path, aliases=load_aliases())
            except KeyError as e:
                st.error(f"The reference workbook is missing a required tab ({e}). It must contain "
                         "**HC** and **Structure** sheets (from the HR export).")
                st.stop()
            try:
                res = ingest_summary(att_path, ref, year=int(year))
            except UnsafeWorkbookError as e:
                st.error(f"This attendance workbook can't be loaded safely: {e}")
                st.stop()
            except (KeyError, ValueError) as e:
                st.error(f"The attendance workbook can't be parsed ({e}). It must contain a "
                         "**Summary Report** sheet (from the attendance tool).")
                st.stop()
            att_sha = hashlib.sha256(att_src.getvalue()).hexdigest()
            pending = {"key": current_key, "ref": ref, "res": res, "name": att_src.name,
                       "sha": att_sha,
                       "preview": ingest_flow.build_preview(res, ref,
                                                            data.uploads_with_hash(c, att_sha))}
            st.session_state["ingest_preview"] = pending

        if pending:
            st.subheader("Check before loading")
            st.markdown("\n".join(f"- {line}"
                                  for line in ingest_flow.preview_lines(pending["preview"])))
            st.info(f"The Year was entered as **{int(year)}** = the year of the first date column. "
                    "If the dates above are wrong, change the Year (this preview clears) and parse again.")
            col_ok, col_cancel = st.columns(2)
            if col_ok.button("Confirm & load", type="primary"):
                st.session_state.pop("ingest_preview", None)
                try:
                    summary = ingest_flow.load_confirmed(c, pending["ref"], pending["res"],
                                                         pending["name"], actor, pending["sha"])
                except Exception as e:  # noqa: BLE001 — the transaction rolled back; say so
                    logging.getLogger(__name__).exception("ingestion load failed")
                    st.error(f"Nothing was loaded — the database rejected the upload "
                             f"({type(e).__name__}). Please try again or contact support.")
                    st.stop()
                applied = data.set_dingtalk_ids(c, load_dingtalk_ids())
                ref = pending["ref"]
                st.success(f"Loaded {summary.cases} cases, {summary.exceptions} exceptions "
                           f"({ref.stats['mapped_employees']}/{ref.stats['employees']} employees mapped)."
                           + (f" Applied {applied} DingTalk id(s)." if applied else ""))
                d4 = pending["preview"].get("unmapped_no_flags")
                if d4:
                    st.warning(f"{d4} CRM(s) in the sheet are not in HC/Structure and have no "
                               "flagged day — see ⚠️ Exceptions. No absence was recorded for them.")
            if col_cancel.button("Discard"):
                st.session_state.pop("ingest_preview", None)
                st.rerun()

    with tab_exc:
        exc = data.list_exceptions(c, resolved=False)
        actionable = [e for e in exc if e.get("work_date") is not None]  # attendance-day problems
        d4_rows = data.list_unmapped_no_flags(c)
        gaps = sum(1 for e in exc if e.get("work_date") is None
                   and e.get("reason") != data.UNMAPPED_NO_FLAGS)   # HC/Structure gaps (no date)
        st.write(f"**{len(actionable)}** attendance exception(s) to work — the day-level worklist.")
        if gaps:
            st.caption(f"➕ {gaps} reference/'Staff not in Attendance' item(s) (no date) are excluded "
                       "here and exported on the **Staff not in Attendance** sheet in 📤 Export.")
        st.dataframe(actionable, use_container_width=True, hide_index=True)
        if d4_rows:
            st.subheader(f"Not in HC/Structure — no flagged day ({len(d4_rows)})")
            st.caption("These CRMs appear in an attendance sheet but not in HC/Structure, and had no "
                       "flagged day. **This is not an absence and not a missing cell**: their cells "
                       "are stored, no case was created. Add them to HC/Structure if they should be "
                       "verified.")
            st.dataframe(d4_rows, use_container_width=True, hide_index=True)

    with tab_links:
        st.write("Generate each TL's unique link and send it — by **email**, DingTalk, or copy manually.")
        st.caption("🔗 Links are stable — copying, e-mailing, or re-downloading returns the **same** "
                   "link. Only a TL's **Rotate** button issues a new link (and kills the old one).")
        base = st.text_input("App base URL", st.secrets.get("APP_BASE_URL", "https://your-app.streamlit.app"))
        client = dingtalk_client()
        mailer = mailer_client()
        if mailer is None:
            st.info("📧 Email not configured. Add SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD / "
                    "MAIL_FROM to Secrets (e.g. Brevo's SMTP relay) to enable one-click email sending.")
        overview = data.managers_overview(c)
        targets = reminders.reminder_targets(overview)    # one rule for counts and recipients
        emailable, no_email = targets["email"], targets["no_email"]
        held = sum(m["open_cases"] - reminders.remind_count(m) for m in overview)
        if held:
            st.caption(f"ℹ️ {held} open case(s) were left open by a period close: they stay on the "
                       "TL links and on the Dashboard, but reminders below don't count or chase them.")

        bulk = st.columns(2)
        if mailer and bulk[0].button(f"📧 Email links to all TLs with cases to remind ({len(emailable)})",
                                     type="primary", disabled=not emailable):
            sent = fail = issued = 0
            try:
                with mailer.connect() as smtp:  # one login reused for the whole batch
                    for mgr in emailable:
                        ok, _, new = send_tl_email(c, mailer, mgr, base, smtp=smtp)
                        sent += ok
                        fail += (not ok)
                        issued += new
            except Exception as e:  # noqa: BLE001 — mail-server connection/login failure
                st.error(f"Couldn't connect to the mail server — check the SMTP secrets. ({e})")
            else:
                msg = f"Email: sent {sent}, failed {fail}."
                if issued:
                    msg += f" {issued} TL link(s) were newly issued (the previous link stopped working)."
                if no_email:
                    msg += f" {len(no_email)} TL(s) skipped — no email on file."
                (st.success if not fail else st.warning)(msg)
        # DingTalk sending is disarmed by default: current practice is manual link distribution,
        # and one stray click would DM every TL irreversibly. Ticking the box arms the button.
        dt_armed = client is not None and bulk[1].checkbox(
            "Enable DingTalk sending", key="dt_armed",
            help="Off by default. Tick this to arm the bulk DingTalk send, then press the button.")
        derived = [m for m in targets["dingtalk"] if resolve_userid(m)[1] == "derived"]
        if derived:
            bulk[1].caption(f"ℹ️ {len(derived)} TL(s) have no entry in config/tl_dingtalk.json. Their "
                            "link goes to a userid derived from their work email; any that DingTalk "
                            "doesn't recognise is recorded as failed with the userid, so map it by "
                            "hand.")
        if client and bulk[1].button(f"📨 DingTalk to all TLs with cases to remind "
                                     f"({len(targets['dingtalk'])})", disabled=not dt_armed):
            st.success(send_dingtalk_batch(c, client, targets["dingtalk"], base))
        if no_email:
            st.caption(f"⚠️ {len(no_email)} TL with cases to remind have no email on file — use their **Link** "
                       "button to copy and send manually.")

        # Bulk download for manual distribution (mail-merge / copy) — no email or DingTalk needed.
        with_open = targets["links"]
        if st.button(f"⬇️ Prepare all TL links for download ({len(with_open)} with cases to remind)",
                     disabled=not with_open):
            link_rows, issued = [], 0
            for mgr in with_open:
                tok, new = data.issue_manager_link(c, mgr["id"])
                issued += new
                link_rows.append({"name": mgr["name"] or mgr["crm"], "crm": mgr["crm"],
                                  "email": mgr.get("email"), "open_cases": mgr["open_cases"],
                                  "link": f"{base}/?t={tok}"})
            st.session_state["links_xlsx"] = build_links_workbook(link_rows)
            st.session_state["links_n"] = len(link_rows)
            st.session_state["links_issued"] = issued
        if st.session_state.get("links_xlsx"):
            st.download_button(f"⬇️ Download TL_links.xlsx ({st.session_state.get('links_n', 0)} TLs)",
                               data=st.session_state["links_xlsx"], file_name="TL_links.xlsx",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            st.caption("These are the current valid links — preparing again returns the **same** links, "
                       "so re-downloading is safe (an expired link is replaced by a new one).")
            if st.session_state.get("links_issued"):
                st.warning(f"{st.session_state['links_issued']} TL link(s) in this file were newly "
                           "issued — the previous link for those TLs stopped working.")

        # Send to a hand-picked set: tick TLs in the list, then press this button. Each tick is its
        # own widget key, so the ticks survive the rerun this button causes; the count in the label
        # is read from those keys before the rows are drawn.
        dt_targets = {m["id"]: m for m in targets["dingtalk"]}
        if client:
            ticked = {m["id"] for m in overview if st.session_state.get(f"sel{m['id']}")}
            picked = reminders.selected_dingtalk_targets(overview, targets["dingtalk"], ticked)
            st.divider()
            st.write("**Send to selected TLs:** tick the TLs you want in the list below, then press "
                     "this button. Nothing is sent until you press it.")
            if st.button(f"📨 Send DingTalk to selected ({len(picked)})", key="dt_send_selected",
                         disabled=not (dt_armed and picked)):
                st.success(send_dingtalk_batch(c, client, picked, base))
                # Clear the ticks so a second press cannot resend to the same TLs by accident. Safe
                # here: the row checkboxes are drawn further down this run, so their keys are free.
                for mgr in picked:
                    st.session_state[f"sel{mgr['id']}"] = False
            if len(ticked) > len(picked):
                st.caption(f"ℹ️ {len(ticked) - len(picked)} ticked TL(s) are skipped: they have no "
                           "case to remind or no DingTalk userid.")

        for mgr in overview:
            cols = st.columns([0.5, 4, 1, 1, 1, 3])
            can_send = bool(client) and mgr["id"] in dt_targets
            cols[0].checkbox(
                "Select", key=f"sel{mgr['id']}", label_visibility="collapsed",
                disabled=not can_send,
                help=("Include this TL in the selected DingTalk send" if can_send else
                      "Nothing to send: no case to remind, no DingTalk userid, or DingTalk is "
                      "not configured"))
            email = mgr.get("email") or "— no email —"
            due = reminders.remind_count(mgr)
            cols[1].write(f"**{mgr['name'] or mgr['crm']}** · {mgr['open_cases']} open "
                          f"({due} to remind) · {email}")
            if cols[2].button("Link", key=f"gl{mgr['id']}"):
                tok, new = data.issue_manager_link(c, mgr["id"])
                st.session_state[f"link{mgr['id']}"] = f"{base}/?t={tok}"
                if new:
                    st.warning(f"A new link was issued for {mgr['name'] or mgr['crm']} — the "
                               "previous link stopped working.")
            can_email = bool(mailer and mgr.get("email") and due)
            if cols[3].button("Email", key=f"eml{mgr['id']}", disabled=not can_email):
                ok, err, _ = send_tl_email(c, mailer, reminders.with_remind_count(mgr), base)
                st.success(f"Emailed {mgr['name']}.") if ok else st.error(f"Failed: {err}")
            # Rotate is the ONLY action that invalidates an existing link — gated by a confirm box.
            confirm = cols[4].checkbox("↻?", key=f"rotok{mgr['id']}",
                                       help="Rotate = issue a new link and invalidate the current one")
            if cols[4].button("Rotate", key=f"rot{mgr['id']}", disabled=not confirm):
                tok = data.rotate_manager_link(c, mgr["id"])
                st.session_state[f"link{mgr['id']}"] = f"{base}/?t={tok}"
                st.warning(f"Rotated {mgr['name'] or mgr['crm']}'s link — the previous link no longer works.")
            if st.session_state.get(f"link{mgr['id']}"):
                cols[5].code(st.session_state[f"link{mgr['id']}"], language=None)

            # Void a TL's submitted verdicts so they can resubmit on their existing link.
            with st.expander(f"↩︎ Void submitted cases — {mgr['name'] or mgr['crm']}"):
                submitted = data.list_tl_submitted_cases(c, mgr["id"])
                if not submitted:
                    st.caption("Nothing finalized by this TL yet — nothing to void.")
                else:
                    st.caption("Voiding **reopens** the selected days so the leader can resubmit. "
                               "Their answers and screenshots are **kept as audit history** and are "
                               "no longer shown as current evidence. The TL's existing link still "
                               "works — reopened days reappear as pending; use **Email**/**DingTalk** "
                               "above to notify them.")
                    select_all = st.checkbox("Select all", key=f"vall{mgr['id']}")
                    picked = []
                    for cs in submitted:
                        hd = " · ½ day" if cs["is_half_day"] else ""
                        verdict = VERDICT_LABEL.get(cs["manager_status"], cs["manager_status"] or "—")
                        lbl = (f"{cs['employee_name']} · {cs['work_date']} · "
                               f"flagged {cs['source_status']}{hd} → **{verdict}**")
                        checked = st.checkbox(lbl, key=f"vc{cs['id']}")
                        if select_all or checked:
                            picked.append(cs["id"])
                    reason = st.text_input("Reason (required)", key=f"vr{mgr['id']}")
                    ready = bool(picked and reason.strip())
                    if st.button("Void selected — leader can resubmit",
                                 key=f"vbtn{mgr['id']}", disabled=not ready):
                        res = data.reopen_tl_cases(c, picked, actor, reason.strip())
                        msg = f"Reopened {res['reopened']} case(s)."
                        if res["attachments_voided"]:
                            msg += (f" {res['attachments_voided']} file(s) kept as voided "
                                    "evidence.")
                        msg += f" {res['skipped']} skipped (not TL-submitted)." if res["skipped"] else ""
                        msg += " Now resend the link with Email/DingTalk above."
                        st.success(msg)
                        st.rerun()

    with tab_close:
        st.warning("**Period close records the cut-off — it decides nothing.** Every case still "
                   "undecided stays **open** and reads **Pending** (or **Review required** when the "
                   "newest upload no longer flags its day). Nothing is turned into Absent. TLs can "
                   "still answer on their link, and you can still decide any case with an HRBP "
                   "Override. Each still-open case gets a note in its history, so an upload "
                   "whose cases are still open can no longer be removed afterwards.")
        st.caption("Expect Pending cells in the payroll export for anything still undecided.")
        typed = st.text_input("To confirm, type the word  CLOSE  in capitals:")
        if st.button("Close the period now", type="primary", disabled=(typed.strip() != "CLOSE")):
            res = data.close_open_month(c, actor)
            total = res["pending"] + res["kept_for_review"]
            if not total:
                st.success("Period closed — no undecided case left.")
            else:
                st.warning(f"Period closed — **{total}** case(s) are still undecided and stay "
                           f"open: **{res['pending']}** Pending, **{res['kept_for_review']}** "
                           "Review required (the newest upload no longer flags the day). None was "
                           "set to Absent. Decide them on the Dashboard with an HRBP Override.")
        st.divider()
        waive_panel.render(c, actor)

    with tab_export:
        st.write("Re-upload this period's attendance workbook to get it back with every **decided** "
                 "case updated to its final verdict, plus a **Changes** sheet of before → after. "
                 "Undecided cases read **Pending**, never Absent.")
        exp_up = st.file_uploader("Attendance report — Summary Report tab (.xlsx)",
                                  type=["xlsx"], key="exp_wb")
        exp_year = st.number_input("Year for the date columns", 2024, 2100, 2026, key="exp_year", help="Year of the FIRST date column; a 15-Dec → 14-Jan sheet rolls into the next year automatically.")
        exp_key = (hashlib.sha256(exp_up.getvalue()).hexdigest(), int(exp_year)) if exp_up else None
        built = export_gate.current(st.session_state, exp_key)   # file or year changed: reset
        if exp_up and st.button("Build reconciled report", type="primary"):
            export_gate.reset(st.session_state)      # every new report needs a fresh tick
            built = None
            closed = data.list_closed_cases(c)
            unresolved = data.list_unresolved_cases(c)
            if not (closed or unresolved):
                st.warning("No cases yet — verify and close cases before exporting.")
            else:
                try:  # read the upload in memory — no temp file shared between sessions
                    result = reconcile(io.BytesIO(exp_up.getvalue()), closed, VERDICT_LABEL,
                                       year=int(exp_year), staff_gaps=data.list_reference_gaps(c),
                                       unresolved_cases=unresolved)
                except (KeyError, ValueError) as e:
                    st.error(f"Couldn't build the report ({e}). Upload the same workbook that has "
                             "the **Summary Report** tab, and check the Year.")
                else:
                    built = {"key": exp_key, "result": result}
                    st.session_state[export_gate.BUILT_KEY] = built
        if built:
            result = built["result"]
            _show_reconcile_summary(result)
            st.caption("The report reflects the cases at the moment it was built — build it "
                       "again after deciding more cases.")
            ticked = export_gate.needs_ack(result) and st.checkbox(   # blanks: info only
                "I have read the warnings above: Pending and Missing days are NOT absences and "
                "must be resolved before payroll.", key=export_gate.ACK_KEY)
            st.download_button("⬇️ Download reconciled report", data=result.xlsx,
                               file_name=f"Attendance_Reconciled_{result.period}.xlsx",
                               mime="application/vnd.openxmlformats-officedocument."
                                    "spreadsheetml.sheet",
                               disabled=not export_gate.download_enabled(result, ticked))

    with tab_uploads:
        st.write("Every attendance upload and its cases. Remove a bad upload, or clear everything to "
                 "start fresh. Reference data (managers, employees, links, vocabulary, login) is never "
                 "touched here.")
        uploads = data.list_uploads(c)
        if not uploads:
            st.info("No uploads yet.")
        for up in uploads:
            cols = st.columns([4, 1, 1, 1, 2])
            when = up["created_at"].strftime("%Y-%m-%d %H:%M") if up["created_at"] else "—"
            cols[0].write(f"**{up['source_filename'] or '—'}**  \n{when}")
            cols[1].metric("cases", up["total"])
            cols[2].metric("verified", up["verified"])
            cols[3].metric("open", up["open"])
            with cols[4]:
                if up["protected"]:
                    st.caption(f"🔒 Can't remove — {up['protected']} case(s) have TL answers, "
                               "evidence or audit history.")
                    continue
                ready = st.checkbox("confirm remove", key=f"ack{up['id']}")
                if st.button("Remove upload", key=f"rmbtn{up['id']}", disabled=not ready):
                    res = data.remove_upload(c, up["id"])
                    if res.get("refused"):
                        st.error(f"Not removed — {res['refused']} case(s) now have history.")
                    else:
                        st.success(f"Removed {res['cases_deleted']} case(s).")
                        st.rerun()

        st.divider()
        st.error("⚠️ **Clear everything & start fresh** — deletes ALL cases, exceptions, and uploads "
                 "(keeps managers, employees, links, vocabulary, login). Cannot be undone. Refused "
                 "once any case has TL answers, evidence or audit history.")
        typed_all = st.text_input("To confirm, type  CLEAR  in capitals:", key="reset_all")
        if st.button("Clear all case data", type="primary", disabled=(typed_all.strip() != "CLEAR")):
            res = data.reset_all_cases(c)
            if res.get("refused"):
                st.error(f"Not cleared — {res['refused']} case(s) have history. Resetting live "
                         "data is a manual, backed-up database step.")
            else:
                st.success(f"Cleared {res['cases_deleted']} case(s). Start fresh with a new ingest.")
                st.rerun()


# ============================================================ ROUTER
token = st.query_params.get("t")
if token:
    render_tl(token)
else:
    render_hrbp()
