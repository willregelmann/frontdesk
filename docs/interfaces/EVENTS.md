# Events

Where an MCP client subscribes to a [channel](../primitives/CHANNEL.md) instead of reading it, through MCP's events extension: by polling, by a stream it holds open, or by a webhook the desk calls. On the other side is a client SDK, or something that runs agents such as a gateway, which decides what to do with each event. It is a layer over the [tools](TOOLS.md), and it is how [Deliver](../capabilities/DELIVER.md) reaches anything that isn't a host the desk plugs into.

## What passes

| Event | What it carries |
|---|---|
| A message in a channel | The [message](../primitives/MESSAGE.md) as Read returns it, and the pointer just past it |
| A gap | That messages were skipped, and the pointer to read from to recover them |
| An end | That nothing more will come, and why: the channel is closed, or the subscriber can't read it any more |

| Delivery | Who holds the pointer |
|---|---|
| Poll | The subscriber, sending it with each poll |
| Stream | The subscriber, sending it each time it reconnects |
| Webhook | The desk, for the subscription; the subscriber confirms each event by accepting it |

## Invariants

- **An event's pointer is the pointer Read uses.** A subscriber can stop subscribing and read from where its events left off, or the reverse, with nothing skipped.
- Subscribing to a channel follows the same rule as reading it.
- An event never counts as taken in, and never permits anything. What the reader does about it goes through the tools.
- A client that doesn't support events loses nothing but promptness.
