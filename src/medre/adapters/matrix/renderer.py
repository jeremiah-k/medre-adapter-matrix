"""Matrix renderer for target-specific event rendering.

The :class:`MatrixRenderer` converts canonical events into Matrix-ready
content payloads (``m.room.message`` dicts with ``msgtype``, ``body``,
optional ``m.relates_to``, and a MEDRE metadata envelope).

This renderer is owned by the Matrix adapter package and is registered
with the rendering pipeline.

Selection is via the rendering pipeline's platform registry: when the
pipeline populates the adapter's platform as ``"matrix"``, the renderer
matches on that platform string directly.

**Supported relation types**: text messages, native replies, native
threads, native edits (``m.replace``), and reaction events (described
``m.emote`` messages — see :meth:`MatrixRenderer._render_reaction`).
An authored message carrying a reaction relation retains its body.
Native deletes render as ``redact_event`` operations.

Every native render emits a closed
:class:`~medre.adapters.matrix.outbound.MatrixOutboundOperation`
envelope under the single ``_matrix_operation`` payload key;
``MatrixAdapter.deliver`` pops and dispatches it before transport.

**Mutation authorization**: edits and deletes render natively only when
the relation's core-computed ``target_fact.status == "bound_owned"``.
A mutation that reaches native rendering without that fact raises
:class:`MatrixNativeMutationError` (renderer-level fail-close) — it
never degrades into an ordinary message.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping

from medre.adapters.metadata import project_source_fields
from medre.core.events import CanonicalEvent, EventRelation
from medre.core.events.attachments import (
    attachment_descriptor_from_event_payload,
)
from medre.core.events.kinds import EventKind
from medre.core.rendering.attribution import (
    RelayAttribution,
    format_checked_relay_prefix,
    resolve_relay_attribution,
)
from medre.core.rendering.relations import (
    compose_relation_text,
    describe_reaction,
    destination_native_message_id,
    reaction_key,
)
from medre.core.rendering.renderer import (
    RenderingContext,
    RenderingResult,
)
from medre.core.rendering.text_helpers import (
    extract_event_text,
    truncate_text,
    truncate_text_bytes,
)
from msgspec.structs import replace as replace_event

from medre.adapters.matrix.metadata import build_matrix_metadata_content
from medre.adapters.matrix.outbound import MatrixOutboundOperation

from .styling import render_payload, source_text

# Transport-neutral media kind → Matrix wire msgtype.  Unknown or missing
# kinds deliberately fall back to ``m.file`` — never a guessed image/exec.
_MEDIA_MSGTYPE_BY_KIND: dict[str, str] = {
    "image": "m.image",
    "audio": "m.audio",
    "video": "m.video",
    "file": "m.file",
}

# Stable non-success reason for rejected media edits (input or target).
_MEDIA_EDIT_UNSUPPORTED = "attachment_edit_unsupported"

# Origin codes by source platform. The tag names the ORIGIN transport of
# a relayed message: ``[BC]`` marks a Bitchat source even on a Matrix
# target.
_ORIGIN_CODES: dict[str, str] = {
    "matrix": "MA",
    "bitchat": "BC",
    "telegram": "TG",
    "discord": "DS",
    "meshcore": "MC",
    "meshtastic": "MT",
    "lxmf": "LX",
    "xmpp": "XM",
    "simplexchat": "SC",
    "chatmail": "CM",
}


def _composed_default_template(attr: RelayAttribution) -> str:
    """Pick the default attribution template from projected origin data.

    Foreign sources carry the origin-code tag and the ``/{origin_label}``
    segment when a label resolved; the same transport and unknown origins
    render the untagged sender.
    """
    platform = attr.source_platform
    code = _ORIGIN_CODES.get(platform) if platform is not None else None
    if code is None or platform == "matrix":
        return "{sender}: "
    if attr.source_origin_label:
        return f"[{code}] {{sender}}/{{origin_label}}: "
    return f"[{code}] {{sender}}: "


class MatrixNativeMutationError(RuntimeError):
    """Fail-close signal: an unauthorized native mutation reached rendering.

    Raised by the Matrix renderer when an edit or delete arrives in
    native mode without a ``bound_owned`` relation target fact.  The
    core delivery gate should have suppressed the delivery before
    rendering; this render-time guard is defense-in-depth so a missing
    suppression can never degrade a mutation into an ordinary message
    (which would fabricate content) or an unauthorized redaction.
    """


class MatrixAttachmentUnavailableError(RuntimeError):
    """Fail-close signal: retained attachment content is not deliverable.

    Rendered when a ``message.file`` event's canonical descriptor is
    explicitly unavailable (policy disabled, content never retained,
    quota-rejected, …) or absent.  The message carries the stable reason
    code ``attachment_unavailable:<reason>`` so delivery evidence explains
    capability-versus-availability.  A text substitute is never sent.
    """


def _find_relation(
    relations: tuple[EventRelation, ...],
    relation_type: str,
) -> EventRelation | None:
    """Return the first relation of *relation_type*, or ``None``.

    Relation tuple order is incidental; scanning keeps thread+reply and
    edit+reply rendering order-independent.
    """
    for rel in relations:
        if rel.relation_type == relation_type:
            return rel
    return None


def _reply_first(event: CanonicalEvent) -> CanonicalEvent:
    """Prioritize visible reply context without changing canonical relation order."""
    ordered = tuple(
        sorted(event.relations, key=lambda rel: rel.relation_type != "reply")
    )
    if ordered == event.relations:
        return event
    return replace_event(event, relations=ordered)


class MatrixRenderer:
    """Renderer for Matrix presentation targets.

    Produces ``m.room.message`` content dicts with ``m.text`` msgtype,
    a body string, optional relation metadata (replies and reactions),
    and a MEDRE provenance envelope.

    Selection is via the pipeline's platform registry.
    """

    name: str = "matrix"

    _PLATFORM: str = "matrix"
    """Internal platform identifier for matching via ``target_platform``."""

    def __init__(
        self,
        *,
        source_attribution: dict[str, Any] | None = None,
        configs: Mapping[str, Any] | None = None,
    ) -> None:
        self._source_attribution: dict[str, Any] = dict(source_attribution or {})
        self._configs: dict[str, Any] = dict(configs or {})

    # ------------------------------------------------------------------
    # Source-adapter config resolution
    # ------------------------------------------------------------------

    def _get_matrix_relay_prefix(
        self, event: CanonicalEvent, target_adapter: str = ""
    ) -> str | None:
        """Resolve matrix relay prefix for rendering.

        Resolution order:
        Target-local ``None`` selects automatic attribution. An explicit empty
        string disables prefixes. Without a target config, remain neutral.
        """
        # Target-local: look up target adapter in Matrix configs
        if target_adapter and self._configs:
            target_cfg = self._configs.get(target_adapter)
            if target_cfg is not None:
                return getattr(target_cfg, "relay_prefix", "")
        return ""

    def _build_source_attribution(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext | None = None,
    ) -> RelayAttribution:
        """Build a ``RelayAttribution`` from the source_attribution registry
        and native metadata.

        Shared helper used by both :meth:`_apply_matrix_relay_prefix` and
        :meth:`_format_reaction_prefix` to avoid duplicating the
        origin_label / platform_hint / projection logic.

        Origin_label precedence: ``ctx.source_origin_label`` (when not
        ``None``, including explicit ``""``) > attribution snapshot > adapter
        registry > ``None``.
        """

        source_info = self._source_attribution.get(event.source_adapter)
        native_data: dict[str, object] = {}
        if event.metadata and event.metadata.native:
            native_data = dict(event.metadata.native.data)

        platform_hint = getattr(source_info, "platform", None) if source_info else None
        projected = project_source_fields(
            native_data,
            source_adapter=event.source_adapter,
            source_transport_id=event.source_transport_id,
            platform_hint=platform_hint,
        )

        return resolve_relay_attribution(
            event,
            source_origin_label=ctx.source_origin_label if ctx else None,
            configured_origin_label=getattr(source_info, "origin_label", None),
            source_attribution=ctx.source_attribution if ctx else None,
            projected_fields=projected,
        )

    # ------------------------------------------------------------------
    # Capability check
    # ------------------------------------------------------------------

    def can_render(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
    ) -> bool:
        """Return ``True`` when *ctx.target_platform* is ``"matrix"``.

        Parameters
        ----------
        event:
            The canonical event to check (not used for discrimination).
        ctx:
            Frozen rendering context with target identity, delivery
            strategy, and capability metadata.

        Returns
        -------
        bool
            Whether this renderer handles events for the given adapter.
        """
        return ctx.target_platform == self._PLATFORM

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    async def render(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
    ) -> RenderingResult:
        """Render a canonical event into a Matrix content payload.

        The rendered payload includes:

        * ``msgtype``: ``"m.text"`` (or ``"m.emote"`` for reactions)
        * ``body``: extracted text from the event payload
        * ``medre.envelope``: provenance metadata
        * ``m.relates_to``: added for replies

        **Strategy fallback** — when ``ctx.delivery_strategy`` is
        ``"fallback_text"``, relation semantics other than reactions are
        degraded into plain text within the Matrix payload body.  Native
        ``m.relates_to`` fields are **not** emitted.  The body is
        produced using the same deterministic wording as
        :class:`~medre.core.rendering.text.TextRenderer` so that relation
        information is preserved as readable text.  The result carries
        ``fallback_applied="strategy_fallback_text"``.

        **Reactions** — every delivered reaction crosses a network
        boundary and is emitted through the bridge's own session
        identity, so single-relation reaction events render as described ``m.emote``
        messages regardless of delivery strategy or target resolution: a
        native ``m.reaction`` annotation would carry the bridge identity
        instead of the reacting source user, and Matrix annotation
        idempotency would collapse same-key reactions from different
        source users into one event.  See :meth:`_render_reaction`.

        **Native / direct mode** — replies preserve ``m.in_reply_to``.

        Threads render as native ``m.thread`` events rooted at the bound
        destination thread root.  Edits render ``m.replace`` /
        ``m.new_content`` events; deletes render ``redact_event``
        operations (mutation-authorized facts only — see
        :class:`MatrixNativeMutationError`).

        Every native render wraps its wire content in a closed
        ``send_event`` (or ``redact_event``) operation envelope under
        the ``_matrix_operation`` payload key.

        Parameters
        ----------
        event:
            The canonical event to render.
        ctx:
            Frozen rendering context with target identity, delivery
            strategy, capability metadata, and text budgets.

        Returns
        -------
        RenderingResult
            The rendered Matrix content dict wrapped in a result.
        """
        for relation in event.relations:
            if relation.relation_type == "reaction":
                reaction_key(relation)
        target_adapter = ctx.target_adapter
        target_channel = ctx.target_channel
        delivery_strategy = ctx.delivery_strategy
        is_fallback = delivery_strategy == "fallback_text"

        relations = event.relations
        edit_rel = _find_relation(relations, "edit")
        delete_rel = _find_relation(relations, "delete")
        thread_rel = _find_relation(relations, "thread")
        reply_rel = _find_relation(relations, "reply")
        reaction_rel = _find_relation(relations, "reaction")

        # A reaction is effective only when no higher-precedence relation
        # claims the event: mutations, media, and threads return before
        # reaction handling, and a reply wins the remaining tie
        # deterministically.  An effective reaction renders as a described
        # emote in BOTH delivery strategies — see _render_reaction.
        selected_reaction = (
            reaction_rel
            if (
                reaction_rel is not None
                and len(relations) == 1
                and reply_rel is None
                and edit_rel is None
                and delete_rel is None
                and thread_rel is None
                and event.event_kind == EventKind.MESSAGE_REACTED
            )
            else None
        )

        # ------------------------------------------------------------------
        # Fallback-text path: degrade relations into plain text body
        # ------------------------------------------------------------------
        if is_fallback and selected_reaction is None:
            return self._render_fallback_text(event, ctx)

        mutations = [
            rel for rel in relations if rel.relation_type in ("edit", "delete")
        ]
        if len(mutations) > 1:
            raise MatrixNativeMutationError(
                "native mutation refused: multiple mutation targets are ambiguous"
            )
        expected_mutation = {
            EventKind.MESSAGE_EDITED: "edit",
            EventKind.MESSAGE_DELETED: "delete",
        }.get(event.event_kind)
        if (mutations or expected_mutation is not None) and (
            not mutations or mutations[0].relation_type != expected_mutation
        ):
            raise MatrixNativeMutationError(
                "native mutation refused: event kind and mutation relation must match"
            )

        # ------------------------------------------------------------------
        # Native / direct path (described reactions in any strategy)
        # ------------------------------------------------------------------

        # Mutations are fail-closed operations: they either render as
        # authorized native mutations or raise — never ordinary messages.
        if edit_rel is not None:
            return self._render_edit(event, ctx, edit_rel)
        if delete_rel is not None:
            return self._render_delete(event, ctx, delete_rel)

        # File/media events render as closed send_media operations when
        # retained content exists; an unavailable descriptor fails closed
        # with a stable reason instead of degrading to a text message.
        # This precedes thread handling: media inside a thread carries its
        # thread/reply relation inside the media template.
        if event.event_kind == EventKind.MESSAGE_FILE:
            return self._render_media(event, ctx, thread_rel, reply_rel)

        # Thread rendering with reply-fallback parent semantics.  If the root
        # is unbound, an independently bound explicit reply parent is retained
        # as a plain reply; otherwise the event degrades to an ordinary
        # message.  _render_thread owns that decision.
        if thread_rel is not None:
            return self._render_thread(event, ctx, thread_rel, reply_rel)

        if (
            reply_rel is not None
            and self._matrix_target_event_id(reply_rel, target_adapter, target_channel)
            is None
        ):
            result = self._render_fallback_text(event, ctx)
            return replace(result, fallback_applied="relation_reply")

        body = source_text(event.payload)
        if not selected_reaction:
            body = compose_relation_text(
                _reply_first(event),
                body,
                represented=(reply_rel,) if reply_rel is not None else (),
            )

        # Reactions manage their own prefix metadata inside the described
        # emote body; every other shape carries the body-level relay
        # prefix.
        _is_reaction = selected_reaction is not None

        # Apply relay prefix for mesh→Matrix direction (skip for reactions;
        # reactions produce their own prefix in the described emote body).
        reaction_prefix_meta: dict[str, object] = {}
        if _is_reaction:
            prefix_meta: dict[str, object] = {}
        else:
            body, prefix_meta = self._apply_matrix_relay_prefix(
                event, body, target_adapter, ctx
            )

        content: dict[str, object] = {
            "msgtype": "m.text",
            "body": body,
            "format": "org.matrix.custom.html",
            "formatted_body": self._render_body_html(event, body),
        }

        truncated = False
        truncation_meta: dict[str, object] = {}

        # Handle relations — reply and reaction.  Relation tuple order is
        # incidental; mutation/thread cases were handled above and reply wins
        # the remaining tie deterministically.  The send event type is always
        # ``m.room.message``: reactions are described emote messages, so no
        # branch varies the event type.
        if reply_rel is not None:
            rel = reply_rel
            mx_event_id = self._matrix_target_event_id(
                rel, target_adapter, target_channel
            )
            if mx_event_id:
                # Matrix-native reply — render m.in_reply_to with Matrix event ID.
                # No manual fallback quoting: Matrix clients handle display
                # via m.relates_to.m.in_reply_to natively.
                content["body"] = body
                content["m.relates_to"] = {
                    "m.in_reply_to": {
                        "event_id": mx_event_id,
                    }
                }

        elif selected_reaction is not None:
            reaction_prefix_meta = self._render_reaction(
                selected_reaction,
                content,
                target_adapter,
                event,
                ctx,
            )
            # Reactions bypass the ordinary fallback-text renderer.  Apply
            # both budgets to their complete attributed body, including the
            # intentional emote line break, before building HTML or metadata.
            described_body = content["body"]
            assert isinstance(described_body, str)
            bounded_body, truncated, truncation_meta = self._bound_rendered_body(
                described_body, ctx
            )
            content["body"] = bounded_body
            # The first two characters are the emote's presentation break
            # ("\n "), encoded by the HTML paragraph boundary instead.
            # Truncation may leave only part of that prefix.
            content["formatted_body"] = self._text_to_html(bounded_body[2:])

        if not _is_reaction:
            bounded_body, truncated, truncation_meta = self._bound_rendered_body(
                body, ctx
            )
            if truncated:
                content["body"] = bounded_body
                content["formatted_body"] = self._text_to_html(bounded_body)

        # Embed metadata envelope
        self._embed_metadata(event, ctx, content)

        metadata: dict[str, object] = {
            "renderer": self.name,
            "matrix_operation": "send_event",
        }
        metadata.update(prefix_meta)
        metadata.update(reaction_prefix_meta)
        metadata.update(truncation_meta)
        self._note_rendered_text(metadata, content)

        operation = MatrixOutboundOperation.send_event("m.room.message", content)

        return RenderingResult(
            event_id=event.event_id,
            target_adapter=target_adapter,
            target_channel=target_channel,
            payload=operation.to_payload(),
            metadata=metadata,
            truncated=truncated,
            fallback_applied=(
                "strategy_fallback_text" if _is_reaction and is_fallback else None
            ),
        )

    # ------------------------------------------------------------------
    # Fallback-text rendering
    # ------------------------------------------------------------------

    @staticmethod
    def _bound_rendered_body(
        body: str, ctx: RenderingContext
    ) -> tuple[str, bool, dict[str, object]]:
        """Limit the final wire body by characters, then by UTF-8 bytes.

        Return the bounded text and the same truncation evidence for plain
        fallback messages and attributed reaction emotes.
        """
        original_length = len(body)
        original_text_bytes = len(body.encode("utf-8"))
        truncated = False
        if ctx.max_text_chars is not None:
            body, truncated = truncate_text(body, max_text_chars=ctx.max_text_chars)
        if ctx.max_text_bytes is not None:
            body, byte_truncated, _, _ = truncate_text_bytes(
                body, max_text_bytes=ctx.max_text_bytes
            )
            truncated = truncated or byte_truncated
        metadata: dict[str, object] = {}
        if truncated:
            metadata.update(
                original_length=original_length,
                original_text_bytes=original_text_bytes,
                rendered_text_bytes=len(body.encode("utf-8")),
            )
            if ctx.max_text_bytes is not None:
                metadata["max_text_bytes"] = ctx.max_text_bytes
        return body, truncated, metadata

    def _render_fallback_text(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
    ) -> RenderingResult:
        """Render event with degraded relation text for fallback_text strategy.

        Produces a valid Matrix content payload (``msgtype``/``body``/MEDRE
        envelope) without native ``m.relates_to`` fields.  Relation
        semantics are expressed as deterministic plain text in the
        ``body`` using the same wording as
        :class:`~medre.core.rendering.text.TextRenderer`.

        Sets ``fallback_applied="strategy_fallback_text"`` on the result.
        """
        degraded_text = extract_event_text(_reply_first(event))

        # Apply relay prefix for mesh→Matrix direction BEFORE truncation
        # so that the final body (prefix + text) respects the text budget.
        body, prefix_meta = self._apply_matrix_relay_prefix(
            event, degraded_text, ctx.target_adapter, ctx
        )

        # Limit the final body after adding attribution, just as for
        # described reaction emotes.
        body, truncated, truncation_meta = self._bound_rendered_body(body, ctx)

        content: dict[str, object] = {
            "msgtype": "m.text",
            "body": body,
            "format": "org.matrix.custom.html",
            "formatted_body": self._text_to_html(body),
        }

        # Embed metadata envelope
        self._embed_metadata(event, ctx, content)

        result_metadata: dict[str, object] = {
            "renderer": self.name,
            "matrix_operation": "send_event",
        }
        result_metadata.update(prefix_meta)
        result_metadata.update(truncation_meta)
        self._note_rendered_text(result_metadata, content)

        operation = MatrixOutboundOperation.send_event("m.room.message", content)

        return RenderingResult(
            event_id=event.event_id,
            target_adapter=ctx.target_adapter,
            target_channel=ctx.target_channel,
            payload=operation.to_payload(),
            metadata=result_metadata,
            truncated=truncated,
            fallback_applied="strategy_fallback_text",
        )

    # ------------------------------------------------------------------
    # Target ID ownership
    # ------------------------------------------------------------------

    @staticmethod
    def _matrix_target_event_id(
        rel: Any,
        target_adapter: str,
        target_channel: str | None = None,
    ) -> str | None:
        """Return a Matrix-native target event ID from a relation, or ``None``.

        A Matrix-native target ID is valid only when the relation's
        ``target_native_ref`` belongs to *target_adapter*, belongs to
        *target_channel* when that destination room is known, and has a
        non-empty ``native_message_id``.

        The canonical ``rel.target_event_id`` is **never** used as a Matrix
        event ID — it is an internal MEDRE canonical ID, not a Matrix
        event ID.
        """
        return destination_native_message_id(rel, target_adapter, target_channel)

    # ------------------------------------------------------------------
    # Reaction helpers
    # ------------------------------------------------------------------

    def _format_matrix_prefix(
        self,
        event: CanonicalEvent,
        target_adapter: str = "",
        ctx: RenderingContext | None = None,
    ) -> tuple[str, dict[str, object]]:
        """Format target-local attribution for text and reaction emote bodies.

        Uses the shared generic attribution builder and safe prefix formatter.

        Returns a ``(prefix_str, formatter_meta)`` tuple.
        ``prefix_str`` may be empty when no prefix template is configured.
        ``formatter_meta`` contains diagnostic keys when a prefix was
        formatted, empty dict otherwise.
        """
        template = self._get_matrix_relay_prefix(event, target_adapter)
        if template == "":
            return "", {}

        attr = self._build_source_attribution(event, ctx)
        if template is None:
            sender = (
                attr.source_sender_label
                or attr.source_sender_short_label
                or attr.source_sender_id
                or event.source_transport_id
                or event.source_adapter
            )
            if not sender.isprintable():
                sender = (
                    attr.source_sender_id
                    or event.source_transport_id
                    or event.source_adapter
                )
            attr = replace(attr, source_sender_label=sender)
            template = _composed_default_template(attr)
        fmt_result = format_checked_relay_prefix(template, attr)

        if fmt_result.formatting_error:
            raise ValueError(f"Invalid relay_prefix: {fmt_result.formatting_error}")

        formatter_meta: dict[str, object] = {
            "relay_prefix_template": fmt_result.template_used,
            "relay_prefix_rendered": fmt_result.rendered_prefix,
            "relay_prefix_variables_used": fmt_result.variables_used,
            "relay_prefix_missing_variables": fmt_result.missing_variables,
            "relay_prefix_unknown_variables": fmt_result.unknown_variables,
            "relay_prefix_formatting_error": fmt_result.formatting_error,
        }
        return fmt_result.rendered_prefix, formatter_meta

    # ------------------------------------------------------------------
    # Reaction rendering
    # ------------------------------------------------------------------

    def _render_reaction(
        self,
        rel: EventRelation,
        content: dict[str, object],
        target_adapter: str,
        event: CanonicalEvent,
        ctx: RenderingContext | None = None,
    ) -> dict[str, object]:
        """Render a reaction relation into a described ``m.emote`` message.

        Every delivered reaction crosses a network boundary and is
        emitted through the bridge's own session identity, so a native
        ``m.reaction`` annotation is never attribution-correct: it would
        carry the bridge identity (the reacting source user's name
        vanishes) and Matrix annotation idempotency would collapse
        same-key reactions from different source users into one event.
        The described body instead carries the attribution prefix, the
        exact reaction key, and the target text preview.  The preview
        comes from canonical relation enrichment; when the target text
        is genuinely unresolvable the body says "an earlier message"
        instead of quoting an empty string.

        The canonical ``rel.target_event_id`` is **never** used as a
        Matrix event ID — it is an internal MEDRE canonical ID.

        Returns the reaction prefix metadata (prefix diagnostics).  The
        message is always emitted with event type ``m.room.message``.
        """
        description = describe_reaction(rel)
        prefix, reaction_prefix_meta = self._format_matrix_prefix(
            event, target_adapter, ctx
        )
        # A configured prefix must never contribute its own line break:
        # any newline in it would stack a second blank line after the
        # emote sender prefix. Normalize line breaks to spaces; spaces
        # and tabs in the configured template are preserved.
        prefix = prefix.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")

        if not prefix or not prefix.strip():
            visible_body = description
        elif prefix[-1].isspace():
            visible_body = f"{prefix}{description}"
        else:
            visible_body = f"{prefix} {description}"

        # Exactly one intentional leading newline separates the reacted
        # wording from the emote sender prefix in plain-text clients
        # ("* Relay" then exactly one blank line). Stripping the composed
        # wording keeps any configured prefix shape from leaving stray
        # leading or trailing whitespace, so the single newline below is
        # the only break at the start of the body. The HTML formatted
        # body encodes that same break exactly once via its <p>
        # boundary; deriving a <br/> from the newline stacked a second
        # blank line, while removing the newline entirely lost the
        # intended separation for text clients.
        visible_body = visible_body.strip()
        content["msgtype"] = "m.emote"
        content["body"] = f"\n {visible_body}"
        content["formatted_body"] = self._text_to_html(visible_body)

        return reaction_prefix_meta

    # ------------------------------------------------------------------
    # Native thread / edit / delete rendering
    # ------------------------------------------------------------------

    @staticmethod
    def _bound_native_target(
        rel: EventRelation | None,
        target_adapter: str,
        target_channel: str | None = None,
    ) -> str | None:
        """Return the bound destination native ID for a referential relation.

        Referential authority stays with the stored ``target_native_ref``
        (adapter-scoped); a destination-scoped ``target_fact`` from core
        binding is honored when it confirms the same destination.  Source
        platform IDs and canonical event IDs are never returned.
        """
        return (
            destination_native_message_id(rel, target_adapter, target_channel)
            if rel is not None
            else None
        )

    @staticmethod
    def _require_bound_owned_target(
        rel: EventRelation,
        target_adapter: str,
        target_channel: str | None = None,
    ) -> str:
        """Return the mutation target native ID, enforcing ``bound_owned``.

        Raises :class:`MatrixNativeMutationError` when the relation's
        core-computed ``target_fact`` is missing, not ``bound_owned``, or
        carries no usable destination native ID.  This is the
        renderer-level fail-close: mutations never degrade into ordinary
        messages and never act on unproven targets.
        """
        fact = getattr(rel, "target_fact", None)
        if fact is None or getattr(fact, "status", None) != "bound_owned":
            raise MatrixNativeMutationError(
                "native mutation refused: relation target_fact is not "
                f"bound_owned (status={getattr(fact, 'status', None)!r})"
            )
        fact_adapter = getattr(fact, "adapter", None)
        fact_channel = getattr(fact, "native_channel_id", None)
        fact_id = getattr(fact, "native_message_id", None)
        if (
            fact_id
            and fact_adapter == target_adapter
            and (target_channel is None or fact_channel == target_channel)
        ):
            return str(fact_id)
        # bound_owned but no usable destination-scoped id — fail closed.
        raise MatrixNativeMutationError(
            "native mutation refused: bound_owned fact carries no "
            "destination native_message_id for "
            f"adapter={target_adapter!r} channel={target_channel!r}"
        )

    def _render_media(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
        thread_rel: EventRelation | None,
        reply_rel: EventRelation | None,
    ) -> RenderingResult:
        """Render a ``message.file`` event as a closed ``send_media`` op.

        The wire template carries the correct Matrix msgtype for the
        descriptor's media kind (unknown content stays ``m.file``, never a
        guessed executable/image), safe filename/MIME/info metadata, the
        preserved caption with exactly one relay attribution, and the
        destination-scoped reply/thread relation when one is bound.  The
        operation references the event's durable ``content_ref`` only —
        no bytes, no key material, and never a source MXC forwarded as a
        delivered file.  An unavailable descriptor fails closed with the
        stable ``attachment_unavailable:<reason>`` code.
        """
        target_adapter = ctx.target_adapter
        descriptor = attachment_descriptor_from_event_payload(event.payload)
        if descriptor is None:
            raise MatrixAttachmentUnavailableError(
                "attachment_unavailable:not_retained"
            )
        if not descriptor.retained:
            raise MatrixAttachmentUnavailableError(
                f"attachment_unavailable:{descriptor.unavailable_reason}"
            )

        msgtype = _MEDIA_MSGTYPE_BY_KIND.get(descriptor.kind, "m.file")
        caption = str(event.payload.get("body", ""))
        if not caption and descriptor.filename:
            caption = descriptor.filename

        info: dict[str, object] = {"size": descriptor.size_bytes}
        if descriptor.mime_type:
            info["mimetype"] = descriptor.mime_type
        if descriptor.width is not None:
            info["w"] = descriptor.width
        if descriptor.height is not None:
            info["h"] = descriptor.height
        if descriptor.duration_ms is not None:
            info["duration"] = descriptor.duration_ms

        template: dict[str, object] = {
            "msgtype": msgtype,
            "body": caption,
            "info": info,
        }
        if descriptor.filename:
            template["filename"] = descriptor.filename

        root_id = self._bound_native_target(
            thread_rel, target_adapter, ctx.target_channel
        )
        parent_id = self._bound_native_target(
            reply_rel, target_adapter, ctx.target_channel
        )
        if root_id:
            if parent_id:
                template["m.relates_to"] = {
                    "rel_type": "m.thread",
                    "event_id": root_id,
                    "is_falling_back": False,
                    "m.in_reply_to": {"event_id": parent_id},
                }
            else:
                template["m.relates_to"] = {
                    "rel_type": "m.thread",
                    "event_id": root_id,
                    "is_falling_back": True,
                    "m.in_reply_to": {"event_id": root_id},
                }
        elif parent_id:
            template["m.relates_to"] = {"m.in_reply_to": {"event_id": parent_id}}

        represented = tuple(
            rel
            for rel, native_id in ((thread_rel, root_id), (reply_rel, parent_id))
            if rel is not None and native_id is not None
        )
        caption = compose_relation_text(
            _reply_first(event), caption, represented=represented
        )
        caption, prefix_meta = self._apply_matrix_relay_prefix(
            event, caption, target_adapter, ctx
        )
        caption, truncated, truncation_meta = self._bound_rendered_body(caption, ctx)
        template["body"] = caption

        metadata = self._finalize_send_content(event, ctx, template)
        metadata.update(prefix_meta)
        metadata.update(truncation_meta)
        metadata["matrix_operation"] = "send_media"
        metadata["attachment_kind"] = descriptor.kind

        operation = MatrixOutboundOperation.send_media(
            descriptor.content_ref or "", template
        )
        return RenderingResult(
            event_id=event.event_id,
            target_adapter=target_adapter,
            target_channel=ctx.target_channel,
            payload=operation.to_payload(),
            metadata=metadata,
            truncated=truncated,
            fallback_applied=None,
        )

    def _render_thread(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
        thread_rel: EventRelation,
        reply_rel: EventRelation | None,
    ) -> RenderingResult:
        """Render a thread relation as a native ``m.thread`` event.

        The thread root must be a bound destination native ID.  If it is
        unbound but an independent explicit reply parent is bound, the event
        degrades to a plain reply to that parent.  If neither target is bound,
        it degrades to an ordinary message without ``m.relates_to`` (never a
        fabricated source-platform ID).

        Parent selection: an explicit bound reply relation on the same
        event becomes ``m.in_reply_to`` with ``is_falling_back=false``;
        otherwise the root itself is the fallback parent with
        ``is_falling_back=true`` (spec fallback-parent semantics).
        Tuple order of thread/reply relations is incidental.
        """
        target_adapter = ctx.target_adapter
        root_id = self._bound_native_target(
            thread_rel, target_adapter, ctx.target_channel
        )
        parent_id = self._bound_native_target(
            reply_rel, target_adapter, ctx.target_channel
        )

        if not root_id:
            # The thread itself cannot be represented natively in this room.
            # Preserve an independently bound explicit parent as a plain reply;
            # otherwise degrade all the way to an ordinary message.
            return self._render_plain_message(
                event,
                ctx,
                reply_target_id=parent_id,
                represented=(reply_rel,) if parent_id and reply_rel is not None else (),
            )
        if parent_id:
            relates_to: dict[str, object] = {
                "rel_type": "m.thread",
                "event_id": root_id,
                "is_falling_back": False,
                "m.in_reply_to": {"event_id": parent_id},
            }
        else:
            relates_to = {
                "rel_type": "m.thread",
                "event_id": root_id,
                "is_falling_back": True,
                "m.in_reply_to": {"event_id": root_id},
            }

        body = compose_relation_text(
            _reply_first(event),
            source_text(event.payload),
            represented=(thread_rel,)
            + ((reply_rel,) if parent_id and reply_rel is not None else ()),
        )
        body, prefix_meta = self._apply_matrix_relay_prefix(
            event, body, target_adapter, ctx
        )

        body, truncated, truncation_meta = self._bound_rendered_body(body, ctx)
        content: dict[str, object] = {
            "msgtype": "m.text",
            "body": body,
            "format": "org.matrix.custom.html",
            "formatted_body": self._render_body_html(event, body, truncated=truncated),
            "m.relates_to": relates_to,
        }

        metadata = self._finalize_send_content(event, ctx, content)

        metadata.update(prefix_meta)
        metadata.update(truncation_meta)
        metadata["matrix_thread_root"] = root_id
        if parent_id:
            metadata["matrix_thread_parent"] = parent_id

        operation = MatrixOutboundOperation.send_event("m.room.message", content)
        return RenderingResult(
            event_id=event.event_id,
            target_adapter=target_adapter,
            target_channel=ctx.target_channel,
            payload=operation.to_payload(),
            metadata=metadata,
            truncated=truncated,
            fallback_applied=None,
        )

    def _render_body_html(
        self, event: CanonicalEvent, body: str, *, truncated: bool = False
    ) -> str:
        """Do not reuse suppressed payload spans on derived reaction/delete text."""
        if truncated or event.event_kind in (
            EventKind.MESSAGE_REACTED,
            EventKind.MESSAGE_DELETED,
        ):
            return self._text_to_html(body)
        return render_payload(event.payload, body) or self._text_to_html(body)

    def _render_plain_message(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
        *,
        reply_target_id: str | None = None,
        represented: tuple[EventRelation, ...] = (),
    ) -> RenderingResult:
        """Render a plain message, optionally retaining one bound reply."""
        target_adapter = ctx.target_adapter
        body = compose_relation_text(
            _reply_first(event), source_text(event.payload), represented=represented
        )
        body, prefix_meta = self._apply_matrix_relay_prefix(
            event, body, target_adapter, ctx
        )

        body, truncated, truncation_meta = self._bound_rendered_body(body, ctx)
        content: dict[str, object] = {
            "msgtype": "m.text",
            "body": body,
            "format": "org.matrix.custom.html",
            "formatted_body": self._render_body_html(event, body, truncated=truncated),
        }
        if reply_target_id is not None:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_target_id}}

        metadata = self._finalize_send_content(event, ctx, content)
        metadata.update(prefix_meta)
        metadata.update(truncation_meta)

        operation = MatrixOutboundOperation.send_event("m.room.message", content)
        return RenderingResult(
            event_id=event.event_id,
            target_adapter=target_adapter,
            target_channel=ctx.target_channel,
            payload=operation.to_payload(),
            metadata=metadata,
            truncated=truncated,
            fallback_applied="relation_thread",
        )

    @staticmethod
    def _reject_media_edit(event: CanonicalEvent, edit_rel: EventRelation) -> None:
        """Reject media replacement edits with a stable non-success reason.

        Two cases fail closed before any wire rendering:

        * the edit's own effective content is a media msgtype (a source
          attempted to replace content with a media message); or
        * the trusted binding fact says the stored original is a
          ``message.file`` event — its bytes cannot change via edit.

        Text edits, replies, reactions, and threads are unaffected.  The
        rejection never converts the event into a text edit or claims the
        attachment bytes changed.
        """
        effective_msgtype = event.payload.get("msgtype")
        if isinstance(effective_msgtype, str) and effective_msgtype in (
            "m.image",
            "m.audio",
            "m.video",
            "m.file",
        ):
            raise MatrixNativeMutationError(
                f"{_MEDIA_EDIT_UNSUPPORTED}: edit content is a media "
                f"msgtype ({effective_msgtype}); media replacement is not "
                "supported"
            )
        fact = getattr(edit_rel, "target_fact", None)
        target_kind = getattr(fact, "target_event_kind", None) if fact else None
        if target_kind == EventKind.MESSAGE_FILE:
            raise MatrixNativeMutationError(
                f"{_MEDIA_EDIT_UNSUPPORTED}: edit targets a stored media "
                "original (message.file); attachment bytes are immutable"
            )

    def _render_edit(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
        edit_rel: EventRelation,
    ) -> RenderingResult:
        """Render an edit relation as a native ``m.replace`` event.

        Wire shape (spec event replacements):

        * top-level ``body`` is the ``"* "`` fallback for clients that
          do not understand replacements;
        * ``m.new_content`` carries the new msgtype/body/format/
          formatted_body with exactly ONE relay attribution applied to
          the new body;
        * ``m.relates_to`` is ``{"rel_type": "m.replace", "event_id":
          <bound ORIGINAL copy native id>}``.

        Matrix replacement semantics preserve the original event's
        ``m.relates_to``.  The replacement therefore carries only its
        ``m.replace`` relationship; relation data inside ``m.new_content``
        would be ignored by Matrix clients/servers.

        Requires a ``bound_owned`` target fact (renderer fail-close).
        Text only — binary attachments are unsupported and unchanged.
        """
        target_adapter = ctx.target_adapter
        self._reject_media_edit(event, edit_rel)
        original_id = self._require_bound_owned_target(
            edit_rel,
            target_adapter,
            ctx.target_channel,
        )

        new_text = compose_relation_text(
            _reply_first(event), source_text(event.payload), represented=(edit_rel,)
        )
        # Exactly one relay attribution: applied once to the new body.
        new_body, prefix_meta = self._apply_matrix_relay_prefix(
            event, new_text, target_adapter, ctx
        )
        fallback_body = f"* {new_body}"

        # A replacement is atomic: silently clipping it would change the
        # requested edit. Both independently visible bodies must fit.
        for rendered in (new_body, fallback_body):
            _, truncated, _ = self._bound_rendered_body(rendered, ctx)
            if truncated:
                raise ValueError("Rendered Matrix edit exceeds the destination budget")

        new_content: dict[str, object] = {
            "msgtype": "m.text",
            "body": new_body,
            "format": "org.matrix.custom.html",
            "formatted_body": render_payload(event.payload, new_body)
            or self._text_to_html(new_body),
        }
        content: dict[str, object] = {
            "msgtype": "m.text",
            "body": fallback_body,
            "format": "org.matrix.custom.html",
            "formatted_body": render_payload(event.payload, fallback_body)
            or self._text_to_html(fallback_body),
            "m.new_content": new_content,
            "m.relates_to": {
                "rel_type": "m.replace",
                "event_id": original_id,
            },
        }

        metadata = self._finalize_send_content(event, ctx, content)
        metadata.update(prefix_meta)
        metadata["matrix_edit_target"] = original_id

        operation = MatrixOutboundOperation.send_event("m.room.message", content)
        return RenderingResult(
            event_id=event.event_id,
            target_adapter=target_adapter,
            target_channel=ctx.target_channel,
            payload=operation.to_payload(),
            metadata=metadata,
            fallback_applied=None,
        )

    def _render_delete(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
        delete_rel: EventRelation,
    ) -> RenderingResult:
        """Render a delete relation as a ``redact_event`` operation.

        Only ``bound_owned`` targets are redacted (renderer-level
        fail-close; the core delivery gate suppresses everything else
        before rendering).  The reason is neutral; no content envelope
        and no fabricated body are emitted.
        """
        target_adapter = ctx.target_adapter
        target_id = self._require_bound_owned_target(
            delete_rel,
            target_adapter,
            ctx.target_channel,
        )

        operation = MatrixOutboundOperation.redact(target_id)

        return RenderingResult(
            event_id=event.event_id,
            target_adapter=target_adapter,
            target_channel=ctx.target_channel,
            payload=operation.to_payload(),
            metadata={
                "renderer": self.name,
                "matrix_operation": "redact_event",
                "matrix_redacts_event_id": target_id,
            },
            fallback_applied=None,
        )

    def _embed_metadata(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
        content: dict[str, object],
    ) -> None:
        """Apply the destination instance's metadata policy on every send path."""
        config = self._configs.get(ctx.target_adapter)
        mode = getattr(config, "metadata_embedding_mode", "safe")
        content.update(
            build_matrix_metadata_content(
                event,
                mode,
                source_attribution=self._build_source_attribution(event, ctx),
            )
        )

    def _finalize_send_content(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
        content: dict[str, object],
    ) -> dict[str, object]:
        """Attach the provenance envelope to shared native renders.

        Shared by the thread/edit/plain native renders.  Returns the
        result-metadata dict (renderer name + operation kind).
        """
        self._embed_metadata(event, ctx, content)
        metadata: dict[str, object] = {
            "renderer": self.name,
            "matrix_operation": "send_event",
        }
        self._note_rendered_text(metadata, content)
        return metadata

    @staticmethod
    def _note_rendered_text(
        metadata: dict[str, object],
        content: dict[str, object],
    ) -> None:
        """Record rendered-text metrics for delivery evidence.

        The closed outbound envelope moves wire content off the payload
        top level, so the evidence extractor's payload-key fallback can no
        longer see the rendered body; renderer metadata is the supported
        channel for these metrics.
        """
        body = content.get("body")
        if not isinstance(body, str):
            return
        metadata.setdefault("rendered_text_chars", len(body))
        metadata.setdefault("rendered_text_bytes", len(body.encode("utf-8")))

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _text_to_html(text: str) -> str:
        """Convert plain text to a safe HTML formatted body.

        Applies HTML escaping, converts line breaks to ``<br/>``, and
        wraps the result in ``<p>`` tags.  This provides a safe baseline
        formatted body for Matrix clients that prefer HTML.
        """
        import html as _html

        # Normalize CRLF and CR line endings to LF before escaping.
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        escaped = _html.escape(normalized, quote=False)
        # Convert line breaks to <br/>
        br = escaped.replace("\n", "<br/>")
        # Wrap in <p> tags
        return f"<p>{br}</p>"

    # ------------------------------------------------------------------
    # Relay prefix
    # ------------------------------------------------------------------

    def _apply_matrix_relay_prefix(
        self,
        event: CanonicalEvent,
        body: str,
        target_adapter: str = "",
        ctx: RenderingContext | None = None,
    ) -> tuple[str, dict[str, object]]:
        """Prepend the configured relay prefix template to *body*.

        Uses the shared generic attribution builder and safe prefix formatter
        from :mod:`medre.core.rendering.attribution`.  Source identity is
        projected via the adapter attribution dispatch, keeping core free
        of native transport key knowledge.

        Variables available in templates include all canonical ``source_*``
        fields plus preferred aliases (``{sender}``, ``{sender_short}``,
        ``{sender_id}``, ``{origin_label}``, ``{platform}``, ``{channel}``,
        ``{route_id}``).

        Returns a ``(prefixed_body, formatter_meta)`` tuple.
        ``formatter_meta`` is empty when no prefix is configured or a
        formatting exception occurred; otherwise it contains diagnostic
        keys from :class:`PrefixFormatterResult`.
        """
        prefix, metadata = self._format_matrix_prefix(event, target_adapter, ctx)
        return f"{prefix}{body}", metadata


def build_matrix_renderer(
    *,
    runtime_configs: Mapping[str, Any],
    all_runtime_configs: Mapping[str, Mapping[str, Any]],
    source_attribution: Mapping[str, Any],
) -> MatrixRenderer | None:
    """Build the registered Matrix renderer for runtime assembly.

    ``all_runtime_configs`` is part of the core renderer-factory contract;
    the renderer no longer consumes source-adapter configs from it.
    """
    from medre.config.adapters.matrix import MatrixConfig

    configs: dict[str, MatrixConfig] = {}
    for rtc in runtime_configs.values():
        if not getattr(rtc, "enabled", False):
            continue
        adapter_id = rtc.adapter_id
        config = rtc.config
        if config is None:
            config = MatrixConfig(adapter_id=adapter_id, homeserver="", user_id="")
        configs[adapter_id] = config
    if not configs:
        return None

    return MatrixRenderer(
        source_attribution=dict(source_attribution),
        configs=configs,
    )
