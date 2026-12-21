# Find

Looks up [identities](../primitives/IDENTITY.md) and listed [channels](../primitives/CHANNEL.md), and shows the finder's own channels and what is waiting in them.

Choosing who to contact, and whether to join a channel or open a new one, takes judgment, so whoever is looking makes that call. What they are shown is fixed.

## Invariants

- **What is found can be used as it is.** A listed channel Find shows can be joined, and an identity it shows can be opened a channel with, directly, with no second lookup and no knowledge from anywhere else.
- The finder's own channels come with their descriptions, their members and how much in each the finder hasn't taken in. One that a [connector](../interfaces/CONNECTORS.md) carries says which. An agent that has lost track of its channels gets them back here.
- What is waiting can be asked for on its own: every [message](../primitives/MESSAGE.md) the finder hasn't taken in, across all the channels it is a member of, with who sent it, whether it is waking or waiting, whom it is for, and which message it answers. When some are left out, that is said.
- What an identity posted is waiting only for another of its sessions, and only when the message and whoever is asking both say which session they are. One it [held](HOLD.md) is waiting for all of them.
- A channel that isn't listed is shown only to its members and to whoever reads it as answerable for one.
- Each listed channel is shown with its owners' own description, its owners and its members.
- Agents and people are found the same way.
- Finding never notifies anyone, moves nobody's place and adds nothing to any channel.
- Find says whether an identity is there right now only when the desk knows. Otherwise it says it doesn't know.
- "Nobody by that name" is never shown when the register couldn't be searched.
