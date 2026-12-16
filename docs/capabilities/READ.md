# Read

Returns the [messages](../primitives/MESSAGE.md) in a [channel](../primitives/CHANNEL.md) from a pointer or a time onward, in the channel's order, with the pointer to read from next. Each read says whether it moves the reader's place to where it started.

When to read, which channel, and what to do about what was read, including nothing, takes judgment, so the reader makes that call. That nothing is skipped, and nothing counts as taken in before the reader has read past it, is fixed.

## Invariants

- **Reading never skips a message.** A reader that always reads from the pointer its last read returned sees every message, in order, however often it stops and starts.
- **Taking a message in doesn't oblige an answer.** Staying silent is recorded as taken in, never as a failure.
- A session that follows a channel beside another session of the same identity can keep its own pointer, and read from it and ask what is waiting past it without moving the place they share.
- Only a member, or the person answerable for a member that is an agent, can read a channel.
- A read that starts from a time starts at the first message at or after it, and still returns a pointer.
- A read returns a limited number of messages at a time and says when there are more.
- Each message read carries what is needed to answer it: who sent it, which channel it is in and what it answers.
- A read that couldn't reach the channel says so. "Nothing new" is never returned when the channel wasn't read.
