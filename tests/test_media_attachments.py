"""语音和视频附件从落盘的文件到发给模型的那一段。

本体只进收得下它的请求格式；别的格式要换成一句说明，原样漏过去就是一个 400。
"""
from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from engine import attachments  # noqa: E402
from engine.attachments import (  # noqa: E402
    attachments_to_content_parts,
    build_multimodal_content,
    describe_media_blocks,
    prepare_messages_for_llm,
    sniff_media_mime,
)
from engine.inference.llm_call import provider_messages  # noqa: E402
from engine.runner import _strip_attachments_from_content  # noqa: E402
from engine.task_digest import _carried  # noqa: E402
from providers import auto_discover  # noqa: E402
from providers.base import media_part, media_part_source, split_data_url  # noqa: E402
from providers.gemini import _user_parts  # noqa: E402
from supervisor.session import _build_multimodal_content  # noqa: E402

OGG = b"OggS" + b"\x00" * 60
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 52
AUDIO_PATH = "data/attachments/sess/voice.ogg"
VIDEO_PATH = "data/attachments/sess/clip.mp4"
AUDIO = {"type": "audio", "path": AUDIO_PATH, "mime_type": "audio/ogg"}
VIDEO = {"type": "video", "path": VIDEO_PATH, "mime_type": "video/mp4"}
NOT_SENT = "[Attached audio not sent: this model's request format takes no audio | path: data/attachments/sess/voice.ogg]"


def _store(root: Path, rel_path: str, data: bytes) -> str:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return f"file://{rel_path}"


def _user(*parts: dict[str, Any], text: str = "听听这个") -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "text", "text": text}, *parts]}


class TestSniffing:
    @pytest.mark.parametrize("head,kind,mime", [
        (b"OggS", "audio", "audio/ogg"),
        (b"\x00\x00\x00\x18ftypisom", "video", "video/mp4"),
        (b"\x00\x00\x00\x18ftypisom", "audio", "audio/mp4"),
        (b"\x00\x00\x00\x14ftypqt  ", "video", "video/quicktime"),
        (b"\x1a\x45\xdf\xa3", "video", "video/webm"),
        (b"\x1a\x45\xdf\xa3", "audio", "audio/webm"),
        (b"RIFF\x00\x00\x00\x00WAVE", "audio", "audio/wav"),
        (b"fLaC", "audio", "audio/flac"),
        (b"ID3\x04", "audio", "audio/mpeg"),
        (b"\xff\xfb\x90\x00", "audio", "audio/mpeg"),
        (b"\xff\xf1\x50\x80", "audio", "audio/aac"),
    ])
    def test_the_header_and_the_kind_asked_for_give_the_mime(self, head: bytes, kind: str, mime: str) -> None:
        assert sniff_media_mime(head + b"\x00" * 32, kind) == mime

    @pytest.mark.parametrize("head,kind", [
        (b"RIFF\x00\x00\x00\x00WAVE", "video"),
        (b"\x00\x00\x00\x14ftypqt  ", "audio"),
        (b"\xff\xd8\xff\xe0", "audio"),
        (b"#!AMR\n", "audio"),
        (b"%PDF-1.7", "video"),
        (b"", "audio"),
        (b"OggS", "image"),
    ])
    def test_anything_the_model_would_not_take_is_refused(self, head: bytes, kind: str) -> None:
        assert sniff_media_mime(head, kind) == ""


