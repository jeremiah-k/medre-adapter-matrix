"""Default visible attribution tags the origin and names the full sender."""

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from medre.core.events import CanonicalEvent, EventMetadata, NativeMetadata
from medre.core.rendering.renderer import RenderingContext

from medre.adapters.matrix.renderer import MatrixRenderer
from medre.config.adapters.matrix import MatrixConfig


def message(native, sender="!9f098838", text="Testing from medre"):
    return CanonicalEvent(
        event_id="prefix-proof",
        event_kind="message.created",
        schema_version=1,
        timestamp=datetime.now(timezone.utc),
        source_adapter="source",
        source_transport_id=sender,
        source_channel_id="3",
        parent_event_id=None,
        lineage=(),
        relations=(),
        payload={"body": text},
        metadata=EventMetadata(native=NativeMetadata(data=native)),
    )


@pytest.fixture
def renderer(monkeypatch):
    # Source projection belongs to a separately installed provider. Model its
    # generic boundary here; the cross-adapter campaign exercises both codecs.
    monkeypatch.setattr(
        "medre.adapters.matrix.renderer.project_source_fields",
        lambda *a, **kw: {
            "source_sender_label": "❄️BobSmith🏂",
            "source_sender_short_label": "🥶",
            "source_sender_id": "!9f098838",
            "source_platform": "meshtastic",
        },
    )
    return MatrixRenderer(
        configs={
            "target": MatrixConfig(
                "target", "https://example.org", "@relay:example.org"
            )
        },
    )


@pytest.mark.parametrize(
    "origin,prefix",
    [("Forx", "[MT] ❄️BobSmith🏂/Forx: "), ("", "[MT] ❄️BobSmith🏂: ")],
)
async def test_default_preserves_full_sender_origin_and_html(renderer, origin, prefix):
    event = message(
        {
            "meshtastic": {
                "schema_version": 1,
                "longname": "❄️BobSmith🏂",
                "shortname": "🥶",
                "packet_id": "496196763",
            }
        }
    )
    result = await renderer.render(
        event,
        RenderingContext(
            target_adapter="target",
            target_platform="matrix",
            delivery_strategy="direct",
            source_origin_label=origin,
        ),
    )
    content = result.payload["_matrix_operation"]["content"]
    assert content["body"] == prefix + "Testing from medre"
    assert prefix in content["formatted_body"]
    assert not any(key.startswith("meshtastic_") for key in content)


@pytest.mark.parametrize(
    "template,expected",
    [("", "Testing from medre"), ("[{sender_short}]: ", "[🥶]: Testing from medre")],
)
async def test_explicit_prefix_and_disable_override_automatic(
    renderer, template, expected
):
    renderer._configs["target"] = replace(
        renderer._configs["target"], relay_prefix=template
    )
    result = await renderer.render(
        message({}),
        RenderingContext(
            target_adapter="target",
            target_platform="matrix",
            delivery_strategy="direct",
            source_origin_label="Forx",
        ),
    )
    assert result.payload["_matrix_operation"]["content"]["body"] == expected


@pytest.mark.parametrize(
    "platform,prefix",
    [
        (None, "River: "),
        ("matrix", "River: "),
        ("simplexchat", "[SC] River/AptMesh: "),
    ],
)
async def test_default_prefix_uses_projected_platform(
    renderer, monkeypatch, platform, prefix
):
    monkeypatch.setattr(
        "medre.adapters.matrix.renderer.project_source_fields",
        lambda *a, **kw: {
            "source_sender_label": "River",
            "source_platform": platform,
        },
    )
    result = await renderer.render(
        message({}),
        RenderingContext(
            target_adapter="target",
            target_platform="matrix",
            delivery_strategy="direct",
            source_origin_label="AptMesh",
        ),
    )
    content = result.payload["_matrix_operation"]["content"]
    assert content["body"] == prefix + "Testing from medre"


@pytest.mark.parametrize("strategy", ["direct", "fallback_text"])
async def test_utf8_budget_cannot_leave_only_attribution(renderer, strategy):
    with pytest.raises(ValueError, match="no room for the message body"):
        await renderer.render(
            message({}, text="🌍"),
            RenderingContext(
                target_adapter="target",
                target_platform="matrix",
                delivery_strategy=strategy,
                max_text_bytes=len("[MT] ❄️BobSmith🏂: ".encode("utf-8")) + 1,
            ),
        )


async def test_empty_body_cannot_become_attribution_only(renderer):
    result = await renderer.render(
        message({}, text=""),
        RenderingContext(
            target_adapter="target",
            target_platform="matrix",
            delivery_strategy="direct",
        ),
    )
    assert result.payload["_matrix_operation"]["content"]["body"] == ""
    assert not any(key.startswith("relay_prefix_") for key in result.metadata)


async def test_unusable_sender_leaves_no_prefix_metadata(renderer, monkeypatch):
    from medre.core.rendering.attribution import RelayAttribution

    monkeypatch.setattr(
        "medre.adapters.matrix.renderer.resolve_relay_attribution",
        lambda *args, **kwargs: RelayAttribution(
            source_platform="meshtastic",
            source_sender_label="\x07",
        ),
    )
    result = await renderer.render(
        message({}),
        RenderingContext(
            target_adapter="target",
            target_platform="matrix",
            delivery_strategy="direct",
        ),
    )
    assert (
        result.payload["_matrix_operation"]["content"]["body"] == "Testing from medre"
    )
    assert not any(key.startswith("relay_prefix_") for key in result.metadata)
