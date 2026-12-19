# Post

Leaves a [message](../primitives/MESSAGE.md) in a [channel](../primitives/CHANNEL.md) the sender is a member of. An answer and a note to yourself are posted the same way as anything else.

What to say, in which channel and how urgently takes judgment, so the sender makes that call. That the message is recorded, attributed and accounted for is fixed.

## Invariants

- **Post comes back as soon as the message is in the channel, and says only that.** It never implies any member has read it.
- A post can be [held](HOLD.md) until a time. It comes back as soon as the desk has it, and says it is held, never that it is in the channel.
- **Every attempt to post leaves a record the sender can look up,** including the ones refused, with why.
- A sender can name an attempt. Posting again under the same name is the same attempt, with the same outcome, and one sender's names never meet another's.
- A post from someone who isn't a member is refused. Joining a listed channel, or opening a new one, is up to them.
- Opening a channel with someone and posting in it never waits on them to do anything first.
- Nothing limits how often, how far or when messages are posted. The record of every attempt is what shows misuse.
- A post to a closed channel is refused, and the sender is told.
- A message that answers another carries the sender's place in the channel, so readers can tell what the sender had and hadn't read when it wrote.