class TestContentParts:
    def test_audio_and_video_become_file_references_with_their_mime(self) -> None:
        assert attachments_to_content_parts([AUDIO, VIDEO]) == [
            media_part(f"file://{AUDIO_PATH}", "audio/ogg"), media_part(f"file://{VIDEO_PATH}", "video/mp4"),
        ]

    def test_a_missing_mime_is_read_off_the_extension(self) -> None:
        assert attachments_to_content_parts([{"type": "video", "path": VIDEO_PATH}]) == [
            media_part(f"file://{VIDEO_PATH}", "video/mp4"),
        ]

    def test_a_mime_of_another_kind_is_only_mentioned(self) -> None:
        claimed = {"type": "audio", "path": "data/attachments/sess/c.png", "mime_type": "image/png", "name": "c.png"}

        assert attachments_to_content_parts([claimed]) == [
            {"type": "text", "text": "[Attached audio: c.png | path: data/attachments/sess/c.png]"},
        ]

    def test_a_path_outside_data_is_dropped(self) -> None:
        assert attachments_to_content_parts([{**AUDIO, "path": "config/voice.ogg"}]) == []

    def test_the_paths_follow_the_text_one_line_a_kind(self) -> None:
        picture = {"type": "image", "path": "data/attachments/sess/p.png", "mime_type": "image/png"}

        content = build_multimodal_content("看", [picture, AUDIO, VIDEO])

        assert content[0]["text"] == (
            "看\n[Attached images: data/attachments/sess/p.png]"
            f"\n[Attached audio: {AUDIO_PATH}]\n[Attached video: {VIDEO_PATH}]"
        )
        assert [part["type"] for part in content] == ["text", "image_url", "media_url", "media_url"]


