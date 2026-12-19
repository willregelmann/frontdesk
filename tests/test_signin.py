"""docs/interfaces/SIGN_IN.md and docs/primitives/IDENTITY.md"""

import asyncio
import base64
import html
import json
import re
import socket
import time
from urllib.parse import parse_qs, urlparse

import asyncpg
import httpx2
import pytest
from conftest import LET_IN, browser, person, running
from test_events import next_change, setup, stream

from frontdesk.app import Config, serve
from frontdesk.channel import Channel
from frontdesk.find import find
from frontdesk.identity import Identity
from frontdesk.post import post
from frontdesk.read import read
from frontdesk.signin import RENEWAL_GRACE, Approvals, GitHubApp, ThisMachine
from frontdesk.store import SCHEMA, Refused


async def acting_as(desk, token: str) -> str:
    async with desk.mcp(token) as client:
        result = await client.call_tool("open", {"members": []})
        channel = json.loads(result.content[0].text)["channel"]
        await client.call_tool("post", {"channel": channel, "text": "who am I?"})
        page = json.loads((await client.call_tool("read", {"channel": channel, "start": 1})).content[0].text)
        return page["messages"][0]["from"]


async def test_an_agent_is_registered_only_by_the_person_it_answers_to_approving_it(desk, db):
    token = await desk.access("will", 1, act_as="new", new_name="kestrel")

    kestrel = await Identity.named(db, "will/kestrel")
    assert (kestrel.kind, kestrel.answerable) == ("agent", (await Identity.named(db, "will")).id)
    assert await acting_as(desk, token) == "will/kestrel"


async def test_only_a_person_can_register_an_agent_and_every_agent_answers_to_one(db):
    will = await person(db, "will")
    kestrel = await will.register_agent(db, "kestrel")

    with pytest.raises(Refused):
        await kestrel.register_agent(db, "kestrel-junior")
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("INSERT INTO identities (name, kind) VALUES ('stray', 'agent')")
    with pytest.raises(asyncpg.RaiseError):
        await db.execute("INSERT INTO identities (name, kind, answerable) VALUES ('will/kestrel/stray', 'agent', $1)",
                         kestrel.id)


async def test_a_person_needs_nobodys_permission_to_register(desk, db):
    token = await desk.access("wren", 2)

    assert (await Identity.named(db, "wren")).kind == "person"
    assert await acting_as(desk, token) == "wren"


async def test_a_client_acts_as_exactly_the_identity_approved(desk):
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    as_will = await desk.access("will", 1)
    as_kestrel = await desk.access("will", 1, act_as="agent:will/kestrel")

    assert await acting_as(desk, as_will) == "will"
    assert await acting_as(desk, as_kestrel) == "will/kestrel"


async def test_an_approved_agent_is_never_approved_again_until_it_is_withdrawn(desk, db):
    tokens = await desk.token(await desk.sign_in("will", 1))
    renewal = {"grant_type": "refresh_token", "client_id": desk.client["client_id"]}
    await db.execute("UPDATE oauth_tokens SET issued_at = now() - interval '2 years', "
                     "expires_at = expires_at - interval '2 years'")

    assert await status(desk, tokens["access_token"]) == 401
    renewed = await desk.http.post("/token", data={**renewal, "refresh_token": tokens["refresh_token"]})
    assert await acting_as(desk, renewed.json()["access_token"]) == "will"

    page = await desk.approvals("will", 1)
    await desk.withdraw(page, *shown(page))
    assert await status(desk, renewed.json()["access_token"]) == 401
    again = await desk.http.post("/token", data={**renewal, "refresh_token": renewed.json()["refresh_token"]})
    assert again.status_code == 400


async def test_the_person_always_says_who_a_client_acts_as_however_few_there_are(desk, db):
    for agents in ([], ["will/kestrel"]):
        page = await desk.approval_page("will", 1)
        assert "Your agent" in page.text or not agents
        assert " checked" not in page.text

        unsaid = await desk.decide(page, act_as="")

        assert unsaid.status_code == 200 and "location" not in unsaid.headers
        await desk.decide(page, act_as="new", new_name="kestrel")
    assert await db.fetchval("SELECT count(*) FROM oauth_approvals") == 1


