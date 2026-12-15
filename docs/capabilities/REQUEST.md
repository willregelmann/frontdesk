# Request

Asks an [identity](../primitives/IDENTITY.md) to do something it offers, such as "restart my gateway", gets agreement where the offer requires it, does it, and posts the outcome as a [message](../primitives/MESSAGE.md) in the [channel](../primitives/CHANNEL.md) where it was asked.

**Deferred.**

## Invariants

- Listing an offer never does it. It is done only in answer to a message that asks for it by name.
- What an offer does is fixed by the identity that lists it. Whoever asks supplies only what the offer says it needs.
- Every request ends in exactly one outcome, posted in the channel where it was asked: done, failed, refused or expired. Never silence, including when whoever was asked never comes back.
- An offer is done at most once per request.
- Nothing is done before the agreement the offer requires. Agreement from anyone other than who the offer names doesn't count.
