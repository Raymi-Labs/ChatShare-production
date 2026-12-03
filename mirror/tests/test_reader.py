"""一条旧对话的正文：怎么从上游那一坨里取出来。

形状是**量出来的**（2026-10-16，经镜像带 bearer 取回一条真对话），不是照着
文档猜的：`mapping` 的键是 uuid、和先后无关，正文在 `message.content.parts` 里。

这一层是纯函数，所以它测的是判断本身：**顺序按时间**、**取不了的东西跳过而不是
让整页打不开**、**看不懂的东西要说看不懂而不是给一个空页**。
"""
from __future__ import annotations

import json

import pytest

from mirror import reader
from tests.fake_upstream import CONVERSATION_BODY


def test_按时间排_不按字典序():
    """`mapping` 是个字典，而它的键是 uuid —— 和对话先后**没有任何关系**。

    假上游故意把两者反过来（键 `zzz` 在前、时间在后），所以「按 keys 排」那种
    实现会在这里现形：用户那句会跑到回复后面去。
    """
    got = reader.extract(CONVERSATION_BODY)
    assert got["title"] == "确认收到"
    assert [m["role"] for m in got["messages"]] == ["user", "assistant"]
    assert got["messages"][0]["text"] == "只回两个字：收到"
    assert got["messages"][1]["text"] == "收到"


def test_取不了的条目跳过_而不是让整页打不开():
    """那一条图片消息（`multimodal_text`）不在结果里，而**别的两条都在**。

    一批旧对话里有一条带图的很常见；`parts` 里不是字符串就报错的话，
    这一页对那条对话永远是 502，而乘客要的只是「我以前说过什么」。
    """
    got = reader.extract(CONVERSATION_BODY)
    assert len(got["messages"]) == 2, "图片那条要跳过，不是报错"
    assert all(isinstance(m["text"], str) and m["text"] for m in got["messages"])


def test_空对话是空列表_不是错误():
    got = reader.extract(json.dumps({"title": "", "mapping": {}}).encode())
    assert got == {"title": "", "messages": []}


def test_看不懂的东西要说看不懂():
    """给一个空页和说一句「读不出来」是两件事：前者看起来像「这条对话是空的」。"""
    with pytest.raises(reader.Unreadable):
        reader.extract(b"<html>not json</html>")


def test_系统消息与工具消息不算对话():
    """`system` / `tool` 那些角色是上游的内部记账，不是乘客说过的话。"""
    raw = json.dumps({"title": "t", "current_node": "b", "mapping": {
        "a": {"parent": None, "message": {"author": {"role": "system"},
                          "content": {"content_type": "text", "parts": ["内部指引"]},
                          "create_time": 1}},
        "b": {"parent": "a", "message": {"author": {"role": "user"},
                          "content": {"content_type": "text", "parts": ["你好"]},
                          "create_time": 2}},
    }}).encode()
    got = reader.extract(raw)
    assert [m["text"] for m in got["messages"]] == ["你好"]