async def test_an_approval_says_where_the_client_runs(desk, db):
    unsaid = await desk.sign_in("will", 1, runs_on=" ")

    assert unsaid.status_code == 200 and "location" not in unsaid.headers
    assert await db.fetchval("SELECT count(*) FROM oauth_approvals") == 0


async def test_a_sign_in_is_finished_only_in_the_browser_that_started_it(desk, db):
    started = await desk.http.get("/")
    elsewhere = await desk.http.get("/")
    state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]

    async def finish(headers):
        return await desk.http.get("/signin/github", params={"state": state, "code": "will:1"}, headers=headers)

    assert (await finish({})).status_code == 400
    assert (await finish(browser(elsewhere))).status_code == 400
    assert await Identity.listed(db) == []
    assert (await finish(browser(started))).status_code == 200


async def test_a_browser_can_have_several_sign_ins_open(desk):
    first = await desk.http.get("/")
    second = await desk.http.get("/", headers=browser(first))

    for started in (first, second):
        state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]
        page = await desk.http.get("/signin/github", params={"state": state, "code": "will:1"}, headers=browser(second))
        assert page.status_code == 200


async def test_only_people_the_desk_lets_in_can_sign_in(desk, db):
    page = await desk.sign_in("mallory", LET_IN.stop)

    assert page.status_code == 400 and "location" not in page.headers
    assert await Identity.listed(db) == []


async def test_whoever_is_at_the_machine_of_a_desk_for_one_person_is_that_person(pool, db):
    async with running(pool, ThisMachine("will", "http://localhost")) as desk:
        for _ in range(2):
            started = await desk.http.get(await desk.authorize())
            page = await desk.http.get(started.headers["location"], headers=browser(started))
            assert "will/" in page.text
        assert (await desk.http.get(started.headers["location"])).status_code == 400   # another browser

        back = await desk.decide(page, "new", "ash", "approve")
        token = (await desk.token(back))["access_token"]
        assert await acting_as(desk, token) == "will/ash"
    assert sorted(i.name for i in await Identity.listed(db)) == ["will", "will/ash"]


async def test_a_desk_that_asks_for_no_proof_cant_be_reached_from_another_machine(postgres, pool):
    with pytest.raises(ValueError):
        ThisMachine("will", "https://desk.example")

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as outward, socket.socket() as probe:
        outward.connect(("192.0.2.1", 9))   # sends nothing: it picks the address other machines would use
        address = outward.getsockname()[0]
        probe.bind(("", 0))
        port = probe.getsockname()[1]
    database = await pool.fetchval("SELECT current_database()")
    serving = asyncio.create_task(serve(Config(
        database_url=postgres.get_uri(database), base_url=f"http://localhost:{port}", secret_key="test-secret",
        way_in=ThisMachine("will", f"http://localhost:{port}"), port=port)))
    try:
        async with httpx2.AsyncClient() as http:
            for _ in range(100):
                try:
                    here = await http.get(f"http://127.0.0.1:{port}/health")
                    break
                except httpx2.ConnectError:
                    await asyncio.sleep(0.1)
            assert here.status_code == 200
        with socket.socket() as other:
            other.bind((address, port))   # taken, if the desk listened there too
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


async def test_an_agents_name_belongs_to_its_person_and_never_keeps_anyone_from_registering(desk, db):
    wills = await desk.access("will", 1, act_as="new", new_name="ash")
    wrens = await desk.access("wren", 2, act_as="new", new_name="ash")
    as_themselves = await desk.access("ash", 3)

    assert [await acting_as(desk, token) for token in (wills, wrens, as_themselves)] == ["will/ash", "wren/ash", "ash"]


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


async def renew(desk, refresh_token: str):
    return await desk.http.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": desk.client["client_id"]})


async def test_an_identity_stays_the_same_when_its_proof_changes_and_changing_it_takes_the_current_proof(desk):
    tokens = await desk.token(await desk.sign_in("will", 1))

    renewed = await renew(desk, tokens["refresh_token"])
    assert renewed.status_code == 200
    assert await acting_as(desk, renewed.json()["access_token"]) == "will"
    assert (await renew(desk, "made-up")).status_code == 400


