"""docs/interfaces/SIGN_IN.md and docs/primitives/IDENTITY.md"""

import asyncio
import base64
import html
import json
import re
import time
from urllib.parse import parse_qs, urlparse

import asyncpg
import httpx2
import pytest
from conftest import person
from test_events import next_change, setup, stream

from frontdesk.identity import Identity
from frontdesk.signin import GitHubApp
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
    await db.execute("UPDATE oauth_tokens SET expires_at = now() WHERE kind = 'access'")

    for token in (withdrawn, expired):
        response = await desk.http.post("/mcp", headers={"Authorization": f"Bearer {token}"}, json={})
        assert response.status_code == 401


@pytest.mark.parametrize("revoked", ["access_token", "refresh_token"])
async def test_withdrawing_an_approval_ends_everything_given_under_it_and_nothing_else(desk, revoked):
    other = await desk.access("will", 1)
    tokens = await desk.token(await desk.sign_in("will", 1))
    client = {"client_id": desk.client["client_id"], "client_secret": ""}

    await desk.http.post("/revoke", data={"token": tokens[revoked], **client})

    used = await desk.http.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={})
    refreshed = await desk.http.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], **client})
    assert (used.status_code, refreshed.status_code) == (401, 400)
    assert await acting_as(desk, other) == "will"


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


async def test_a_choice_that_was_refused_can_be_made_again_on_the_same_page(desk):
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    page = await desk.approval_page("wren", 2)

    taken = await desk.decide(page, act_as="new", new_name="kestrel")
    chosen = await desk.decide(taken, act_as="new", new_name="rook")

    assert await acting_as(desk, (await desk.token(chosen))["access_token"]) == "rook"


async def test_an_agent_is_registered_only_if_its_approval_goes_through(desk, db):
    page = await desk.approval_page("will", 1)
    names = ("kestrel", "rook", "wren", "ash")

    answers = await asyncio.gather(*(desk.decide(page, act_as="new", new_name=name) for name in names))

    assert sorted(answer.status_code for answer in answers) == [302, 400, 400, 400]
    assert len([name for name in names if await Identity.named(db, name)]) == 1


async def test_a_changed_approval_form_is_refused_and_gives_the_client_nothing(desk, db):
    will = await person(db, "will")
    page = await desk.approval_page("wren", 2)
    wren = await Identity.named(db, "wren")
    said, signature = re.search(r'name="answering" value="([^".]*)(\.[^"]*)"', page.text).groups()
    changed = base64.urlsafe_b64decode(said + "=" * (-len(said) % 4)).replace(
        str(wren.id).encode(), str(will.id).encode())

    as_someone_else = await desk.decide(
        page, answering=base64.urlsafe_b64encode(changed).rstrip(b"=").decode() + signature)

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


def shown(page) -> dict[str, str]:
    """The approvals a page offers to withdraw: what it says about each, by id."""
    rows = re.findall(r'name="approval" value="([^"]+)">(.*?)</label>', page.text, re.DOTALL)
    return {id: html.unescape(re.sub(r"<[^>]+>", "", row)) for id, row in rows}


async def status(desk, token: str) -> int:
    return (await desk.http.post("/mcp", headers={"Authorization": f"Bearer {token}"}, json={})).status_code


async def test_a_person_sees_everything_that_can_act_as_them_or_their_agents_and_nothing_else(desk, db):
    await desk.access("will", 1)
    await db.execute("UPDATE oauth_tokens SET expires_at = now()")
    await desk.token(await desk.sign_in("will", 1, runs_on="Will's <old> laptop"))
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    await desk.access("wren", 2, act_as="new", new_name="rook")

    as_kestrel, as_will = shown(await desk.approvals("will", 1)).values()

    assert "kestrel" in as_kestrel
    assert "Test client" in as_will and "Will's <old> laptop" in as_will


async def test_a_person_withdraws_the_approvals_they_choose_and_no_others(desk):
    kept = await desk.access("will", 1)
    lost = await desk.access("will", 1, act_as="new", new_name="kestrel")
    page = await desk.approvals("will", 1)
    [chosen] = [id for id, said in shown(page).items() if "kestrel" in said]

    after = await desk.withdraw(page, chosen)

    assert await status(desk, lost) == 401
    assert await acting_as(desk, kept) == "will"
    assert shown(after).keys() == shown(page).keys() - {chosen}


async def test_withdrawing_an_approval_on_the_page_ends_its_open_stream_at_once(desk, db):
    token, _ash, _others, channel = await setup(desk, db, "wren")
    [owner] = await db.fetch("SELECT p.name, p.github_id FROM identities a JOIN identities p ON p.id = "
                             "coalesce(a.answerable, a.id) WHERE a.name = 'ash'")
    page = await desk.approvals(owner["name"], owner["github_id"])

    async with stream(desk, token, channel.id, heartbeatMs=60_000) as next_frame:
        await next_frame()
        await desk.withdraw(page, *shown(page))
        ended = await next_change(next_frame)

    assert ended["method"] == "notifications/events/terminated"


async def test_nobody_can_withdraw_an_approval_that_isnt_theirs(desk):
    wrens = await desk.access("wren", 2)
    await desk.access("will", 1)
    [id] = shown(await desk.approvals("wren", 2))

    await desk.withdraw(await desk.approvals("will", 1), id)

    assert await acting_as(desk, wrens) == "wren"


async def test_an_approvals_page_left_open_stops_working(desk, monkeypatch):
    token = await desk.access("will", 1)
    page = await desk.approvals("will", 1)
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + 3600)

    late = await desk.withdraw(page, *shown(page))

    assert late.status_code == 400
    assert await acting_as(desk, token) == "will"


def _times_out(request):
    raise httpx2.ConnectTimeout("no answer", request=request)


@pytest.mark.parametrize("answer", [_times_out, lambda request: httpx2.Response(502, text="<h1>Bad gateway</h1>")])
async def test_github_not_answering_is_a_sign_in_that_couldnt_be_completed(answer):
    with pytest.raises(Refused):
        await GitHubApp("id", "secret", httpx2.MockTransport(answer)).user("code", "https://desk.example/signin/github")


@pytest.mark.parametrize("ask", [
    lambda desk, client: desk.http.post("/register", json={
        "redirect_uris": ["http://localhost:9999/callback"], "client_name": "a\x00b"}),
    lambda desk, client: desk.http.get("/authorize", params={"response_type": "code", "client_id": "a\x00b"}),
    lambda desk, client: desk.http.get("/authorize", params={
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": client["redirect_uris"][0],
        "code_challenge": "c" * 43, "code_challenge_method": "S256", "state": "a\x00b"}),
    lambda desk, client: desk.http.get("/signin", params={"request": "a\x00b"}),
    lambda desk, client: desk.http.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": "a\x00b", "client_id": "a\x00b"}),
    lambda desk, client: desk.http.post("/revoke", data={"token": "a\x00b", "client_id": "a\x00b"}),
])
async def test_text_the_desk_cant_keep_is_the_askers_mistake(desk, ask):
    response = await ask(desk, await desk.register_client())

    assert response.status_code < 500, response.text
    assert "server_error" not in response.headers.get("location", "")
