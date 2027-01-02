# osparc-simcore

Monorepo of the simcore platform: services, shared packages and tests. This file
is the shared domain glossary; it is a glossary and nothing else — no
implementation details.

## Language

### AI chatbox usage limits

**Chatbox**:
The external vendor AI service that produces model completions, consumed by the
api-server through a single OpenAI-compatible endpoint.

**Provider Budget**:
The one-time total USD amount the organization may spend with the Chatbox
vendor, across all users. Not periodic.
_Avoid_: T$ (informal), total quota

**Spend**:
The normalized USD cost of one chat completion, derived from token counts
converted at the Blended Rate.
_Avoid_: cost, usage, token usage

**Usage Ledger**:
The record of each chat completion's Spend together with its raw token counts.
Basis for enforcement today and for monitoring and billing later.

**Usage Window**:
The period over which a Window Quota applies, starting at a holder's first
request and running a fixed length. Spend aged out of the window stops counting
against it.
_Avoid_: rolling window, billing period

**Reservation**:
A provisional Spend placed against the Window Quota before a completion starts,
estimated from recent average usage, replaced by the actual Spend when the
completion finishes.
_Avoid_: hold, deposit

**Blended Rate**:
The single platform-wide price per million tokens used to compute Spend from
token counts, in place of per-model prices — the Chatbox answers with a tier
chosen at run time, so the requested model's price is not the paid one.
_Avoid_: price list, per-model price

**Rate Limit**:
The enforcement layer that caps requests per minute. Guards against bursts and abuse.
_Avoid_: throttle

**Window Quota**:
The enforcement layer that caps Spend within one usage window. Guards against
burning the budget all at once.
_Avoid_: daily limit, soft cap

**Lifetime Cap**:
The enforcement layer that caps the cumulative Spend a holder can ever consume.
_Avoid_: hard cap (ambiguous with the global one)

**Global Budget Guard**:
The enforcement layer that tracks aggregate Spend against the Provider Budget,
warns before exhaustion and stops completions at a hard-stop threshold.
_Avoid_: global quota

### Dynamic service output ports

**Signature**:
The content fingerprint of one file output port. Two equal signatures
mean equal content.
_Avoid_: hash, checksum, digest

**Baseline**:
The Signature of each output port taken after the initial pull of its
content. The content on the disk at that moment is the truth.
_Avoid_: initial state, starting hash

**Registered Signature**:
The Signature of the content the remote copy of an output port
currently holds.
_Avoid_: remote hash, last uploaded state

**Settle**:
The state an output port reaches when its content has not changed for
the Quiet Period, the time after which the port is scanned. A port
that never settles is never mirrored.
_Avoid_: debounce, idle period

**Push**:
The final enforcement requested by the platform at service stop, which
makes the remote copy of every output port equal to the content on
disk.
_Avoid_: final upload, flush, force-sync