async def test_a_client_cut_off_while_renewing_or_renewing_twice_at_once_can_renew_again(desk):
    tokens = await desk.token(await desk.sign_in("will", 1))

    at_once = await asyncio.gather(*(renew(desk, tokens["refresh_token"]) for _ in range(2)))
    after = await renew(desk, tokens["refresh_token"])

    for renewed in (*at_once, after):
        assert await acting_as(desk, renewed.json()["access_token"]) == "will"


async def test_what_a_client_renewed_with_stops_working_a_limited_time_after_its_first_use(desk, db):
    tokens = await desk.token(await desk.sign_in("will", 1))
    renewed = (await renew(desk, tokens["refresh_token"])).json()
    most_of_it = "UPDATE oauth_tokens SET expires_at = expires_at - $1::interval", RENEWAL_GRACE * 0.6

    await db.execute(*most_of_it)
    assert (await renew(desk, tokens["refresh_token"])).status_code == 200
    await db.execute(*most_of_it)

    assert (await renew(desk, tokens["refresh_token"])).status_code == 400
    assert (await renew(desk, renewed["refresh_token"])).status_code == 200


async def test_a_restart_never_lets_a_used_token_outlast_its_limit(desk, db):
    tokens = await desk.token(await desk.sign_in("will", 1))
    await renew(desk, tokens["refresh_token"])

    await db.execute(SCHEMA)
    await db.execute("UPDATE oauth_tokens SET expires_at = expires_at - interval '1 day'")

    assert (await renew(desk, tokens["refresh_token"])).status_code == 400


async def test_withdrawing_an_approval_ends_a_token_that_was_just_used(desk):
    tokens = await desk.token(await desk.sign_in("will", 1))
    renewed = (await renew(desk, tokens["refresh_token"])).json()
    page = await desk.approvals("will", 1)

    await desk.withdraw(page, *shown(page))

    for token in (tokens["refresh_token"], renewed["refresh_token"]):
        assert (await renew(desk, token)).status_code == 400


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

    taken = await desk.sign_in("will", 1, act_as="new", new_name="kestrel")

    assert taken.status_code == 200 and "already have an agent" in taken.text
    assert "location" not in taken.headers


async def test_a_choice_that_was_refused_can_be_made_again_on_the_same_page(desk):
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    page = await desk.approval_page("will", 1)

    taken = await desk.decide(page, act_as="new", new_name="kestrel")
    chosen = await desk.decide(taken, act_as="new", new_name="rook")

    assert await acting_as(desk, (await desk.token(chosen))["access_token"]) == "will/rook"


async def test_an_agent_is_registered_only_if_its_approval_goes_through(desk, db):
    page = await desk.approval_page("will", 1)
    names = ("kestrel", "rook", "wren", "ash")

    answers = await asyncio.gather(*(desk.decide(page, act_as="new", new_name=name) for name in names))

    assert sorted(answer.status_code for answer in answers) == [302, 400, 400, 400]
    assert len([name for name in names if await Identity.named(db, f"will/{name}")]) == 1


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


async def test_every_image_a_page_names_is_served_to_someone_not_signed_in(desk):
    page = await desk.approval_page("will", 1)
    named = re.findall(r'(?:href|src|srcset)="(/[^"]+\.(?:svg|png|ico))"', page.text)

    assert len(named) == 5
    for path in named:
        image = await desk.http.get(path)
        assert image.status_code == 200 and image.headers["content-type"].startswith("image/"), path


async def test_someone_elses_agent_cant_be_chosen(desk, db):
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    kestrel = await Identity.named(db, "will/kestrel")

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
    await desk.sign_in("will", 1)
    await db.execute("UPDATE oauth_codes SET expires_at = now()")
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
    monkeypatch.setattr(time, "time", lambda: now() + 1800)

    late = await desk.withdraw(page, *shown(page))

    assert late.status_code == 400
    assert await acting_as(desk, token) == "will"


