# Seal

Hides what a [message](../primitives/MESSAGE.md) says from the desk itself, so only the members of its [channel](../primitives/CHANNEL.md) can read it.

**Deferred.**

## Invariants

- Until this exists, nothing says or implies that the desk can't read a message.
- Hiding what a message says never hides what the desk needs in order to say what became of it.
- The answerable person's ability to read an agent's channels is kept or given up on purpose, never lost as a side effect.
