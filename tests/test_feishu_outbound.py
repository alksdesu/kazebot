"""模型的回复渲染成飞书消息：分条、提及、表情标记，以及字数和请求体两道上限。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters._shared.outbound import Rendered  # noqa: E402
from adapters.feishu.im import MSG_POST, RICH_BODY_LIMIT_BYTES, body_size  # noqa: E402
from adapters.feishu.outbound import (  # noqa: E402
    TRUNCATED_NOTICE,
    RenderedPart,
    ReplyRenderer,
    fit_body,
    mention_syntax,
    post_content,
)

_ALIASES = {"UserA": "ou_a", "UserK": "ou_k"}


def _renderer(**kwargs) -> ReplyRenderer:
    return ReplyRenderer(alias_to_open_id=_ALIASES.get, **kwargs)


def _render(text: str, **kwargs) -> list[RenderedPart]:
    return _renderer(**kwargs).render(text)


class TestContentShape:
    def test_a_reply_travels_as_one_markdown_paragraph(self) -> None:
        assert post_content("# 标题\n\n- 一") == {"zh_cn": {"content": [[{"tag": "md", "text": "# 标题\n\n- 一"}]]}}

    def test_a_mention_is_written_the_way_the_platform_reads_it(self) -> None:
        assert mention_syntax("ou_a") == '<at user_id="ou_a"></at>'


class TestSplitting:
    def test_markdown_is_kept_as_written(self) -> None:
        text = "**加粗** 和 `代码`\n\n```python\nprint(1)\n```\n\n| a | b |\n| --- | --- |\n| 1 | 2 |"

        assert _render(text) == [RenderedPart(text)]

    def test_the_split_marker_makes_separate_messages(self) -> None:
        assert _render("第一条[SPLIT]第二条") == [RenderedPart("第一条"), RenderedPart("第二条")]

    def test_empty_pieces_are_not_sent(self) -> None:
        assert _render("[SPLIT] 只有这条 [SPLIT]  ") == [RenderedPart("只有这条")]
        assert _render("") == []

    def test_parts_past_the_limit_are_merged_into_the_last_one(self) -> None:
        assert _render("一[SPLIT]二[SPLIT]三[SPLIT]四", max_parts=2) == [RenderedPart("一"), RenderedPart("二\n三\n四")]

    def test_reaction_markers_never_reach_the_chat(self) -> None:
        assert _render("好的[REACT:THUMBSUP]") == [RenderedPart("好的")]


class TestMentions:
    def test_an_alias_becomes_a_real_mention(self) -> None:
        assert _render("[at:UserK] 看一下") == [RenderedPart('<at user_id="ou_k"></at> 看一下')]

    def test_several_names_in_one_marker(self) -> None:
        assert _render("[at:UserA, UserK]都来") == [RenderedPart('<at user_id="ou_a"></at> <at user_id="ou_k"></at>都来')]

    def test_somebody_nobody_knows_stays_as_text(self) -> None:
        # 写成平台语法会被当成无效的 @，整条消息发不出去。
        assert _render("[at:路人] 你好") == [RenderedPart("@路人 你好")]

    def test_everyone(self) -> None:
        assert _render("[at:全体成员] 开会", mention_everyone=True) == [RenderedPart('<at user_id="all"></at> 开会')]

    def test_everyone_stays_as_text_unless_the_caller_allows_it(self) -> None:
        assert _render("[at:全体成员] 开会") == [RenderedPart("@全体成员 开会")]

    def test_platform_syntax_written_by_the_model_is_understood(self) -> None:
        assert _render('<at user_id="ou_zzz">某人</at> 在吗') == [RenderedPart('<at user_id="ou_zzz"></at> 在吗')]

    def test_platform_syntax_holding_an_alias_is_looked_up(self) -> None:
        # 模型照着历史里的样子写，填进去的常常是别名而不是 open_id。
        assert _render('<at user_id="UserK"></at> 在吗') == [RenderedPart('<at user_id="ou_k"></at> 在吗')]

    def test_platform_syntax_holding_nonsense_stays_as_text(self) -> None:
        assert _render('<at user_id="nobody"></at> 在吗') == [RenderedPart("@nobody 在吗")]


class TestStickers:
    def test_an_emoji_marker_leaves_the_text_and_is_asked_for_separately(self) -> None:
        assert _render("哈哈[表情:笑哭]") == [RenderedPart("哈哈", ("笑哭",))]

    def test_a_part_that_is_only_a_sticker_still_counts(self) -> None:
        assert _render("[表情:点赞]") == [RenderedPart("", ("点赞",))]

    def test_without_stickers_the_marker_is_dropped(self) -> None:
        assert _render("哈哈[表情:笑哭]", stickers=False) == [RenderedPart("哈哈")]
        assert _render("[表情:点赞]", stickers=False) == []

    def test_the_same_text_with_different_stickers_is_a_different_message(self) -> None:
        assert RenderedPart("哈哈", ("笑",)).identity != RenderedPart("哈哈", ("哭",)).identity


class TestLimits:
    def test_text_past_the_character_limit_is_cut_with_a_note(self) -> None:
        [part] = _render("字" * 100, max_chars=40)

        assert part.text == "字" * (40 - len(TRUNCATED_NOTICE)) + TRUNCATED_NOTICE
        assert len(part.text) == 40

    def test_a_mention_is_never_cut_in_half(self) -> None:
        # 提及的平台写法截一半就成了一段坏掉的标签：放不下就整个不要。
        [part] = _render("前文[at:UserK]" + "后文" * 30, max_chars=30)

        assert part.text == "前文" + TRUNCATED_NOTICE

    def test_the_request_stays_under_the_platforms_byte_limit(self) -> None:
        # 三万个汉字远超 30 KB：字数没设上限也得按请求体截。
        [part] = _render("汉" * 30000)

        assert body_size(MSG_POST, post_content(part.text)) <= RICH_BODY_LIMIT_BYTES
        assert part.text.endswith(TRUNCATED_NOTICE.strip())
        # 一个汉字三个字节，截完应该贴着上限，不是随手砍掉一大半。
        assert len(part.text) > 9000

    def test_characters_that_grow_when_serialized_are_accounted_for(self) -> None:
        # 引号和换行序列化两次之后各占好几个字节，按字数估会超。
        [part] = _render('"\n' * 20000)

        assert body_size(MSG_POST, post_content(part.text)) <= RICH_BODY_LIMIT_BYTES

    def test_text_that_fits_is_left_alone(self) -> None:
        text = "汉" * 9000

        assert _render(text) == [RenderedPart(text)]

    def test_fitting_by_bytes_keeps_as_much_as_the_limit_allows(self) -> None:
        chunks = [Rendered("a" * 5000)]
        limit = body_size(MSG_POST, post_content("a" * 1000))

        fitted = fit_body(chunks, max_chars=0, body_limit=limit)

        # 截断说明自己也占字节；再多留一个字符就超了。
        assert 0 <= limit - body_size(MSG_POST, post_content(fitted)) < 3
        assert fitted.endswith(TRUNCATED_NOTICE.strip())

    def test_a_limit_too_small_for_anything_gives_nothing(self) -> None:
        assert fit_body([Rendered("正文")], max_chars=0, body_limit=10) == ""


class TestHistoryText:
    def test_the_reply_is_recorded_the_way_the_model_wrote_it(self) -> None:
        assert _renderer().plain("第一条[SPLIT]第二条[REACT:OK] [at:UserK]") == "第一条 第二条 [at:UserK]"
