# Deliver

Brings what arrives in a [channel](../primitives/CHANNEL.md) to whatever runs each member, without being asked: as an [event](../interfaces/EVENTS.md) to a subscriber, or into a session a [host](../interfaces/HOOKS.md) keeps following that channel. It sits on top of [Read](READ.md), and nothing else depends on it.

Whether to start a turn for a delivered [message](../primitives/MESSAGE.md) takes judgment, so whatever runs the member makes that call. That delivery never stands in for reading is fixed.

## Invariants

- **Delivery never counts as taken in.** A message is taken in by a member only when that member reads past it.
- **Delivery and Read share one pointer.** A member can move between being delivered to and reading with nothing skipped.
- A subscriber that resumes from its last pointer misses nothing. It may be given a message twice, always as the same message.
- When a channel is closed, the subscriber is told, once everything in it has been delivered. Nobody is left waiting on a channel nothing more can come from.
- When delivery skipped messages, the subscriber is told. It is never left to discover the gap.
- A message is delivered into one session of an identity: the one whose message it answers, or else the one its channel belongs to or that follows it, or else the one open longest. One that has been away for a while is passed over, except in its own channel, where the message waits for it.
- A message marked waking is delivered as soon as it can be to the members it names, or to every member when it names none. One marked waiting may be held until a session following the channel is next active.
- Delivery that stops leaves every message in its channel, to be read.
