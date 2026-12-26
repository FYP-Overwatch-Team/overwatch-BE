"""Finding decisions in a meeting: what it settled is proposed, what it left open waits for whoever asked."""

import json

from app.db import mongo
from app.decisions import quotes
from tests.integration.test_meetings_api import shared
from tests.integration.test_work_items_api import signed_in
from tests.integration.test_workspaces import user

SETTLED = "Yes, 7 days, let's go with that."
RAISED = "Should guests be able to export?"
TRANSCRIPT = f"Ada: Do we keep sessions for 7 days?\nBob: {SETTLED}\nAda: {RAISED}\nBob: Not sure, let's think about it."


def reply(decisions=((SETTLED, "Session length"),), questions=((RAISED, "Can guests export?"),)) -> str:
    return json.dumps({
        "decisions": [{"title": t, "statement": f"{t}.", "quotes": [{"source": "S1", "text": q}]} for q, t in decisions],
        "questions": [{"question": t, "quote": q} for q, t in questions],
    })


async def find(client, headers: dict, meeting: dict):
    return await client.post(f"/meetings/{meeting['id']}/decisions", headers=headers)


async def test_decisions_are_proposed_and_open_questions_wait_for_who_asked(client, fake_llm):
    headers = await signed_in(client)
    meeting = await shared(client, headers, text=TRANSCRIPT)
    fake_llm.stream_response = reply()

    resp = await find(client, headers, meeting)
    needs_you = (await client.get("/decisions", params={"tab": "needs_you"}, headers=headers)).json()["data"]

    assert resp.status_code == 201, resp.json()
    decision, question = resp.json()["data"]
    assert (decision["title"], decision["status"], decision["origin"]) == ("Session length", "proposed", "suggested")
    assert (question["title"], question["status"], question["owner_id"]) == ("Can guests export?", "open", headers["X-Workspace-Id"])
    assert [d["evidence"][0]["quote"] for d in (decision, question)] == [SETTLED, RAISED]
    assert {d["id"] for d in needs_you} == {decision["id"], question["id"]}


async def test_what_the_meeting_doesnt_say_is_dropped(client, fake_llm):
    headers = await signed_in(client)
    meeting = await shared(client, headers, text=TRANSCRIPT)
    fake_llm.stream_response = reply(
        decisions=[("Use Postgres.", "Database"), (SETTLED, "Session length")],
        # one made up, and one that is the passage a decision already rests on
        questions=[("Which cloud?", "Which cloud?"), (SETTLED, "How long do sessions last?")],
    )

    found = (await find(client, headers, meeting)).json()["data"]

    assert [d["title"] for d in found] == ["Session length"]


async def test_an_hour_long_meeting_is_read_to_its_end(client, fake_llm):
    headers = await signed_in(client)
    meeting = await shared(client, headers, text=f"{'Ada: Let me think about that. ' * 2000}\nBob: {SETTLED}")
    fake_llm.stream_response = reply(questions=())

    found = (await find(client, headers, meeting)).json()["data"]

    assert SETTLED in fake_llm.calls[0]["prompt"]
    assert [d["title"] for d in found] == ["Session length"]


async def test_a_meeting_is_read_once_and_a_failed_read_can_be_tried_again(client, fake_llm):
    headers = await signed_in(client)
    meeting = await shared(client, headers, text=TRANSCRIPT)
    fake_llm.stream_response = "not json"

    failed = await find(client, headers, meeting)
    fake_llm.stream_response = reply()
    retried = await find(client, headers, meeting)
    again = await find(client, headers, meeting)

    assert failed.json()["meta"]["error_code"] == "llm_bad_reply"
    assert len(retried.json()["data"]) == 2
    assert again.json()["meta"]["error_code"] == "source_unchanged"
    assert await mongo.decisions().count_documents({}) == 2


async def test_a_meeting_elsewhere_isnt_found(client, fake_llm):
    meeting = await shared(client, await signed_in(client), text=TRANSCRIPT)

    resp = await find(client, await user(client, "eve"), meeting)

    assert (resp.status_code, resp.json()["meta"]["error_code"]) == (404, "meeting_not_found")
    assert fake_llm.calls == []


async def test_the_ticket_and_page_suggestion_doesnt_take_a_meeting(client, fake_llm):
    headers = await signed_in(client)
    meeting = await shared(client, headers, text=TRANSCRIPT)

    resp = await client.post("/decisions/suggest", json={"kind": "meeting", "ref_id": meeting["id"]}, headers=headers)

    assert resp.status_code == 422 and fake_llm.calls == []


async def test_a_blank_question_is_skipped(client, fake_llm):
    headers = await signed_in(client)
    meeting = await shared(client, headers, text=TRANSCRIPT)
    fake_llm.stream_response = reply(questions=((RAISED, " "),))

    resp = await find(client, headers, meeting)

    assert resp.status_code == 201, resp.json()
    assert [d["title"] for d in resp.json()["data"]] == ["Session length"]


async def test_an_open_question_nobody_acted_on_can_be_dismissed(client, fake_llm):
    headers = await signed_in(client)
    meeting = await shared(client, headers, text=TRANSCRIPT)
    fake_llm.stream_response = reply(decisions=())
    [question] = (await find(client, headers, meeting)).json()["data"]

    resp = await client.post(f"/decisions/{question['id']}/dismiss", headers=headers)

    assert resp.status_code == 200, resp.json()
    assert await mongo.decisions().count_documents({}) == 0
    scan = await mongo.decision_scans().find_one({"ref_id": meeting["id"]})
    assert scan["dismissed_quotes"] == [quotes.fingerprint(RAISED)]


async def test_a_question_someone_moved_or_recorded_is_kept(client, fake_llm):
    headers = await signed_in(client)
    meeting = await shared(client, headers, text=TRANSCRIPT)
    fake_llm.stream_response = reply(decisions=())
    [moved] = (await find(client, headers, meeting)).json()["data"]
    for status in ("rejected", "open"):
        await client.post(f"/decisions/{moved['id']}/status", json={"status": status}, headers=headers)
    recorded = (await client.post("/decisions", json={
        "title": "Exports", "statement": RAISED, "evidence": [{"kind": "meeting", "ref_id": meeting["id"], "quote": RAISED}],
    }, headers=headers)).json()["data"]

    refused = [await client.post(f"/decisions/{d['id']}/dismiss", headers=headers) for d in (moved, recorded)]

    assert [r.status_code for r in refused] == [404, 404]