class TestResolution:
    def test_the_reference_becomes_the_bytes_themselves(self, tmp_path: Path) -> None:
        message = _user(media_part(_store(tmp_path, AUDIO_PATH, OGG), "audio/ogg"))

        resolved, mime = media_part_source(prepare_messages_for_llm([message], tmp_path)[0]["content"][1])

        assert mime == "audio/ogg"
        assert split_data_url(resolved) == ("audio/ogg", base64.b64encode(OGG).decode("ascii"))

    def test_the_message_handed_in_keeps_its_reference(self, tmp_path: Path) -> None:
        url = _store(tmp_path, VIDEO_PATH, MP4)
        message = _user(media_part(url, "video/mp4"))

        prepare_messages_for_llm([message], tmp_path)

        assert message["content"][1] == media_part(url, "video/mp4")

    @pytest.mark.parametrize("stored,url", [
        (None, f"file://{AUDIO_PATH}"),
        (b"", f"file://{AUDIO_PATH}"),
        (OGG, "file://data/../config/voice.ogg"),
    ])
    def test_a_reference_that_cannot_be_read_leaves_a_note(self, tmp_path: Path, stored: bytes | None, url: str) -> None:
        if stored is not None:
            _store(tmp_path, AUDIO_PATH, stored)

        out = prepare_messages_for_llm([_user(media_part(url, "audio/ogg"))], tmp_path)

        assert out[0]["content"][1] == {"type": "text", "text": "[Audio unavailable]"}

    def test_a_file_over_the_inline_limit_is_left_out(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(attachments, "MEDIA_INLINE_MAX_BYTES", len(MP4) - 1)

        out = prepare_messages_for_llm([_user(media_part(_store(tmp_path, VIDEO_PATH, MP4), "video/mp4"))], tmp_path)

        assert out[0]["content"][1] == {"type": "text", "text": "[Video unavailable]"}

    def test_a_block_that_claims_another_kind_is_not_read(self, tmp_path: Path) -> None:
        out = prepare_messages_for_llm([_user(media_part(_store(tmp_path, AUDIO_PATH, OGG), "text/plain"))], tmp_path)

        assert out[0]["content"][1] == {"type": "text", "text": "[Media unavailable]"}


class TestDescribing:
    def test_the_block_turns_into_a_line_that_still_names_the_file(self) -> None:
        out = describe_media_blocks([_user(media_part(f"file://{AUDIO_PATH}", "audio/ogg"))])

        assert out[0]["content"] == [{"type": "text", "text": "听听这个"}, {"type": "text", "text": NOT_SENT}]

    def test_the_list_handed_in_is_left_alone(self) -> None:
        message = _user(media_part(f"file://{AUDIO_PATH}", "audio/ogg"))

        describe_media_blocks([message])

        assert message["content"][1] == media_part(f"file://{AUDIO_PATH}", "audio/ogg")

    def test_messages_without_media_pass_through_as_they_are(self) -> None:
        plain = {"role": "user", "content": "你好"}
        picture = _user({"type": "image_url", "image_url": {"url": "file://data/attachments/sess/p.png"}})

        out = describe_media_blocks([plain, picture])

        assert out[0] is plain and out[1] is picture


class TestRequestFormats:
    def test_only_the_gemini_format_takes_media(self) -> None:
        registry = auto_discover()

        assert {name for name in registry.list() if registry.get(name).accepts_media} == {"gemini"}

    def test_gemini_sends_it_inline_like_a_picture(self) -> None:
        message = _user(media_part("data:audio/ogg;base64,T2dnUw==", "audio/ogg"), text="听")

        assert _user_parts(message) == [{"text": "听"}, {"inlineData": {"mimeType": "audio/ogg", "data": "T2dnUw=="}}]

    def test_gemini_never_sends_an_unresolved_reference_as_data(self) -> None:
        message = _user(media_part(f"file://{AUDIO_PATH}", "audio/ogg"), text="听")

        assert _user_parts(message)[1] == {"text": "[media could not be converted]"}


class TestProviderMessages:
    @staticmethod
    def _sent(root: Path, *, accepts_media: bool, strip_images: bool = False) -> dict[str, Any]:
        view = [_user(media_part(f"file://{AUDIO_PATH}", "audio/ogg"))]
        provider = SimpleNamespace(name="gemini" if accepts_media else "openai", accepts_media=accepts_media)
        prepared = asyncio.run(provider_messages(
            view, formatter=None, provider=provider, workspace_root=root, strip_images=strip_images,
        ))
        return prepared[0]["content"][1]

    def test_a_format_that_takes_media_gets_the_bytes(self, tmp_path: Path) -> None:
        _store(tmp_path, AUDIO_PATH, OGG)

        resolved, _mime = media_part_source(self._sent(tmp_path, accepts_media=True))

        assert split_data_url(resolved) == ("audio/ogg", base64.b64encode(OGG).decode("ascii"))

    def test_a_format_that_takes_none_gets_the_line(self, tmp_path: Path) -> None:
        _store(tmp_path, AUDIO_PATH, OGG)

        assert self._sent(tmp_path, accepts_media=False) == {"type": "text", "text": NOT_SENT}

    def test_a_node_that_takes_no_pictures_takes_no_media_either(self, tmp_path: Path) -> None:
        _store(tmp_path, AUDIO_PATH, OGG)

        assert self._sent(tmp_path, accepts_media=True, strip_images=True) == {"type": "text", "text": NOT_SENT}


class TestAfterTheTurn:
    def test_history_keeps_the_path_and_drops_the_bytes(self) -> None:
        content = [
            {"type": "text", "text": "听听这个"},
            media_part(f"file://{AUDIO_PATH}", "audio/ogg"),
            media_part("data:video/mp4;base64,AAAA", "video/mp4"),
        ]

        assert _strip_attachments_from_content(content) == f"听听这个\n[音频: {AUDIO_PATH}]\n[视频: <inline>]"

    def test_the_digest_names_each_kind_once(self) -> None:
        content = [
            {"type": "text", "text": "看"},
            {"type": "image_url", "image_url": {"url": "file://data/attachments/sess/p.png"}},
            media_part(f"file://{AUDIO_PATH}", "audio/ogg"),
            media_part(f"file://{AUDIO_PATH}", "audio/ogg"),
            media_part(f"file://{VIDEO_PATH}", "video/mp4"),
        ]

        assert _carried(content) == ["图片", "音频", "视频"]
        assert _carried("只有文字") == []

    def test_the_supervisor_builds_the_same_blocks(self) -> None:
        claimed = {"type": "video", "path": "data/attachments/sess/c.png", "mime_type": "image/png"}

        assert _build_multimodal_content("听", [AUDIO, claimed]) == [
            {"type": "text", "text": "听"},
            media_part(f"file://{AUDIO_PATH}", "audio/ogg"),
            {"type": "text", "text": "[Attached video: path: data/attachments/sess/c.png]"},
        ]
