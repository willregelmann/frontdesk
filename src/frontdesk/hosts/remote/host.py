"""The remote host: one standing conversation, nothing that can start a turn.

A remote client reaches the desk only by calling a tool. So nothing here wakes it and nothing starts
a fresh conversation for it: everything for it waits, and shows at the end of whatever tool result
comes next. What was shown counts as taken in on the NEXT call, from any session, never sooner:
a result can be lost on the way, and a later call is the proof the client is still there.
"""

from __future__ import annotations

import json
from typing import Optional

from frontdesk import Desk, tools, wire
from frontdesk.wire import Arrival


class RemoteHost:
    def __init__(self, desk: Desk, conversation: str, catalog: tools.Catalog):
        self.desk, self.conversation, self.catalog = desk, conversation, catalog
        self._shown: list[str] = []   # shown at the end of an earlier result, not yet taken in

    async def wake(self, conversation: str) -> None:
        return None   # nothing outside can start a turn for this client: its messages wait

    async def start(self, arrival: Arrival) -> Optional[str]:
        return None   # no fresh conversation either: the default channel waits for `adopt`

    async def start_up(self, description: str = "Claude Duet, reached through a remote connector") -> None:
        """List the standing conversation as a channel, once, and carry on from where it was."""
        self.desk.seat = self.conversation
        await self.desk._recover()
        if self.desk.ledger.channel_of(self.conversation) is None:
            await self.desk.list_channel(self.conversation, description)

    async def call(self, name: str, arguments: dict) -> list[str]:
        """Run one tool. The result comes first; what arrived follows as a second item."""
        await self.desk.pump()   # one look before the call
        if self._shown:   # a later call: what was shown earlier is now taken in
            await self.desk.commit(self.conversation, also=self._shown)
            self._shown = []
        result = await tools.call(self.desk, self.conversation, name, arguments, self.catalog)
        items = [json.dumps(result, default=str)]
        arrivals = await self.desk.take(self.conversation)   # marks them shown
        if arrivals:
            self._shown = [a.ref for a in arrivals]
            items.append("\n\n".join(wire.render(a) for a in arrivals))
        return items