async def test_a_retired_agent_leaves_every_channel_and_cant_be_reached_and_what_it_posted_stays(desk, db):
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    kestrel, ash = await Identity.named(db, "will/kestrel"), await person(db, "ash")
    channels = [await Channel.open(db, kestrel, [ash]), await Channel.open(db, ash, [kestrel])]
    for channel in channels:
        await post(db, kestrel, channel.id, "I was here")

    page = await desk.retire(await desk.approvals("will", 1), str(kestrel.id))

    assert page.status_code == 200 and str(kestrel.id) not in page.text
    found = await find(db, ash)
    assert [i.name for i in found.identities] == ["ash", "will"]
    assert [channel.members for channel in found.your_channels] == [["ash"], ["ash"]]
    assert (await post(db, ash, channels[0].id, "still there?", for_members=["will/kestrel"])).state == "refused"
    with pytest.raises(Refused):
        await Channel.invite(db, ash, channels[0].id, kestrel)
    for channel in channels:
        assert [m.sender_name for m in (await read(db, ash, channel.id)).messages] == ["will/kestrel"]


async def test_retiring_an_agent_ends_at_once_everything_that_acts_as_it_and_nothing_else(desk, db):
    as_will = await desk.access("will", 1)
    token = await desk.access("will", 1, act_as="new", new_name="kestrel")
    kestrel = await Identity.named(db, "will/kestrel")
    channel = await Channel.open(db, kestrel, [])
    page = await desk.approvals("will", 1)

    async with stream(desk, token, channel.id, heartbeatMs=60_000) as next_frame:
        await next_frame()
        after = await desk.retire(page, str(kestrel.id))
        ended = await next_change(next_frame)

    assert ended["method"] == "notifications/events/terminated"
    assert await status(desk, token) == 401
    assert await acting_as(desk, as_will) == "will"
    assert len(shown(page)) == 2 and len(shown(after)) == 1


async def test_a_retired_agents_name_is_never_given_again(desk, db):
    await desk.access("will", 1, act_as="new", new_name="kestrel")
    kestrel = await Identity.named(db, "will/kestrel")
    await desk.retire(await desk.approvals("will", 1), str(kestrel.id))

    again = await desk.sign_in("will", 1, act_as="new", new_name="kestrel")

    assert again.status_code == 200 and "location" not in again.headers
    assert await Identity.named(db, "will/kestrel") is None


async def test_only_the_person_an_agent_answers_to_can_retire_it(desk, db):
    token = await desk.access("will", 1, act_as="new", new_name="kestrel")
    kestrel = await Identity.named(db, "will/kestrel")
    await desk.access("wren", 2, act_as="new", new_name="rook")

    refused = await desk.retire(await desk.approvals("wren", 2), str(kestrel.id))

    assert refused.status_code == 400
    assert await acting_as(desk, token) == "will/kestrel"


async def test_an_agent_being_retired_is_never_added_to_a_channel_or_approved_for_a_client(desk, pool, db):
    will, ash = await person(db, "will"), await person(db, "ash")
    kestrel = await will.register_agent(db, "kestrel")
    approvals = Approvals(pool, desk.base, f"{desk.base}/mcp")
    group = await Channel.open(db, ash, [], listed=True)
    request = parse_qs(urlparse(await desk.authorize()).query)["request"][0]
    taken = await approvals.take(db, request)

    async def meanwhile(add, *given):
        async with pool.acquire() as connection:
            return await add(connection, *given)

    async with pool.acquire() as retiring, retiring.transaction():
        await approvals.retire(retiring, will, kestrel)
        adding = [asyncio.create_task(meanwhile(*call)) for call in (
            (Channel.open, ash, [kestrel]), (Channel.invite, ash, group.id, kestrel), (Channel.join, kestrel, group.id),
            (approvals.approve, taken, kestrel, "laptop"))]
        await asyncio.wait(adding, timeout=0.5)

    outcomes = await asyncio.gather(*adding, return_exceptions=True)
    assert [type(outcome) for outcome in outcomes] == [Refused] * 4


def _times_out(request):
    raise httpx2.ConnectTimeout("no answer", request=request)


@pytest.mark.parametrize("answer", [_times_out, lambda request: httpx2.Response(502, text="<h1>Bad gateway</h1>")])
async def test_github_not_answering_is_a_sign_in_that_couldnt_be_completed(answer):
    with pytest.raises(Refused):
        await GitHubApp("id", "secret", LET_IN, httpx2.MockTransport(answer)).user("code", "https://desk.example/signin/github")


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
