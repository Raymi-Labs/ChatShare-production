"""读一份浏览器导出的会话（实际到手的是聊天软件存下来的 RTF）。

**夹具里的值是编的**，形状照真的抄：一条 `{"WARNING_BANNER":…,"accessToken":…,
"sessionToken":…,"account":{…},"user":{…}}`，外面裹着 RTF 的格式组与 `\\par`。
"""
from __future__ import annotations

import json

from tools.session_export import as_record, objects_in, read
from tools.session_export import rtf_text

ENTRY = {
    "WARNING_BANNER": "!!!!!!!! DO NOT SHARE !!!!!!!!",
    "accessToken": "eyJfake_access",
    "sessionToken": "eyJfake_session",
    "account": {"id": "11111111-2222-3333-4444-555555555555", "planType": "plus"},
    "user": {"email": "someone@example.com"},
    "expires": "2026-11-14T00:00:00Z",
}


def _rtf(entries: list[dict]) -> bytes:
    """把条目裹成 RTF：头上的格式组、`\\par` 换行、花括号转义。"""
    body = "\\par ".join(
        json.dumps(entry, ensure_ascii=False).replace("{", "\\{").replace("}", "\\}")
        for entry in entries)
    return ("{\\rtf1\\ansi\\deff0{\\fonttbl{\\f0 Courier;}}"
            "{\\*\\generator test;}" + body + "}").encode("cp936")


def test_从_rtf_里读出条目(tmp_path):
    path = tmp_path / "export.rtf"
    path.write_bytes(_rtf([ENTRY]))
    text = rtf_text(path.read_bytes())
    assert "DO NOT SHARE" in text
    found = objects_in(text)
    assert len(found) == 1 and found[0]["account"]["id"] == ENTRY["account"]["id"]


def test_头上的格式组不影响配对(tmp_path):
    """从文本开头做花括号配对的话，`{Courier;}` 会让深度永远回不到 0，
    一个对象都取不到——第一版就是这么白跑一趟的。"""
    path = tmp_path / "export.rtf"
    path.write_bytes(_rtf([ENTRY, {**ENTRY, "account": {**ENTRY["account"],
                                                        "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}}]))
    found = objects_in(rtf_text(path.read_bytes()))
    assert len(found) == 2


def test_一条导出变成导入器认的记录():
    record = as_record(ENTRY, "ua-of-ours")
    assert record["account_id"] == ENTRY["account"]["id"]
    assert record["tier"] == "plus"
    assert record["session_token_v2"] == "eyJfake_session"
    assert record["access_token"] == "eyJfake_access"
    assert record["user_agent"] == "ua-of-ours"
    assert record["jar"] == {}, "导出里没有 cookie 罐：会话完全由会话令牌承载"


def test_同一个号只留一条_取令牌最长的那条(tmp_path):
    """**长的在前、短的在后**。反过来的话，「总是覆盖」这个错法会得到同样的
    结果，测试就是绿的——而它在真实数据里会让短的那份（旧的、可能已经过期的）
    覆盖掉长的那份。"""
    path = tmp_path / "export.rtf"
    path.write_bytes(_rtf([{**ENTRY, "sessionToken": "eyJfake_session_longest"},
                           {**ENTRY, "sessionToken": "eyJfake_short"}]))
    records = read(str(path), "ua")
    assert len(records) == 1
    assert records[0]["session_token_v2"] == "eyJfake_session_longest"


def test_没有号_id_的条目不算数(tmp_path):
    path = tmp_path / "export.rtf"
    path.write_bytes(_rtf([{**ENTRY, "account": {"planType": "plus"}}]))
    assert read(str(path), "ua") == []
