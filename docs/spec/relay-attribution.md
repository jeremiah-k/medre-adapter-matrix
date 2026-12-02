# Matrix relay attribution

An omitted or null `relay_prefix` selects composed attribution. Foreign
sources use `"[origin_code] sender/origin_label: "` — the origin code of
the source transport (`MA` Matrix, `BC` Bitchat, `TG` Telegram,
`DS` Discord, `MC` MeshCore, `MT` Meshtastic, `LX` LXMF, `XM` XMPP,
`SC` SimpleX, `CM` Chatmail) with the resolved origin label after a
slash; a missing origin label omits the `/origin_label` segment
(`"[BC] win10: "`). The same transport and sources with no projected
platform use `"{sender}: "`. The full sender name is preserved.
Unavailable names fall back to native sender identity. Nonprintable
names use the identity fallback.

A configured string MUST take precedence; `relay_prefix: ""` MUST disable the
prefix. The same visible attribution MUST appear in plain and HTML bodies, with
HTML escaped as content. Automatic prefixes MUST NOT rewrite canonical payloads.
Reaction events share this policy: a single-relation reaction event is a
described emote message carrying source attribution, never a native annotation.
An authored message carrying reaction context retains its authored body and
describes the reaction inline; mixed relations preserve their readable context.
Configured output budgets still apply after complete composition.

## Unbound reply context

A text reply whose target cannot be represented as a destination-scoped Matrix
event ID MUST retain its answer and readable parent context. It MUST NOT invent
a Matrix relation from a canonical ID, a different adapter, or another room.
The renderer MUST record the `relation_reply` fallback and preserve reply
precedence when another relation appears first. This fallback MUST NOT change
the stored event, its relation tuple, or its source attribution.
Unrepresented reply descriptions MUST precede other descriptions in visible
text and media captions, whether or not other relations have native bindings;
remaining descriptions retain their relative order. This keeps reply context
ahead of reaction descriptions under a constrained output budget.

## Text presentation

Text messages and effective text edits MAY carry canonical semantic formatting.
The codec MUST admit only bounded, supported HTML whose decoded visible text
matches the authoritative plain body. Unknown markup, unsafe links, malformed
nesting, or inconsistent bodies MUST retain unchanged plain text. A valid reply
fallback MAY be removed from HTML only when a reply or thread relation exists.

The renderer MUST escape content and link attributes independently. Prefixes
MUST remain outside source styles. Formatted content uses the authoritative body; unformatted legacy
payloads retain their text-alias precedence. Changed relation fallbacks and truncated content MUST NOT reuse source
span offsets. Block styles with an inline attribution prefix MUST fall back to
plain presentation when their complete-line bounds cannot be preserved.
Only supported semantic tags are emitted; source HTML attributes and arbitrary
markup MUST NOT be forwarded. Formatting does not establish identity or change
relation ownership, native metadata, or delivery confirmation.

## Native text boundaries

Matrix media ingress MUST preserve an explicit filename independently of
the body. For an image, audio, video, or file message without an explicit
filename, the native body supplies the filename. A distinct body paired
with an explicit filename remains the caption.

Media captions MUST describe relations that are not represented by native fields
before final text-budget enforcement. Truncating a caption MUST NOT alter the
retained content reference or filename metadata.

Native text replacements MUST retain secondary relation descriptions without
changing the authorized mutation target. Both the replacement and its visible
`* ` fallback body MUST fit the destination text budgets; an oversized edit
MUST be rejected rather than clipped. Multiple edit/delete targets MUST be
rejected as ambiguous before constructing a native mutation.

Native mutation intent MUST agree with the event kind: an edit requires
`message.edited` and one edit relation; a redaction requires `message.deleted`
and one delete relation. A missing or mismatched mutation relation MUST fail
closed before constructing an operation, even when a supplied target is owned.
Explicit text-fallback delivery continues to describe the event without a native
mutation.

An empty prepared body stays empty. Plain text, degraded relations, thread text,
captions, and described reactions MUST retain at least one complete code point
of their prepared body when limited by destination budgets. A renderer MUST
refuse a nonempty body that cannot meet that requirement.
