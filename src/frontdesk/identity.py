"""Identity: anyone who can be reached through the desk (docs/primitives/IDENTITY.md)."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

import asyncpg

from frontdesk.store import Refused

NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")   # one a person or an agent is given
_COLUMNS = "id, name, kind, answerable"


def _name(given: str) -> str:
    """The name a person or an agent is registered under."""
    name = given.lower()
    if not NAME.fullmatch(name):
        raise Refused(f"{given!r} can't be a name here: use a-z, 0-9, '.', '_' and '-'")
    return name


@dataclass(frozen=True)
class Identity:
    id: UUID
    name: str   # a person's own, or an agent's under its person's: "will/ash"
    kind: str
    answerable: UUID | None

    @classmethod
    def _from(cls, row: asyncpg.Record) -> Identity:
        return cls(id=row["id"], name=row["name"], kind=row["kind"], answerable=row["answerable"])

    @classmethod
    async def get(cls, db: asyncpg.Connection, id: UUID) -> Identity | None:
        row = await db.fetchrow(f"SELECT {_COLUMNS} FROM identities WHERE id = $1 AND left_at IS NULL", id)
        return cls._from(row) if row else None

    @classmethod
    async def named(cls, db: asyncpg.Connection, name: str) -> Identity | None:
        if not all(NAME.fullmatch(part) for part in name.lower().split("/")):
            return None
        row = await db.fetchrow(
            f"SELECT {_COLUMNS} FROM identities WHERE name = $1 AND left_at IS NULL", name.lower())
        return cls._from(row) if row else None

    @classmethod
    async def resolve(cls, db: asyncpg.Connection, names: list[str]) -> list[Identity]:
        """The listed identities with these names. Refuses, naming every one that isn't listed."""
        found, missing = [], []
        for name in dict.fromkeys(n.lower() for n in names):
            identity = await cls.named(db, name)
            (found if identity else missing).append(identity or name)
        if missing:
            raise Refused(f"nobody listed as {', '.join(missing)}")
        return found

    @classmethod
    async def listed(cls, db: asyncpg.Connection) -> list[Identity]:
        rows = await db.fetch(f"SELECT {_COLUMNS} FROM identities WHERE left_at IS NULL ORDER BY name")
        return [cls._from(row) for row in rows]

    @classmethod
    @asynccontextmanager
    async def staying(cls, db: asyncpg.Connection, identities: Iterable[Identity]) -> AsyncIterator[None]:
        """A transaction in which none of these identities can leave. Refuses if one already has. Take it before
        locking a channel: an identity that leaves is locked first, and then each of its channels."""
        names = {identity.id: identity.name for identity in identities}
        async with db.transaction():
            for row in await db.fetch("SELECT id FROM identities WHERE id = ANY($1) AND left_at IS NULL FOR SHARE",
                                      list(names)):
                del names[row["id"]]
            if names:
                raise Refused(f"nobody listed as {', '.join(names.values())}")
            yield

    @classmethod
    async def sign_in(cls, db: asyncpg.Connection, github_id: int, login: str) -> Identity:
        """The person GitHub vouches for. Their first sign-in registers them under their login."""
        row = await db.fetchrow(f"SELECT {_COLUMNS} FROM identities WHERE github_id = $1 AND left_at IS NULL",
                                github_id)
        if row:
            return cls._from(row)
        name = _name(login)
        try:
            row = await db.fetchrow(
                f"INSERT INTO identities (name, kind, github_id) VALUES ($1, 'person', $2) RETURNING {_COLUMNS}",
                name, github_id)
        except asyncpg.UniqueViolationError as exc:
            raise Refused(f"the name {name!r} is already taken") from exc
        return cls._from(row)

    @classmethod
    async def sign_in_as(cls, db: asyncpg.Connection, name: str) -> Identity:
        """The person of this name, when the desk already knows it is them. Their first sign-in registers them."""
        name = _name(name)
        await db.execute("INSERT INTO identities (name, kind) VALUES ($1, 'person') ON CONFLICT (name) DO NOTHING", name)
        row = await db.fetchrow(
            f"SELECT {_COLUMNS} FROM identities WHERE name = $1 AND kind = 'person' AND left_at IS NULL", name)
        if row is None:
            raise Refused(f"the name {name!r} is already taken")
        return cls._from(row)

    async def register_agent(self, db: asyncpg.Connection, name: str) -> Identity:
        """Register an agent that answers to this person, named under them. Only a person's approval makes an agent."""
        if self.kind != "person":
            raise Refused("only a person can register an agent")
        name = _name(name.strip())
        try:
            row = await db.fetchrow(
                f"INSERT INTO identities (name, kind, answerable) VALUES ($1, 'agent', $2) RETURNING {_COLUMNS}",
                f"{self.name}/{name}", self.id)
        except asyncpg.UniqueViolationError as exc:
            raise Refused(f"you already have an agent named {name!r}, or had one: a name is never given again") from exc
        return Identity._from(row)

    async def agents(self, db: asyncpg.Connection) -> list[Identity]:
        rows = await db.fetch(
            f"SELECT {_COLUMNS} FROM identities WHERE answerable = $1 AND left_at IS NULL ORDER BY name", self.id)
        return [Identity._from(row) for row in rows]

    async def agent(self, db: asyncpg.Connection, id: str) -> Identity:
        """The agent with this id, for the person it answers to."""
        for agent in await self.agents(db):
            if str(agent.id) == id:
                return agent
        raise Refused("you don't answer for that agent")

    async def unlist_agent(self, db: asyncpg.Connection, agent: Identity) -> None:
        """Unlist an agent that answers to this person, for good. `Approvals.retire` is everything that goes with it."""
        left = await db.fetchval("UPDATE identities SET left_at = now() WHERE id = $1 AND answerable = $2 "
                                 "AND left_at IS NULL RETURNING id", agent.id, self.id)
        if left is None:
            raise Refused("you don't answer for that agent")
