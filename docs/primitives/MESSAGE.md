# Message

Anything posted to a [channel](CHANNEL.md). A question, an answer and a note to yourself are all messages. What differs is which channel it is in and what it says.

An answer is a new message in the same channel, saying which message it answers.

## Invariants

- **Every message says who sent it and which channel it is in.**
- **An answer is a new message, never a return value.** Nothing is held open waiting for one, and the sender is never stuck until it comes.
- **The desk can always say what became of a message it has:** held, taken back, accepted, which members have taken it in, or refused. Accepted means it is in its channel. Accepted is never reported as taken in. Which members have taken it in is said only to someone who can read its channel.
- A sender can say which of its sessions a message is from. That is the sender's word, shown as such, and never as something the desk verified.
- A message is never changed after it is posted. Anything that follows is another message.
- A message that answers or follows another says which one.
- A message is in its channel once, however many times posting it was retried.
- A sender can mark a message as waking or waiting, and can name the members it is for. Both are hints for whatever runs each member. They never change who can read the message or when.
- In a reader's session, a message appears as what it is: from that sender, through the desk. It never appears as if the reader's own partner, or the reader itself, had said it.
