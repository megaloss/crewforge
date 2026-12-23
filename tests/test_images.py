import asyncio
import base64
import io

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from PIL import Image

from crewforge import images, tools
from crewforge.approvals import approval_requests, refusal
from crewforge.graph import build_app, tools_for_agent

CONFIG = {"configurable": {"thread_id": "t1"}, "recursion_limit": 40}


def sprite(path: str, size=(32, 32), opaque=False) -> None:
    img = Image.new("RGBA", size, (10, 20, 30, 255) if opaque else (0, 0, 0, 0))
    for x in range(8, 24):
        for y in range(4, 28):
            img.putpixel((x, y), (200, 40, 40, 255))
    target = tools.workspace_root() / path
    target.parent.mkdir(parents=True, exist_ok=True)
    img.save(target, "PNG")


def view(paths: list[str], call_id: str = "v1") -> ToolMessage:
    call = {"type": "tool_call", "name": "view_image", "args": {"paths": paths}, "id": call_id}
    return images.view_image.invoke(call)


def view_call(paths: list[str], call_id: str) -> AIMessage:
    return AIMessage("", tool_calls=[{"name": "view_image", "args": {"paths": paths}, "id": call_id}])


def test_view_image_reports_exact_facts_and_keeps_pictures_out_of_the_result(isolated_settings):
    sprite("knight.png")
    sprite("bg.png", size=(64, 32), opaque=True)
    (tools.workspace_root() / "logo.svg").write_text("<svg/>")

    result = view(["knight.png", "bg.png", "logo.svg", "missing.png"])

    lines = result.text.splitlines()
    assert lines[0] == (
        "knight.png: 32x32, PNG, transparent background (62% clear pixels), 2 colors, "
        "content box (8, 4, 24, 28)"
    )
    assert lines[1] == "bg.png: 64x32, PNG, opaque, 2 colors"
    assert "is an SVG. Render it to PNG first" in lines[2]
    assert "missing.png does not exist" in lines[3]
    assert result.artifact == {"paths": ["knight.png", "bg.png"]}
    assert "base64" not in str(result.artifact)  # checkpoints only store paths


def test_view_image_rejects_secrets_and_paths_outside_the_workspace(isolated_settings):
    sprite("key.pem")
    assert "may contain secrets" in view(["key.pem"]).text
    assert "Blocked path outside workspace" in view(["../escape.png"]).text


def test_pictures_follow_tool_results_and_only_the_latest_are_kept(isolated_settings, monkeypatch):
    sprite("a.png")
    history = [HumanMessage("check the art")]
    for i in range(4):
        history += [view_call(["a.png"], f"v{i}"), view(["a.png"], f"v{i}")]
    images._rendered.pop("v3")  # e.g. resumed after a restart: re-rendered from disk

    rendered = images.with_images(history)

    pictures = [m for m in rendered if isinstance(m, HumanMessage) and isinstance(m.content, list)]
    assert len(pictures) == images.KEEP_PICTURES
    assert [type(m).__name__ for m in rendered[-3:]] == ["AIMessage", "ToolMessage", "HumanMessage"]
    block = pictures[-1].content[1]
    assert block["type"] == "image_url"
    data = base64.b64decode(block["image_url"]["url"].split(",", 1)[1])
    assert Image.open(io.BytesIO(data)).size == (768, 768)  # 32px sprite enlarged with crisp pixels
    assert images.with_images(history[:1]) == history[:1]


def test_read_file_refuses_images_and_binaries(isolated_settings):
    sprite("a.png")
    (tools.workspace_root() / "blob.bin").write_bytes(b"\x00\x01data")
    assert "use view_image" in tools.read_file.invoke({"path": "a.png"})
    assert "binary file" in tools.read_file.invoke({"path": "blob.bin"})


SEEDREAM_CAPS = {
    "aspect_ratio": {"type": "enum", "values": ["1:1", "16:9"]},
    "resolution": {"type": "enum", "values": ["1K", "2K"]},
    "output_format": {"type": "enum", "values": ["png", "jpeg"]},
    "background": {"type": "enum", "values": ["auto", "transparent", "opaque"]},
    "input_references": {"type": "range", "min": 0, "max": 2},
}


def test_build_request_adapts_to_the_model():
    refs = [{"type": "image_url"}]
    body, notes = images.build_request("knight", refs, "1:1", True, SEEDREAM_CAPS)
    assert {k: body[k] for k in ("aspect_ratio", "resolution", "output_format", "background")} == {
        "aspect_ratio": "1:1", "resolution": "1K", "output_format": "png", "background": "transparent",
    }
    assert body["input_references"] == refs and notes == []

    no_alpha = {"aspect_ratio": SEEDREAM_CAPS["aspect_ratio"]}
    body, notes = images.build_request("knight", [], "21:9", True, no_alpha)
    assert "background" not in body and "aspect_ratio" not in body
    assert "can't make transparent backgrounds" in notes[1]

    with pytest.raises(images.ImageToolError, match="at most 2 reference"):
        images.build_request("x", refs * 3, "1:1", True, SEEDREAM_CAPS)
    with pytest.raises(images.ImageToolError, match="cannot edit"):
        images.build_request("x", refs, "1:1", True, no_alpha)
    with pytest.raises(images.ImageToolError, match="only edits"):
        images.build_request("x", [], "1:1", True, {"input_references": {"min": 1, "max": 1}})


