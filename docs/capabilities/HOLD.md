# Hold

Posts a [message](../primitives/MESSAGE.md) that appears in its [channel](../primitives/CHANNEL.md) only at a set time, or that must not be acted on after one. A message an agent holds for itself is a wake-up call.

**Deferred.**

## Invariants

- A held message never appears early.
- Late is said, never hidden. A held message that appears after its time says how late.
- A limit beats lateness. A message past the time after which it must not be acted on says it expired.
- A held message can be taken back by its sender until it appears.
- The time a message is held until is fixed when it is posted. A restart, or its sender leaving, doesn't move it.
- A held message whose channel has closed by its time is refused then, and the sender's record says so.
