"""Meetings shared with a workspace: every member reads them, decisions quote them, and whoever shared one can take it back."""

import pytest

from app.meetings.schemas import MAX_TEXT_CHARS
from tests.integration.test_decision_comments import workspace_of_three
from tests.integration.test_work_items_api import signed_in
from tests.integration.test_workspaces import user

TRANSCRIPT = "Ada: Do we keep sessions for 7 days?\nBob: Yes, 7 days, let's go with that."


async def share(client, headers: dict, **body):
    meeting = {"title": "Weekly sync", "held_at": "2026-12-01T10:00:00Z", "text": TRANSCRIPT, **body}
    return await client.post("/meetings", json=meeting, headers=headers)


async def shared(client, headers: dict, **body) -> dict:
    resp = await share(client, headers, **body)
    assert resp.status_code == 201, resp.json()
    return resp.json()["data"]


async def quoting(client, headers: dict, meeting: dict, quote: str = "Yes, 7 days, let's go with that."):
    return await client.post("/decisions", json={
        "title": "Session length", "statement": "Sessions last 7 days.",
        "evidence": [{"kind": "meeting", "ref_id": meeting["id"], "quote": quote}],
    }, headers=headers)


async def test_every_member_reads_a_shared_meeting(client):
    owner, member, _, _ = await workspace_of_three(client)
    meeting = await shared(client, owner)

    read = await client.get(f"/meetings/{meeting['id']}", headers=member)

    assert read.json()["data"] == meeting
    assert (meeting["text"], meeting["source"]) == (TRANSCRIPT, "native")


async def test_the_list_is_latest_meeting_first_without_the_text(client):
    headers = await signed_in(client)
    await shared(client, headers, title="Older", held_at="2026-11-01T10:00:00Z")
    await shared(client, headers, title="Newer")

    listed = (await client.get("/meetings", params={"limit": 1}, headers=headers)).json()

    assert [m["title"] for m in listed["data"]] == ["Newer"] and "text" not in listed["data"][0]
    assert listed["meta"] == {"total": 2, "offset": 0, "limit": 1}


async def test_another_workspace_cant_reach_it(client):
    headers = await signed_in(client)
    meeting = await shared(client, headers)
    outsider = await user(client, "eve")

    assert (await client.get(f"/meetings/{meeting['id']}", headers=outsider)).status_code == 404
    assert (await client.delete(f"/meetings/{meeting['id']}", headers=outsider)).status_code == 404
    assert (await client.get("/meetings", headers=outsider)).json()["data"] == []
    assert (await quoting(client, outsider, meeting)).json()["meta"]["error_code"] == "evidence_source_not_found"


@pytest.mark.parametrize("wrong", [
    {"text": "x" * (MAX_TEXT_CHARS + 1)}, {"text": " \n "}, {"held_at": "2026-12-01T10:00:00"}, {"external_url": "javascript:alert(1)"},
], ids=["too long", "blank", "no time zone", "not a web link"])
async def test_a_meeting_that_cant_be_kept_is_refused(client, wrong):
    assert (await share(client, await signed_in(client), **wrong)).status_code == 422


async def test_a_decision_quotes_a_meeting_word_for_word(client):
    headers = await signed_in(client)
    meeting = await shared(client, headers)

    made = (await quoting(client, headers, meeting)).json()["data"]
    invented = await quoting(client, headers, meeting, "Yes, 30 days.")

    [evidence] = made["evidence"]
    assert (evidence["kind"], evidence["title"], evidence["state"]) == ("meeting", "Weekly sync", "current")
    assert invented.status_code == 422


async def test_the_overview_names_a_meeting_without_a_link_and_links_one_that_has_one(client):
    headers = await signed_in(client)
    pasted = await shared(client, headers)
    linked = await shared(client, headers, title="Planning", external_url="https://notes.example/1")
    for meeting in (pasted, linked):
        decision = (await quoting(client, headers, meeting)).json()["data"]
        await client.post(f"/decisions/{decision['id']}/status", json={"status": "accepted"}, headers=headers)

    page_id = (await client.post("/decisions/overview", headers=headers)).json()["data"]["page_id"]
    md = (await client.get(f"/documents/{page_id}", headers=headers)).json()["data"]["content_md"]

    assert "Sources: Weekly sync." in md and "Sources: [Planning](https://notes.example/1)." in md


async def test_only_who_shared_it_or_an_admin_removes_it(client):
    owner, member, admin, _ = await workspace_of_three(client)
    by_owner, by_member = await shared(client, owner), await shared(client, member)

    refused = await client.delete(f"/meetings/{by_owner['id']}", headers=member)

    assert (refused.status_code, refused.json()["meta"]["error_code"]) == (403, "not_meeting_owner")
    assert (await client.delete(f"/meetings/{by_member['id']}", headers=member)).status_code == 200
    assert (await client.delete(f"/meetings/{by_owner['id']}", headers=admin)).status_code == 200


async def test_a_removed_meetings_decision_keeps_its_quote_and_shows_the_source_gone(client):
    headers = await signed_in(client)
    meeting = await shared(client, headers)
    decision = (await quoting(client, headers, meeting)).json()["data"]

    await client.delete(f"/meetings/{meeting['id']}", headers=headers)
    read = (await client.get(f"/decisions/{decision['id']}", headers=headers)).json()["data"]

    assert read["evidence"][0]["quote"] == "Yes, 7 days, let's go with that."
    assert read["evidence"][0]["state"] == "source_gone"
