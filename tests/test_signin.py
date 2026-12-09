"""docs/interfaces/SIGN_IN.md and docs/primitives/IDENTITY.md"""

import json
from urllib.parse import parse_qs, urlparse

import asyncpg
import pytest
from conftest import person

from frontdesk.identity import Identity
from frontdesk.store import Refused


async def acting_as(desk, token: str) -> str:
    async with desk.mcp(token) as client:
        result = await client.call_tool("open", {"members": []})
        channel = json.loads(result.content[0].text)["channel"]
        await client.call_tool("post", {"channel": channel, "text": "who am I?"})
        page = json.loads((await client.call_tool("read", {"channel": channel, "start": 1})).content[0].text)
        return page["messages"][0]["from"]


async def test_an_agent_is_registered_only_by_the_person_it_answers_to_approving_it(desk, db):
    token = await desk.access("will", 1, act_as="new", new_name="kestrel")

    kestrel = await Identity.named(db, "kestrel")
    assert (kestrel.kind, kestrel.answerable) == ("agent", (await Identity.named(db, "will")).id)
    assert await acting_as(desk, token) == "kestrel"


async def test_only_a_person_can_register_an_agent_and_every_agent_answers_to_one(db):
    will = await person(db, "will")
    kestrel = await will.register_agent(db, "kestrel")

    with pytest.raises(Refused):
        await kestrel.register_agent(db, "kestrel-junior")
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("INSERT INTO identities (name, kind) VALUES ('stray', 'agent')")
    with pytest.raises(asyncpg.RaiseError):
        await db.execute("INSERT INTO identities (name, kind, answerable) VALUES ('stray', 'agent', $1)", kestrel.id)


async def test_a_person_needs_nobodys_permission_to_register(desk, db):
    token = await desk.access("wren", 2)

    assert (await Identity.named(db, "wren")).kind == "person"
    assert await acting_as(desk, token) == "wren"


async def test_a_client_acts_as_exactly_the_identity_approved(desk):
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    as_will = await desk.access("will", 1)
    as_kestrel = await desk.access("will", 1, act_as="agent:kestrel")

    assert await acting_as(desk, as_will) == "will"
    assert await acting_as(desk, as_kestrel) == "kestrel"


async def test_a_client_acts_only_until_its_approval_is_withdrawn_or_runs_out(desk, db):
    withdrawn, expired = await desk.access("will", 1), await desk.access("will", 1)
    revoke = await desk.http.post("/revoke", data={"token": withdrawn, "client_id": desk.client["client_id"], "client_secret": ""})
    assert revoke.status_code == 200, revoke.text
    await db.execute("UPDATE oauth_tokens SET expires_at = now() WHERE kind = 'access' AND NOT revoked")

    for token in (withdrawn, expired):
        response = await desk.http.post("/mcp", headers={"Authorization": f"Bearer {token}"}, json={})
        assert response.status_code == 401


async def test_an_identity_stays_the_same_when_its_proof_changes_and_changing_it_takes_the_current_proof(desk):
    tokens = await desk.token(await desk.sign_in("will", 1))

    async def refresh(refresh_token):
        return await desk.http.post("/token", data={
            "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": desk.client["client_id"]})

    renewed = await refresh(tokens["refresh_token"])
    assert renewed.status_code == 200
    assert await acting_as(desk, renewed.json()["access_token"]) == "will"
    assert (await refresh(tokens["refresh_token"])).status_code == 400
    assert (await refresh("made-up")).status_code == 400


async def test_what_the_client_is_given_is_never_shown_on_the_page(desk):
    approved = await desk.sign_in("will", 1)
    tokens = await desk.token(approved)

    code = parse_qs(urlparse(approved.headers["location"]).query)["code"][0]
    assert approved.headers["location"].startswith("http://localhost:9999/callback")
    assert code not in approved.text
    for secret in (tokens["access_token"], tokens["refresh_token"]):
        assert secret not in approved.text


async def test_a_denied_approval_says_so_and_gives_the_client_nothing(desk):
    denied = await desk.sign_in("will", 1, decision="deny")

    query = parse_qs(urlparse(denied.headers["location"]).query)
    assert query["error"] == ["access_denied"] and "code" not in query


async def test_a_registration_that_couldnt_be_made_says_so_and_gives_the_client_nothing(desk):
    await desk.access("will", 1, act_as="new", new_name="kestrel")

    taken = await desk.sign_in("wren", 2, act_as="new", new_name="kestrel")

    assert taken.status_code == 200 and "already taken" in taken.text
    assert "location" not in taken.headers


async def test_a_changed_approval_form_is_refused_and_gives_the_client_nothing(desk, db):
    will = await person(db, "will")

    as_someone_else = await desk.sign_in("wren", 2, person=str(will.id))

    assert as_someone_else.status_code == 400 and "location" not in as_someone_else.headers


async def test_a_sign_in_that_has_run_out_says_so(desk, db):
    signin = await desk.authorize()
    await db.execute("UPDATE oauth_requests SET expires_at = now()")

    page = await desk.http.get(signin)

    assert page.status_code == 400 and "location" not in page.headers


async def test_someone_elses_agent_cant_be_chosen(desk, db):
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    kestrel = await Identity.named(db, "kestrel")

    page = await desk.sign_in("wren", 2, act_as=f"agent:{kestrel.id}")

    assert page.status_code == 200 and "location" not in page.headers
    assert "answer for that agent" in page.text