def _png(size=(1024, 1024)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", size, (0, 0, 0, 0)).save(buffer, "PNG")
    return buffer.getvalue()


def _fake_image_api(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    async def caps(model):
        return SEEDREAM_CAPS

    async def post(body):
        sent.append(body)
        return _png(), 0.018

    monkeypatch.setattr(images, "model_capabilities", caps)
    monkeypatch.setattr(images, "_post_image", post)
    monkeypatch.setattr(images.settings, "openrouter_api_key", "test-key")
    return sent


def test_generate_image_edits_a_reference_and_saves_png(isolated_settings, monkeypatch):
    sent = _fake_image_api(monkeypatch)
    sprite("assets/knight.png")

    result = asyncio.run(images.generate_image.ainvoke({
        "prompt": "same knight, blue armor", "path": "assets/raw/knight_blue.png",
        "references": ["assets/knight.png"],
    }))

    assert result.startswith("Wrote assets/raw/knight_blue.png: 1024x1024, PNG, transparent background")
    assert "$0.018" in result
    ref = sent[0]["input_references"][0]["image_url"]["url"]
    small = Image.open(io.BytesIO(base64.b64decode(ref.split(",", 1)[1])))
    assert small.size == (512, 512)  # the 32px sprite is enlarged so the model can see it
    bad = asyncio.run(images.generate_image.ainvoke({"prompt": "x", "path": "a.jpg"}))
    assert bad.startswith("Error: path must end with")


def test_image_generation_needs_approval_and_is_capped(isolated_settings, monkeypatch):
    call = {"name": "generate_image", "args": {"prompt": "knight", "path": "k.png"}, "id": "g1"}
    [request] = approval_requests([AIMessage("", tool_calls=[call])])
    assert request["type"] == "image_approval" and request["detail"].startswith("k.png with ")
    assert "denied this image generation" in refusal(call, [AIMessage("", tool_calls=[call])], {})

    monkeypatch.setattr(isolated_settings, "image_gen", "on")
    calls = [{**call, "id": f"g{i}"} for i in range(5)]
    history = [AIMessage("", tool_calls=calls)]
    assert refusal(calls[3], history, {}) is None
    assert "image generation limit reached (4 per turn)" in refusal(calls[4], history, {})

    monkeypatch.setattr(isolated_settings, "image_gen", "off")
    assert "generate_image" not in [t.name for t in tools_for_agent("game_artist", {})]


def test_artist_generates_views_and_the_reviewer_sees_the_picture(scripted, isolated_settings, monkeypatch):
    _fake_image_api(monkeypatch)
    monkeypatch.setattr(isolated_settings, "image_gen", "on")
    gen = {"name": "generate_image", "args": {"prompt": "knight", "path": "assets/knight.png"}, "id": "g1"}
    factory, model = scripted({
        "game_artist": [
            AIMessage("", tool_calls=[gen]),
            view_call(["assets/knight.png"], "v1"),
            AIMessage("Knight done.\nOUTCOME: ASSETS_READY"),
        ],
        "art_reviewer": [view_call(["assets/knight.png"], "v2"), AIMessage("Fine.\nOUTCOME: PASS")],
        "coder": [AIMessage("Nothing to code yet.")],
    })

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@artist draw a knight")], "team": "game"}, CONFIG)
        return (await app.aget_state(CONFIG)).values

    state = asyncio.run(go())

    assert (tools.workspace_root() / "assets/knight.png").exists()
    assert [m.name for m in state["messages"][1:]] == ["game_artist", "art_reviewer", "coder"]
    reviewer_calls = [msgs for agent, msgs in model.calls if agent == "art_reviewer"]
    picture = reviewer_calls[-1][-1]
    assert picture.type == "human" and picture.content[1]["type"] == "image_url"
    assert not any(isinstance(m.content, list) for m in state["messages"])  # pictures stay private


def test_denied_generation_reaches_the_artist(scripted, isolated_settings, monkeypatch):
    _fake_image_api(monkeypatch)
    gen = {"name": "generate_image", "args": {"prompt": "knight", "path": "k.png"}, "id": "g1"}
    factory, model = scripted({"game_artist": [AIMessage("", tool_calls=[gen]), AIMessage("Placeholder.")]})

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@artist knight")], "team": "game"}, CONFIG)
        [pending] = (await app.aget_state(CONFIG)).interrupts
        await app.ainvoke(Command(resume={pending.id: {"g1": False}}), CONFIG)

    asyncio.run(go())

    last_input = [msgs for agent, msgs in model.calls if agent == "game_artist"][-1]
    assert "denied this image generation" in last_input[-1].text
    assert not (tools.workspace_root() / "k.png").exists()
