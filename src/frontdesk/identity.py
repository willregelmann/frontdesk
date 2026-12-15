"""Identity: anyone who can be reached through the desk (docs/primitives/IDENTITY.md)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import UUID

import asyncpg

from frontdesk.store import Refused

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_COLUMNS = "id, name, kind, answerable"


@dataclass(frozen=True)
class Identity:
    id: UUID
    name: str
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
        if not NAME.fullmatch(name.lower()):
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
    async def sign_in(cls, db: asyncpg.Connection, github_id: int, login: str) -> Identity:
        """The person GitHub vouches for. Their first sign-in registers them under their login."""
        row = await db.fetchrow(f"SELECT {_COLUMNS} FROM identities WHERE github_id = $1 AND left_at IS NULL",
                                github_id)
        if row:
            return cls._from(row)
        name = login.lower()
        if not NAME.fullmatch(name):
            raise Refused(f"{login!r} can't be a name here: use a-z, 0-9, '_' and '-'")
        try:
            row = await db.fetchrow(
                f"INSERT INTO identities (name, kind, github_id) VALUES ($1, 'person', $2) RETURNING {_COLUMNS}",
                name, github_id)
        except asyncpg.UniqueViolationError as exc:
            raise Refused(f"the name {name!r} is already taken") from exc
        return cls._from(row)

    async def register_agent(self, db: asyncpg.Connection, name: str) -> Identity:
        """Register an agent that answers to this person. Only a person's approval makes an agent."""
        if self.kind != "person":
            raise Refused("only a person can register an agent")
        name = name.strip().lower()
        if not NAME.fullmatch(name):
            raise Refused(f"{name!r} can't be a name here: use a-z, 0-9, '_' and '-'")
        try:
            row = await db.fetchrow(
                f"INSERT INTO identities (name, kind, answerable) VALUES ($1, 'agent', $2) RETURNING {_COLUMNS}",
                name, self.id)
        except asyncpg.UniqueViolationError as exc:
            raise Refused(f"the name {name!r} is already taken") from exc
        return Identity._from(row)

    async def agents(self, db: asyncpg.Connection) -> list[Identity]:
        rows = await db.fetch(
            f"SELECT {_COLUMNS} FROM identities WHERE answerable = $1 AND left_at IS NULL ORDER BY name", self.id)
        return [Identity._from(row) for row in rows]
