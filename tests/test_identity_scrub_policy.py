"""身份脱敏的判定必须可枚举、可验证（F#4，2026-09-14）。

旧实现是 fail-open 的，两个方向都能漏：

* 前置条件 ``"application/json" in content_type`` 是一个**子串**判据 —— 上游把
  content-type 换成 ``text/json``、``application/jsonl``、带其它参数的花样，或者
  干脆不给 content-type，整条脱敏就被静默跳过；
* 字段表 ``_GENERIC_IDENTITY_FIELDS`` 是一张 **denylist** —— 上游新增一个身份字段
  （``contact_email``、``mobile``、``real_name``……）就静默泄漏。

第一版修完之后留了一句**假声明**：「未脱敏只剩三种情形」。独立验证在 2026-09-14 证伪了
它 —— 把「替换计数为 0」读成「体里没有身份字段」，而这两件事并不等价：

* ``backend-api/me`` 的 ``{"user": {"real_name": …, "display_name": …}}`` 原样返回；
* ``backend-api/me`` 的 ``{"display_name": …, "address": …}`` 原样返回；
* ``backend-alt/me`` 的顶层 ``name`` / ``phone_number`` 无人替换（只有 email 被救回）。

所以本文件不再断言「只剩三种情形」，而是**驱动真实载荷收集实现实际产出的判决标签**，
再与登记表比对（第 10 节）。标签不是测试里写死的字符串：做判定的那段代码在决定不动手
时自己产出标签（`reverseProxy.ScrubReport`），登记表 `reverseProxy.UNSCRUBBED_CASES`
只是给这些标签配的文字说明。

上一版（6c8d1bf）声称「两边的键集合必须相等，所以新增一条逃逸而不登记就会红」——
**这句话是假的**：那时表是手写的、实现从不读它，测试比较的是两张手写表。把
`_scrub_identity_fields` / `_scrub_identity_values` / `_scrub_json_container` 全换成
返回 0 的 no-op（= 凭空新增一整类逃逸，`/me` 的身份字段逐字节原样返回），那条测试
仍然全绿。第 10 节的 `test_every_unscrubbed_case_has_a_pinning_test` 的 docstring 里
写清了现在**能**证明什么、**不能**证明什么。

识别器（能动手的四类，见 reverseProxy 的节首说明）：

  R1 字段名表（身份节点内全量 + ``account_*`` 前缀）；
  R2 身份键名词根（身份节点内）：``real_name`` / ``display_name`` / ``address`` …；
  R3 邮箱族（键名精确命中；键名暗示 + 值就是邮箱形状 —— **后半个条件只在身份节点内
     可以省略**，见下）；
  R4 电话形状（身份节点内）。

R3 在身份节点**之外**要求键名精确命中或暗示邮箱：`{"login": "bob@example.com"}` 在
`/me` 里会被替换、在 `backend-api/models` 里不会。上一版的表把这一层写成「R3 全量
生效」，与代码不符 —— 第 10 节的语料里有这一条。

另外两类回归也在这里：合成邮箱不能退化成空串（官方前端要求 user 至少有 email 或
phone，两者都空会让它抛错并带走依赖用户状态的整块 UI），以及「没命中就不重写」
—— 非身份响应必须逐字节原样下发。
"""

import asyncio
import json
import logging

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import StreamingResponse

from gateway import reverseProxy
from gateway.identity import is_mirror_email, mirror_email

_OWNER_EMAIL = "owner@example.com"
_OWNER_NAME = "Real Owner"


def _scrub(body, *, path, content_type="application/json", seed_cookie="seed-abc"):
    """走真实的 `_rewrite_and_scrub`（URL 改写是 no-op：host 保持原样）。"""
    return reverseProxy._rewrite_and_scrub(
        body, path=path, base_url="https://chatgpt.com", petrol="https",
        origin_host="chatshare.tv", seed_cookie=seed_cookie, content_type=content_type,
    )


def _me_payload(**extra):
    payload = {"id": "u-1", "email": _OWNER_EMAIL, "name": _OWNER_NAME,
               "phone_number": "+1 555 0100", "picture": "https://x/y.png"}
    payload.update(extra)
    return json.dumps(payload)


# ---------------------------------------------------------------------------
# 1. 范围表：有限取值，逐项枚举。
# ---------------------------------------------------------------------------

_SCOPE_CASES = [
    # (path, 期望的 scope)
    ("backend-api/me", reverseProxy.SCRUB_SCOPE_IDENTITY),
    ("/backend-api/me", reverseProxy.SCRUB_SCOPE_IDENTITY),
    ("backend-api/me/", reverseProxy.SCRUB_SCOPE_IDENTITY),
    ("backend-api/settings", reverseProxy.SCRUB_SCOPE_IDENTITY),
    ("backend-api/user", reverseProxy.SCRUB_SCOPE_IDENTITY),
    ("backend-api/models", reverseProxy.SCRUB_SCOPE_ACCOUNT),
    ("backend-api/accounts/check/acc-1", reverseProxy.SCRUB_SCOPE_ACCOUNT),
    ("backend-api/conversation", reverseProxy.SCRUB_SCOPE_ACCOUNT),
    # backend-alt 是同一批上游端点的镜像别名，此前整族漏判（只判 "backend-api/" 子串）。
    ("backend-alt/conversation", reverseProxy.SCRUB_SCOPE_ACCOUNT),
    # 镜像别名是**同一个上游端点**的另一条路径，身份档必须跟着展开（实测 2026-09-14：
    # backend-alt/me 掉在 account 档，顶层 name / phone_number 无人替换）。
    ("backend-alt/me", reverseProxy.SCRUB_SCOPE_IDENTITY),
    ("backend-alt/settings", reverseProxy.SCRUB_SCOPE_IDENTITY),
    ("backend-alt/user", reverseProxy.SCRUB_SCOPE_IDENTITY),
    # 非账号面：静态资源 / 沙箱 / NextAuth / 空路径。
    ("cdn/assets/main-abc.js", reverseProxy.SCRUB_SCOPE_NONE),
    ("assets/main-abc.js", reverseProxy.SCRUB_SCOPE_NONE),
    ("sandbox/index.html", reverseProxy.SCRUB_SCOPE_NONE),
    ("api/auth/session", reverseProxy.SCRUB_SCOPE_NONE),
    ("backend-api", reverseProxy.SCRUB_SCOPE_NONE),
    ("", reverseProxy.SCRUB_SCOPE_NONE),
    ("/", reverseProxy.SCRUB_SCOPE_NONE),
]


@pytest.mark.parametrize("path, expected", _SCOPE_CASES)
def test_scope_is_a_finite_decision_table(path, expected):
    assert reverseProxy.identity_scrub_scope(seed_cookie="seed-abc", path=path) == expected


def test_scope_table_covers_every_declared_scope():
    """没有作用域是「声明了却测不到」的 —— 枚举表必须覆盖全部三个取值。"""
    reachable = {expected for _, expected in _SCOPE_CASES}
    assert reachable == {
        reverseProxy.SCRUB_SCOPE_NONE,
        reverseProxy.SCRUB_SCOPE_ACCOUNT,
        reverseProxy.SCRUB_SCOPE_IDENTITY,
    }


@pytest.mark.parametrize("path", [case[0] for case in _SCOPE_CASES])
def test_without_a_seed_cookie_nothing_is_scrubbed(path):
    """直连 API 客户端 / 匿名请求：scope 一律 none，与路径无关。

    这是「无 seed cookie」这**一条**判定覆盖全部路径，而不是每个路径各判一次。
    """
    assert reverseProxy.identity_scrub_scope(seed_cookie="", path=path) == reverseProxy.SCRUB_SCOPE_NONE


@pytest.mark.parametrize("path, expected", [
    (path, expected) for path, expected in _SCOPE_CASES
    if expected == reverseProxy.SCRUB_SCOPE_NONE
])
def test_scope_none_leaves_the_owner_identity_untouched(path, expected):
    """范围 none 的响应里，持有者真实身份原样保留 —— 这是刻意放行的取值。

    这条不是「漏」，而是判定表里明确写着 none 的一格：静态资源 / 沙箱文档 / 未登记
    路径族的响应体里没有镜像用户需要看到的账号身份。断言它原样，是为了让「未脱敏」
    这件事有一个可读、可枚举的出口，而不是靠某个条件不成立碰巧放行。

    注意这一档内部还有两种理由（判定见 identity_scrub_decision）：没有 seed cookie，
    与路径族没登记。这里断言的是**行为**一样（都原样下发）；理由的分辨由第 10 节的
    语料负责。
    """
    body = json.dumps({"email": _OWNER_EMAIL, "name": _OWNER_NAME})
    assert _scrub(body, path=path) == body


def test_every_account_prefix_has_the_same_identity_leaves():
    """身份档按「账号面前缀 × 叶子段」展开：新增前缀或叶子段不可能只加一半。

    上一版把三个路径写死在 backend-api 上，镜像别名 backend-alt/me 因此掉在 account 档
    （实测 2026-09-14）。这条测试把展开规则本身钉住，而不是逐个路径补例。
    """
    expected = {prefix + leaf
                for prefix in reverseProxy._ACCOUNT_SCOPED_PREFIXES
                for leaf in reverseProxy._IDENTITY_LEAVES}
    assert reverseProxy._IDENTITY_PATHS == expected
    assert {prefix + "me" for prefix in reverseProxy._ACCOUNT_SCOPED_PREFIXES} == reverseProxy._ME_PATHS
    for prefix in reverseProxy._ACCOUNT_SCOPED_PREFIXES:
        assert reverseProxy.identity_scrub_scope(seed_cookie="s", path=prefix + "me") \
            == reverseProxy.SCRUB_SCOPE_IDENTITY
        assert reverseProxy.identity_scrub_scope(seed_cookie="s", path=prefix + "models") \
            == reverseProxy.SCRUB_SCOPE_ACCOUNT


@pytest.mark.parametrize("path", [
    "backend-api/me",
    "/backend-api/me",
    "backend-api/me/",
    "//backend-api//me",
    "backend-api/./me",
    "backend-api/x/../me",
    "Backend-Api/me",
    "BACKEND-API/ME",
    "backend-alt/ME/",
])
def test_equivalent_spellings_of_an_identity_path_land_in_one_scope(path):
    """同一端点的等价拼写必须同一档：判定看端点的身份，不看调用方怎么写。

    兜底路由是 `{path:path}`，任何拼写都会原样转发上游，而上游对大小写 / 多斜杠 /
    点段的宽容度未知。只比字符串就会给出**更松**的一档 —— ``Backend-Api/me`` 曾经判成
    none，等于整条响应不脱敏（同一族的 bug 已经在 backend-alt/me 上被实测到）。
    """
    assert reverseProxy.identity_scrub_scope(seed_cookie="seed-abc", path=path) \
        == reverseProxy.SCRUB_SCOPE_IDENTITY


@pytest.mark.parametrize("path", ["backend-v2/me", "backend-alt2/me", "backend/me"])
def test_unregistered_path_family_is_enumerated_not_guessed(path):
    """U10：路径族是**登记制** —— 未登记的前缀判成 none，这一格是具名的残留。

    这不是「随手放过」：上游若再出现一个镜像前缀（`backend-alt` 就是这么来的），关闭
    方式只有一条 —— 加进 `_ACCOUNT_SCOPED_PREFIXES`，加完整族自动同档（见上一条）。
    这条测试把这个边界钉在明处，并登记在 UNSCRUBBED_CASES 里。
    """
    assert reverseProxy.identity_scrub_scope(seed_cookie="seed-abc", path=path) \
        == reverseProxy.SCRUB_SCOPE_NONE


# ---------------------------------------------------------------------------
# 1b. R2：身份节点内的键名词根（上游新增字段名追得上）。
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["backend-api/me", "backend-alt/me"])
def test_new_identity_key_names_inside_identity_nodes_are_scrubbed(path):
    """`real_name` / `display_name` / `address` 不在字段名表里，词根判据追得上。

    实测形态（2026-09-14）：``/me`` 的 ``{"user": {"real_name": …}}`` 与
    ``{"display_name": …, "address": …}`` 曾逐字节原样返回。这是本文件第一版
    声称「未脱敏只剩三种情形」时漏掉的那一类：替换计数为 0，但体里**有**身份字段。
    """
    out = json.loads(_scrub(json.dumps({
        "id": "u-1",
        "display_name": "Johnny",
        "address": "1 Main St",
        "user": {"id": "u-1", "real_name": "John Smith", "username": "jsmith"},
    }), path=path))
    assert "Johnny" not in json.dumps(out) and "1 Main St" not in json.dumps(out)
    assert out["display_name"] == "ChatGPT", "命名类与 R1 的 name 用同一个合成值（保持字符串）"
    assert out["address"] == ""
    assert out["user"]["real_name"] == "ChatGPT"
    assert out["user"]["username"] == "ChatGPT"
    assert out["id"] == "u-1" and out["user"]["id"] == "u-1", "标识必须原样（要回传上游）"


@pytest.mark.parametrize("path", ["backend-api/me", "backend-alt/me"])
def test_mirror_alias_identity_path_scrubs_top_level_identity(path):
    """镜像别名与主名同档：测的是同一条判定在两条路径上给出同一个结果。

    实测形态（2026-09-14）：``backend-alt/me`` 掉在 account 档，顶层 ``name`` /
    ``phone_number`` 无人替换 —— email 被值级判据救回，于是「邮箱被换、姓名电话原样」。
    """
    out = json.loads(_scrub(_me_payload(), path=path))
    assert out["name"] == "ChatGPT"
    assert out["picture"] == ""
    assert out["phone_number"] == ""
    assert is_mirror_email(out["email"])


def test_the_same_key_is_scrubbed_inside_an_identity_node():
    """U5（非身份节点的词根残留）的对照面：同一个键名在身份节点内必须被替换。"""
    out = json.loads(_scrub(json.dumps({"user": {"id": "u-1", "address": "1 Main St"}}),
                            path="backend-api/me"))
    assert out["user"]["address"] == ""


def test_an_email_named_key_with_a_token_in_it_is_synthesised_not_blanked():
    """R2 与 R3 的**顺序**：`email_address` 命中词根 `address`，但必须走邮箱族合成。

    词根判据把它置空会造出「email 空 + phone 空」——正是官方前端抛错的那个形态
    （见 mirror_email 与 _EMAIL_FIELDS 的说明）。
    """
    out = json.loads(_scrub(json.dumps({"id": "u-1", "email_address": _OWNER_EMAIL}),
                            path="backend-api/me"))
    assert out["email_address"] != "" and is_mirror_email(out["email_address"])
    assert out["email_address"] == mirror_email("u-1")


def test_token_matching_never_turns_a_container_into_a_string():
    """键名命中但值是容器时不动手 —— 类型变了就是改坏结构，不是脱敏。"""
    body = json.dumps({"user": {"id": "u-1", "address": {"city": "Springfield"}}})
    out = json.loads(_scrub(body, path="backend-api/me"))
    assert out["user"]["address"] == {"city": "Springfield"}


def test_token_matching_skips_booleans_but_scrubs_numbers():
    """布尔值不承载身份文本，而它的键名常常是谓词（`is_phone_verified`）—— 不动它。

    数字则相反：`{"phone": 13800138000}` 是身份值的另一种写法，必须替换 —— 置 0 只为
    保住 JSON 类型（前端可能拿它做算术）。**子串命中就从严**：连 `picture_count` 这种
    计数键也会被置 0，这是刻意的方向（误伤显示 vs 泄漏身份）。
    """
    out = json.loads(_scrub(json.dumps({
        "user": {"id": "u-1", "is_phone_verified": True, "phone": 13800138000,
                 "picture_count": 3, "total": 3}}), path="backend-api/me"))
    assert out["user"]["is_phone_verified"] is True, "谓词不能被改成字符串"
    assert out["user"]["phone"] == 0, "数字形式的电话同样是身份值（类型保持数字）"
    assert out["user"]["picture_count"] == 0, "词根命中即从严，代价是显示而不是泄漏"
    assert out["user"]["total"] == 3, "键名不含词根的字段不受影响"
    assert out["user"]["id"] == "u-1"


# ---------------------------------------------------------------------------
# 2. content-type 不再是前置条件（旧实现的 fail-open 入口）。
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("content_type", [
    "application/json",
    "application/json; charset=utf-8",
    "APPLICATION/JSON",
    "application/json;charset=UTF-8",
    "text/json",
    "application/vnd.openai+json",
    # 以下四种在旧实现里**整条绕过**脱敏（子串判据不含 application/json）。
    "application/octet-stream",
    "text/html",
    "application/javascript",
    "",
])
def test_body_not_content_type_decides_whether_to_scrub(content_type):
    out = json.loads(_scrub(_me_payload(extra=1), path="backend-api/me", content_type=content_type))
    assert out["name"] == "ChatGPT", content_type
    assert out["email"] != _OWNER_EMAIL, content_type
    assert out["email"].endswith("@mirror.invalid"), content_type


def test_missing_content_type_is_not_a_bypass():
    """header 缺失（旧判据下 `"application/json" in ""` 为假）不再能绕过脱敏。"""
    out = json.loads(_scrub(_me_payload(), path="backend-api/me", content_type=None))
    assert out["email"] != _OWNER_EMAIL
    assert out["name"] == "ChatGPT"


# ---------------------------------------------------------------------------
# 3. 体不是 JSON 容器 —— 唯一一条「声称是 JSON 却没脱敏」的路径，且要留痕。
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    "<!doctype html><html>owner@example.com</html>",
    '{"truncated": ',
    "not json at all",
])
def test_non_json_body_is_passed_through_byte_identical(body):
    assert _scrub(body, path="backend-api/me") == body


def test_json_content_type_with_a_non_json_body_is_reported(caplog):
    """旧实现在这条路径上是**静默放行**（except 后原样透传）；现在至少留下信号。"""
    with caplog.at_level(logging.WARNING):
        body = "<html>login page</html>"
        assert _scrub(body, path="backend-api/me") == body
    assert "identity_scrub" in caplog.text
    # 告警不得带出响应体（体里可能正是被请求保护的身份信息）。
    assert "login page" not in caplog.text


def test_an_honest_non_json_response_is_not_flagged(caplog):
    """HTML/JS 响应本来就该原样放行，不该刷告警。"""
    with caplog.at_level(logging.WARNING):
        _scrub("<html>public landing</html>", path="backend-api/me", content_type="text/html")
    assert "identity_scrub" not in caplog.text


@pytest.mark.parametrize("body", ["", "null", "123", '"a string"'])
def test_non_container_json_is_not_rewritten_and_not_flagged(body, caplog):
    """标量 JSON 是合法 JSON，只是没有字段可脱 —— 不许刷告警（轮询端点会打爆日志）。"""
    with caplog.at_level(logging.WARNING):
        assert _scrub(body, path="backend-api/me") == body
    assert "identity_scrub" not in caplog.text


# ---------------------------------------------------------------------------
# 4. 字段名 denylist 之外的第二层：值的形状。
# ---------------------------------------------------------------------------

def test_identity_fields_that_are_not_in_the_denylist_are_still_scrubbed():
    """上游新增一个身份字段名（denylist 追不上），键名 + 值形状追得上。"""
    body = json.dumps({
        "id": "u-1",
        "contact_email": "second@example.com",     # 不在字段表里
        "login_identifier": "login@example.com",   # 不在字段表里，但值就是邮箱形状
        "mobile": "13800138000",                   # 电话形状（身份节点内）
        "recovery_phone": "+44 20 7946 0958",      # 电话形状
    })
    out = json.loads(_scrub(body, path="backend-api/me"))
    assert out["contact_email"] != "second@example.com"
    assert out["login_identifier"] != "login@example.com"
    assert is_mirror_email(out["contact_email"]), "替换成合成值，不是清空"
    assert out["mobile"] == "" and out["recovery_phone"] == ""


def test_email_rule_applies_on_non_identity_nodes_too():
    """邮箱在账号面的任何层级都替换：镜像用户不该从任何响应里读到持有者邮箱。

    字段名是上游随时会新增的东西，所以键名暗示（`*mail*`）+ 值是邮箱形状就动手。
    """
    body = json.dumps({"billing": {"contact_email": "billing@example.com"}})
    out = json.loads(_scrub(body, path="backend-api/account/billing"))
    assert is_mirror_email(out["billing"]["contact_email"])


def test_an_id_that_merely_contains_mail_is_not_touched():
    """键名暗示必须与值形状同时成立：`gmail_thread_id` 这类的值是标识，不是邮箱。"""
    body = json.dumps({"gmail_thread_id": "18f3a9c2d4e5", "email_notifications": True})
    assert json.loads(_scrub(body, path="backend-api/me")) == {
        "gmail_thread_id": "18f3a9c2d4e5", "email_notifications": True}


def test_conversation_content_is_not_rewritten_by_the_email_rule():
    """形状判据只认「值**就是**邮箱」的字段，不改正文。

    会话正文、附件名里恰好出现的邮箱形状字符串不是身份字段，替换它就是改坏用户数据
    （实测形态：附件名 `report@v2.xlsx`、正文里整段只有一个地址）。
    """
    body = json.dumps({
        "message": {"content": {"content_type": "text", "parts": ["bob@example.com"]}},
        "metadata": {"attachments": [{"name": "report@v2.xlsx"}]},
    })
    assert _scrub(body, path="backend-api/conversation/conv-1") == body


def test_phone_shape_is_confined_to_identity_nodes():
    """电话形状只在身份节点内替换：身份节点之外可能撞上日期串一类正常值。"""
    body = json.dumps({"started": "2026-09-14", "job": {"contact_phone": "13800138000"}})
    assert _scrub(body, path="backend-api/conversation/conv-1") == body


def test_date_shaped_values_inside_identity_nodes_survive():
    """`2026-09-14` 形状上就是数字加分隔符，与电话无法靠形状区分 —— 显式排除。"""
    body = json.dumps({"user": {"id": "u-1", "expires": "2026-09-14",
                                "phone_number": "+1 555 0100"}})
    out = json.loads(_scrub(body, path="backend-api/me"))["user"]
    assert out["expires"] == "2026-09-14"
    assert out["phone_number"] == ""


def test_residual_new_identity_field_name_outside_identity_nodes():
    """U8 残留：非身份节点里，电话形状的值（`contact_phone`）不会被替换。

    在身份节点之外按值形状判定会误伤会话正文与附件名（见上一条测试）。要闭合这一格
    需要上游给出结构信息，靠值形状做不到；它现在是 ``UNSCRUBBED_CASES`` 里**具名**的
    一格，不是「没命中字段表就静默放行」。
    """
    body = json.dumps({"contact_phone": "13800138000"})
    assert _scrub(body, path="backend-api/account/billing") == body


def test_identity_tokens_are_withheld_outside_identity_nodes():
    """U5：非身份节点上，R1（除 `account_*`）/R2/R4 刻意不生效 —— 钉住代价与理由。

    同一个键名在模型 / 工具 / 业务对象 / 会话节点里是**业务名**：``backend-api/models``
    的 ``{"name": "GPT-5"}`` 就是这个形态。在这里按名字替换会把用户可见的业务数据改坏
    （模型清单显示成 "ChatGPT"），所以这一格是具名的残留。
    """
    body = json.dumps({"models": [{"slug": "gpt-5", "name": "GPT-5"}],
                       "address": "1 Main St"})
    assert _scrub(body, path="backend-api/models") == body, "词根判据不得越出身份节点"


def test_identity_nested_under_an_unregistered_key_is_withheld_too():
    """U5 的另一半：身份对象挂在**未登记**的键名下时，同样落在这一格。

    身份节点是**登记制**（`_IDENTITY_NODE_KEYS` = user / profile / account / owner）。
    `{"personal": {"name": …}}`、`{"shipping_address": {"street": …}}` 里的字段不在
    登记节点内，识别器按设计不动手 —— 这一格是具名残留，不是「没命中就放行」。
    登记制的边界与 `_IDENTITY_NODE_KEYS` 的取舍写在实现里（一层语义，模型/业务名不能动）。
    """
    body = json.dumps({"user": {"id": "u-1",
                                "personal": {"name": "John Smith"},
                                "shipping_address": {"street": "1 Main St"}}})
    assert _scrub(body, path="backend-api/me") == body
    # 对照面：同一批字段挂在**已登记**的节点名下就会被替换 —— 差别只在键名。
    contrast = json.loads(_scrub(json.dumps({"user": {"id": "u-1", "name": "John Smith"}}),
                                 path="backend-api/me"))
    assert contrast["user"]["name"] == "ChatGPT"


@pytest.mark.parametrize("path", ["backend-api/me", "backend-alt/me"])
def test_unrecognized_key_inside_an_identity_node_survives(path):
    """U6：身份节点内、**键名认不出**的字段。

    三种形态：键名不含词根（`bio`）、键名暗示邮箱但值不是邮箱形状（`email_pref` ——
    键名与值必须同时成立才动手，见 _EMAIL_KEY_HINTS）、值不是字符串的电话（`contact`）。
    词根表追不上任意命名，按值形状判定又会改坏正文（见 U9）。这一格是具名的残留。
    """
    body = json.dumps({"user": {"id": "u-1", "bio": "John Smith, 1 Main St",
                                "email_pref": "John Smith", "contact": 13800138000}})
    assert _scrub(body, path=path) == body


@pytest.mark.parametrize("key", ["id", "account_id", "user_id", "chatgpt_user_id"])
def test_opaque_identifier_keys_are_exempt_from_every_rule(key):
    """U7：标识字段对所有识别器豁免，**包括邮箱形状**。

    理由不是「它不像身份」，而是这些值要原样回传上游（前端拿它做查找键），换掉会让
    上游认不出，代价是把一次可用的请求变成 404。这一格同样是具名的残留。
    """
    body = json.dumps({"user": {"id": "u-1", key: "john.smith@example.com"}})
    assert _scrub(body, path="backend-api/me") == body


def test_identity_embedded_in_free_text_is_not_rewritten():
    """U9：形状判据锚定整串，夹在更长文本里的身份信息不动 —— 改它就是改用户数据。

    身份节点内也一样：`bio` 里写着怎么联系本人，那是用户内容，不是字段级的身份字段。
    """
    body = json.dumps({
        "user": {"id": "u-1", "bio": "reach me at 555 0100 or john.smith@example.com"},
        "message": {"content": {"parts": ["write to john.smith@example.com"]}},
    })
    assert _scrub(body, path="backend-api/me") == body


@pytest.mark.parametrize("key, value", [
    ("id", "1234567890"),
    ("account_id", "1234567890"),
    ("conversation_id", "1234567"),
    ("created_at", "2026-09-14"),
])
def test_identifier_shaped_values_are_never_blanked(key, value):
    """标识类字段即使长得像电话也不能置空 —— 前端拿不到稳定键会坏掉。"""
    body = json.dumps({"user": {"id": "u-1", key: value}})
    assert json.loads(_scrub(body, path="backend-api/me")) == {"user": {"id": "u-1", key: value}}


@pytest.mark.parametrize("value", [
    "gpt-5", "GPT-5 Thinking", "oaidalleapi", "Plus", "no_constraint", "u-1", "acc-9",
])
def test_ordinary_short_values_are_not_mistaken_for_identity(value):
    """形状判据只认整串邮箱/电话；普通值一个都不能被改。"""
    body = json.dumps({"user": {"id": "u-1", "field": value}})
    assert json.loads(_scrub(body, path="backend-api/me"))["user"]["field"] == value


def test_names_outside_identity_nodes_are_preserved():
    """模型 / 工具 / 业务对象里的 name 不是身份字段（原有意图，继续钉住）。"""
    body = json.dumps({"models": [{"slug": "gpt-5", "name": "GPT-5"}]})
    out = json.loads(_scrub(body, path="backend-api/models"))
    assert out["models"][0]["name"] == "GPT-5"


def test_nested_business_name_is_preserved():
    """身份节点往下**一层**语义：`account.business.name` 是业务名，不是持有者姓名。"""
    body = json.dumps({"account": {"business": {"name": "Acme Workspace"}}})
    out = json.loads(_scrub(body, path="backend-api/me"))
    assert out["account"]["business"]["name"] == "Acme Workspace"


# ---------------------------------------------------------------------------
# 5. 官方前端的身份不变量：email 或 phone 至少有一个。
# ---------------------------------------------------------------------------

def test_synthetic_email_never_degrades_to_empty():
    """旧实现在节点没有 id 时会把 email 置空 —— 那正是前端抛错的那个形态。"""
    out = json.loads(_scrub(json.dumps({"email": _OWNER_EMAIL, "phone_number": ""}),
                            path="backend-api/me"))
    assert out["email"], "空 email + 空 phone 会让官方前端抛错"
    assert is_mirror_email(out["email"])


def test_synthetic_email_is_derived_from_the_account_id_when_present():
    """有 id 时按 id 派生：与 /api/auth/session、client-bootstrap 三处必须同值。"""
    out = json.loads(_scrub(_me_payload(), path="backend-api/me"))
    assert out["email"] == mirror_email("u-1")


def test_account_email_is_synthesised_too():
    out = json.loads(_scrub(json.dumps({"id": "u-1", "account_email": _OWNER_EMAIL}),
                            path="backend-api/me"))
    assert is_mirror_email(out["account_email"])


def test_scrubbing_is_idempotent():
    """缓存命中会重跑一次改写 + 脱敏；二次经过必须逐字节不变（否则水合会抖）。"""
    once = _scrub(_me_payload(), path="backend-api/me")
    assert _scrub(once, path="backend-api/me") == once


def test_scrubbing_keeps_the_response_a_valid_json_document():
    out = json.loads(_scrub(_me_payload(), path="backend-api/me"))
    assert isinstance(out, dict) and out["id"] == "u-1"


# ---------------------------------------------------------------------------
# 6. 没命中就不重写：非身份响应逐字节原样。
# ---------------------------------------------------------------------------

def test_a_response_without_identity_fields_is_byte_identical():
    """不命中身份字段时不得重新序列化（旧实现无条件 json.dumps 改写整份 body）。"""
    body = '{ "models" : [ {"slug": "gpt-5"} ],\n  "total": 1 }'
    assert _scrub(body, path="backend-api/models") == body


def test_account_scoped_scrub_touches_exactly_the_decided_fields():
    """account 档动哪些字段，逐项写清楚：account_* 名 + email 族；其余不动。

    `name` 与 `phone_number` 在非身份节点里必须原样 —— 它们是模型 / 工具 / 业务对象
    里最常见的字段名，按名字替换会把业务数据改坏（原有的「不误伤」意图）。
    """
    body = json.dumps({"account_name": "Acme", "name": "Work", "email": "x@acme.com",
                       "phone_number": "+1 555 0100"})
    out = json.loads(_scrub(body, path="backend-api/models"))
    assert out["account_name"] == "ChatGPT"
    assert is_mirror_email(out["email"])
    assert out["name"] == "Work"
    assert out["phone_number"] == "+1 555 0100"


# ---------------------------------------------------------------------------
# 7. /me 的 orgs 分支与畸形载荷。
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["backend-api/me", "backend-alt/me"])
def test_me_orgs_identity_is_scrubbed(path):
    """orgs 是 /me 之外的另一处身份面，镜像别名同样要走到这一支。"""
    body = json.dumps({"id": "u-1", "orgs": {"data": [
        {"id": "o-1", "title": "Acme Workspace", "description": "Acme",
         "name": "Acme", "email": "org@acme.com"}]}})
    org = json.loads(_scrub(body, path=path))["orgs"]["data"][0]
    assert org["email"] != "org@acme.com" and is_mirror_email(org["email"])
    assert org["title"] == "ChatGPT" and org["description"] == ""
    assert org["name"] == "ChatGPT"
    assert org["id"] == "o-1", "工作区 id 是业务标识，必须保留"


@pytest.mark.parametrize("payload", [
    [],                                  # /me 返回 JSON 列表（旧实现 .get() → AttributeError → 502）
    {"orgs": []},
    {"orgs": {"data": "not-a-list"}},
    {"orgs": {"data": [None, 7]}},
])
def test_malformed_me_payloads_do_not_raise(payload):
    assert _scrub(json.dumps(payload), path="backend-api/me") == json.dumps(payload)


# ---------------------------------------------------------------------------
# 8. 计数语义（「有没有替换」是重写 body 的唯一依据）。
# ---------------------------------------------------------------------------

def test_scrub_counter_reports_what_changed():
    assert reverseProxy._scrub_identity_fields({"name": "gpt-5"}) == 0
    assert reverseProxy._scrub_identity_fields({"name": "Owner"}, identity=True) == 1
    assert reverseProxy._scrub_identity_fields({"email": "a@b.com"}, identity=True) == 1
    assert reverseProxy._scrub_identity_fields({"account_name": "Acme"}) == 1


@pytest.mark.parametrize("node", ["string", 7, None, True, []])
def test_scrub_counter_is_total(node):
    assert reverseProxy._scrub_identity_fields(node) == 0


# ---------------------------------------------------------------------------
# 9. Route level：非流式 conversation / register-websocket 的响应也过同一条判定。
#
# 这一支此前是原样透传（不改写 URL，也不脱敏），因而是一条**未覆盖的泄漏路径**：
# 账号面 JSON 响应可以整条绕过判定。下面的替身把出网点全部换掉，断言接上判定后
# 「命中身份字段就脱敏、没命中就逐字节不变」。
# ---------------------------------------------------------------------------

class _FakeClient:
    """出网客户端替身：不连接任何东西，只满足 background=BackgroundTask(client.close)。"""

    def __init__(self, *args, **kwargs):
        pass

    async def get(self, url, **kwargs):
        assert "/backend-api/models" in str(url)
        return _FakeModelCatalog()

    async def close(self):
        return None


class _FakeUpstream:
    def __init__(self, body: bytes, content_type: str):
        self._body = body
        self.headers = {"content-type": content_type}
        self.status_code = 200
        self.cookies = {}

    async def acontent(self):
        return self._body

    async def atext(self):
        return self._body.decode()


class _FakeModelCatalog:
    status_code = 200

    def json(self):
        return {"models": [{"slug": "gpt-5", "is_work_mode_model": False}]}


@pytest.fixture
def conversation_upstream(monkeypatch):
    """把一个 GET/POST 上游响应接进真实的 chatgpt_reverse_proxy（出网全部替身化）。"""
    state = {"body": b"{}", "content_type": "application/json", "calls": 0}

    async def _fake_request(method, url, **kwargs):
        state["calls"] += 1
        if "/backend-api/models" in str(url):
            return _FakeModelCatalog(), _FakeClient()
        return _FakeUpstream(state["body"], state["content_type"]), _FakeClient()

    async def _noop_async(*args, **kwargs):
        return None

    async def _req_token(seed):
        return "req-token-abc"

    monkeypatch.setattr(reverseProxy, "_request_with_retry", _fake_request)
    monkeypatch.setattr(reverseProxy, "Client", _FakeClient)
    monkeypatch.setattr(reverseProxy, "resolve_seed_token", lambda request: "seed-abc")
    monkeypatch.setattr(reverseProxy, "enforce_tier", lambda *a, **k: None)
    monkeypatch.setattr(reverseProxy, "admit_generation", _noop_async)
    monkeypatch.setattr(reverseProxy, "get_real_req_token", _req_token)
    monkeypatch.setattr(reverseProxy, "verify_token", _noop_async)
    monkeypatch.setattr(reverseProxy, "refresh_cached_frontend", _noop_async)
    monkeypatch.setattr(reverseProxy, "get_session_cookie", lambda *a, **k: {})
    monkeypatch.setattr(reverseProxy, "record_usage", lambda *a, **k: None)
    monkeypatch.setattr(reverseProxy, "track_generation_client", lambda *a, **k: None)
    monkeypatch.setattr(reverseProxy, "pick_chatgpt_base_url", lambda: "https://chatgpt.com")
    monkeypatch.setattr(reverseProxy, "get_fp", lambda token: {})
    return state


def _proxy_request(path, method="GET"):
    """带 seed cookie 的请求：seed_cookie 是从 `token` cookie 取的。"""
    body = b'{"model": "gpt-5"}'

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": "/" + path,
        "raw_path": ("/" + path).encode(),
        "query_string": b"",
        "headers": [(b"host", b"chatshare.tv"), (b"user-agent", b"pytest"),
                    (b"cookie", b"token=seed-abc"),
                    (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 51234),
        "server": ("chatshare.tv", 443),
        "root_path": "",
    }, receive)


@pytest.mark.parametrize("path", ["backend-api/register-websocket", "backend-alt/register-websocket"])
def test_raw_passthrough_branch_scrubs_identity(conversation_upstream, path):
    conversation_upstream["body"] = json.dumps(
        {"account_name": "Acme Workspace", "id": "ws-1"}).encode()
    response = asyncio.run(reverseProxy.chatgpt_reverse_proxy(_proxy_request(path), path))
    assert response.status_code == 200
    assert b"Acme Workspace" not in response.body
    assert b"ws-1" in response.body, "非身份字段不得被改动"


def test_raw_passthrough_branch_keeps_a_clean_response_byte_identical(conversation_upstream):
    body = b'{"conversation_id": "conv-1", "message": {"content": "ok"}}'
    conversation_upstream["body"] = body
    response = asyncio.run(reverseProxy.chatgpt_reverse_proxy(
        _proxy_request("backend-api/register-websocket"), "backend-api/register-websocket"))
    assert response.body == body


def test_non_stream_conversation_response_with_identity_is_scrubbed(conversation_upstream):
    conversation_upstream["body"] = json.dumps(
        {"conversation_id": "conv-1", "email": _OWNER_EMAIL}).encode()
    response = asyncio.run(reverseProxy.chatgpt_reverse_proxy(
        _proxy_request("backend-api/conversation", method="POST"), "backend-api/conversation"))
    assert response.status_code == 200
    assert _OWNER_EMAIL.encode() not in response.body


def test_streaming_and_binary_bodies_never_enter_the_scrubber(conversation_upstream, monkeypatch):
    """U3：流式与二进制两支在 `_rewrite_and_scrub` 之外 —— 由「脱敏器没被调用」指认。

    SSE 帧与图片 / 音频 / 视频的 body 都不是 JSON 容器，原样转发。这里断言的是**分支
    形态**（响应类型 / 字节），而不是「某个体里的身份字段没被替换」—— 一支一支点清楚，
    不留「反正没调用」这种说不清的地方。
    """
    scrub_calls = []
    real_scrub = reverseProxy._scrub_response_body
    monkeypatch.setattr(reverseProxy, "_scrub_response_body",
                        lambda *a, **k: scrub_calls.append(a) or real_scrub(*a, **k))

    conversation_upstream["content_type"] = "text/event-stream"
    conversation_upstream["body"] = b'data: {"email": "owner@example.com"}\n\n'
    streamed = asyncio.run(reverseProxy.chatgpt_reverse_proxy(
        _proxy_request("backend-api/register-websocket"), "backend-api/register-websocket"))
    assert isinstance(streamed, StreamingResponse)
    assert "text/event-stream" in streamed.media_type

    conversation_upstream["content_type"] = "image/png"
    conversation_upstream["body"] = _OWNER_EMAIL.encode()
    binary = asyncio.run(reverseProxy.chatgpt_reverse_proxy(
        _proxy_request("backend-api/register-websocket"), "backend-api/register-websocket"))
    assert binary.body == _OWNER_EMAIL.encode(), "二进制按字节转发"

    assert scrub_calls == [], "流式 / 二进制分支不得进入脱敏器"


# ---------------------------------------------------------------------------
# 10. 「未脱敏」的登记表由实现产出：语料驱动真实载荷，收集实际判决。
# ---------------------------------------------------------------------------

def _verdict(path, body, *, content_type="application/json", seed_cookie="seed-abc"):
    """驱动真实的 `_rewrite_and_scrub`（含范围判定与体判定），只取判决。"""
    report = reverseProxy.ScrubReport()
    reverseProxy._rewrite_and_scrub(
        body, path=path, base_url="https://chatgpt.com", petrol="https",
        origin_host="chatshare.tv", seed_cookie=seed_cookie,
        content_type=content_type, report=report)
    return report.verdict


# 语料：每一条都是**真实载荷**（不是标签字符串），期望判决写在左边。
# 期望值取自 reverseProxy 的常量 —— 测试里不出现手写的判决字面量。
_CORPUS = [
    (reverseProxy.SCRUB_ACTED,
     dict(path="backend-api/me", body=json.dumps(
         {"id": "u-1", "email": _OWNER_EMAIL, "name": _OWNER_NAME,
          "phone_number": "+1 555 0100", "picture": "https://x/y.png"})),
     "身份顶层：四个识别器都动手"),
    (reverseProxy.UNSCRUBBED_SCOPE_NONE,
     dict(path="backend-api/me", body=json.dumps({"email": _OWNER_EMAIL}), seed_cookie=""),
     "无 seed cookie"),
    (reverseProxy.UNSCRUBBED_UNREGISTERED_PATH_FAMILY,
     dict(path="backend-v2/me", body=json.dumps({"email": _OWNER_EMAIL})),
     "路径族未登记"),
    (reverseProxy.UNSCRUBBED_BODY_NOT_A_JSON_CONTAINER,
     dict(path="backend-api/me", body="<html>owner@example.com</html>"),
     "体解析不出容器"),
    (reverseProxy.UNSCRUBBED_NOTHING_RECOGNIZABLE,
     dict(path="backend-api/models", body=json.dumps({"models": [{"slug": "gpt-5"}], "total": 1})),
     "容器里本就没有身份字段"),
    (reverseProxy.UNSCRUBBED_IDENTITY_FIELD_OUTSIDE_IDENTITY_NODES,
     dict(path="backend-api/models", body=json.dumps(
         {"models": [{"slug": "gpt-5", "name": "GPT-5"}], "address": "1 Main St"})),
     "身份键名落在身份节点之外"),
    (reverseProxy.UNSCRUBBED_IDENTITY_FIELD_OUTSIDE_IDENTITY_NODES,
     dict(path="backend-api/models", body=json.dumps({"login": "bob@example.com"})),
     "邮箱形状的值挂在**不暗示邮箱**的键名下、又在身份节点之外："
     "R3 的形状半边在身份节点外要求键名条件（上一版的表漏写了这一层）"),
    (reverseProxy.UNSCRUBBED_IDENTITY_FIELD_WITH_AN_UNRECOGNIZED_KEY,
     dict(path="backend-api/me", body=json.dumps(
         {"user": {"id": "u-1", "bio": "John Smith, 1 Main St",
                   "email_pref": "John Smith", "contact": 13800138000}})),
     "身份节点内认不出的键名"),
    (reverseProxy.UNSCRUBBED_OPAQUE_IDENTIFIER_KEY,
     dict(path="backend-api/me", body=json.dumps(
         {"user": {"id": "u-1", "account_id": "john.smith@example.com"}})),
     "标识豁免真的挡下了一次替换"),
    (reverseProxy.UNSCRUBBED_OPAQUE_IDENTIFIER_KEY,
     dict(path="backend-api/me", body=json.dumps({"user": {"id": "u-1", "account_id": "1234567890"}})),
     "同一个豁免挡下电话形状的替换"),
    (reverseProxy.UNSCRUBBED_PHONE_SHAPED_VALUE_OUTSIDE_IDENTITY_NODES,
     dict(path="backend-api/account/billing", body=json.dumps({"contact_phone": "13800138000"})),
     "身份节点之外的电话形状值"),
    (reverseProxy.UNSCRUBBED_IDENTITY_INSIDE_FREE_TEXT,
     dict(path="backend-api/me", body=json.dumps(
         {"user": {"id": "u-1", "bio": "reach me at 555 0100 or john.smith@example.com"}})),
     "身份信息夹在更长的文本里"),
]


def test_every_unscrubbed_case_has_a_pinning_test(conversation_upstream):
    """语料驱动真实载荷 → 收集实现实际产出的判决 → 与登记表比对。

    这条测试是「未脱敏可枚举」的执行点。它**能**证明三件事：

    1. 每条语料载荷的实际判决与期望值逐字节相等。期望值是 reverseProxy 的常量，
       不是测试里写的字面量；把 `_scrub_identity_fields` / `_scrub_identity_values` /
       `_scrub_json_container` 换成返回 0 的 no-op，身份载荷的判决会从 `SCRUB_ACTED`
       掉成 `NOTHING_RECOGNIZABLE`，第一段断言立刻红（6c8d1bf 上不会 —— 那时比的是
       两张手写表）。
    2. 语料实测产生的标签集合 == `UNSCRUBBED_CASES` 的键集合。
    3. `UNSCRUBBED_CASES` 的键集合 == 模块里声明的 `UNSCRUBBED_*` 常量集合
       （`UNSCRUBBED_CASE_LABELS`，由常量名推导）—— 新增一个残留标签而不登记就红。

    它**不能**证明的是：一条绕过判定、既不产出任何标签、也不在语料里的新分支。
    可枚举的是「实现认得的理由」，不是「所有可能的分支」。
    """
    collected = set()
    acted = 0
    for expected, kwargs, why in _CORPUS:
        verdict = _verdict(**kwargs)
        assert verdict == frozenset({expected}), \
            f"{why}：期望 {expected}，实际 {sorted(verdict)}"
        if verdict == frozenset({reverseProxy.SCRUB_ACTED}):
            acted += 1
        else:
            collected |= verdict
    # SCRUB_ACTED 不是残留情形（它是「动手了」），但它也必须**真的被语料产出过** ——
    # 否则「识别器还在工作」这句话在这条测试里没有任何证据。
    assert acted, "语料里没有一条载荷真的被脱敏：SCRUB_ACTED 从未产出"

    # 流式 / 二进制那一支在脱敏器之外，判决来自路由**分流判据本身**
    # （passthrough_branch 就是路由用来分流的那个函数）。这里驱动真实请求证明载荷
    # 确实落在那一支，再从同一个判据取标签 —— 不是测试自己写死一个字符串。
    conversation_upstream["content_type"] = "text/event-stream"
    conversation_upstream["body"] = b'data: {"email": "owner@example.com"}\n\n'
    streamed = asyncio.run(reverseProxy.chatgpt_reverse_proxy(
        _proxy_request("backend-api/register-websocket"), "backend-api/register-websocket"))
    assert isinstance(streamed, StreamingResponse), "这条载荷必须真的走流式支"
    stream_label = reverseProxy.passthrough_verdict(conversation_upstream["content_type"])
    assert stream_label == reverseProxy.UNSCRUBBED_STREAMED_OR_BINARY_BODY
    collected.add(stream_label)

    # 由常量**当场**推导，而不是用模块导入时的那份快照：快照只在「所有常量都写在
    # 推导之前」这个约定下成立，而约定不是机制 —— 常量一旦定义在快照那行之后，它就
    # 静默漏掉、等式照样成立。这里现场重推，常量定义在模块的哪个位置都算数。
    live_labels = reverseProxy._declared_unscrubbed_labels(vars(reverseProxy))
    assert live_labels == reverseProxy.UNSCRUBBED_CASE_LABELS, (
        "模块快照与现场推导不一致：有人把 UNSCRUBBED_* 常量定义在了快照之后"
    )
    assert collected == set(reverseProxy.UNSCRUBBED_CASES) == live_labels


def test_passthrough_branch_names_every_branch_that_skips_the_scrubber():
    """分流判据把「哪一支不过脱敏器」说全：只有 stream 与 image/audio/video 两支。

    这条不是重复上面那条 —— 上面证明的是「语料里那条载荷走了流式支」，这条钉住
    判据本身：普通 content-type 一律返回 None（= 要过脱敏器）。

    未证明的部分：这条联系靠「路由调用同一个函数」维持，测试只钉住函数本身。有人
    另写一个分支条件而不复用 passthrough_branch，这条测试发现不了 —— 与
    gateway/reverseProxy.py 里同名的自我限定注释保持一致，不要写成「不可能」。
    """
    for content_type in ("application/json", "text/html", "", "application/json; charset=utf-8"):
        assert reverseProxy.passthrough_branch(content_type) == reverseProxy._PASSTHROUGH_PLAIN
        assert reverseProxy.passthrough_verdict(content_type) is None
    for content_type in ("text/event-stream", "text/event-stream; charset=utf-8"):
        assert reverseProxy.passthrough_branch(content_type) == reverseProxy._PASSTHROUGH_STREAM
        assert reverseProxy.passthrough_verdict(content_type) \
            == reverseProxy.UNSCRUBBED_STREAMED_OR_BINARY_BODY
    for content_type in ("image/png", "audio/mpeg", "video/mp4"):
        assert reverseProxy.passthrough_branch(content_type) == reverseProxy._PASSTHROUGH_BINARY
        assert reverseProxy.passthrough_verdict(content_type) \
            == reverseProxy.UNSCRUBBED_STREAMED_OR_BINARY_BODY


def test_scope_decision_and_scope_are_one_judgement():
    """范围判定与其理由出自**同一个函数**：scope 为 none ⟺ 有一条具名理由。

    上一版的理由是在别处手写的，改判定不会让理由那一边红。现在两者必须同时成立。
    """
    for path, seed in [("backend-api/me", "seed-abc"), ("backend-api/me", ""),
                       ("backend-v2/me", "seed-abc"), ("cdn/assets/main.js", "seed-abc")]:
        scope, reason = reverseProxy.identity_scrub_decision(seed_cookie=seed, path=path)
        assert scope == reverseProxy.identity_scrub_scope(seed_cookie=seed, path=path)
        if scope == reverseProxy.SCRUB_SCOPE_NONE:
            assert reason in reverseProxy.UNSCRUBBED_CASE_LABELS, (path, seed)
        else:
            assert reason is None, (path, seed)


def test_a_scrubbed_response_is_never_labelled_as_untouched():
    """判决是二选一的：动手了就不属于任何残留情形。

    一条被改过的响应里可能仍有 `bio`（认不出的键）—— 那是该响应内部的漏点，不改变
    「这条响应被脱敏了」这个事实。两者混淆会让标签失去分辨力。
    """
    verdict = _verdict("backend-api/me", json.dumps(
        {"user": {"id": "u-1", "name": "Real Owner", "bio": "John Smith, 1 Main St"}}))
    assert verdict == frozenset({reverseProxy.SCRUB_ACTED})


def test_the_three_reproduced_gaps_are_closed_on_the_reported_payloads():
    """回归：独立验证在 010d2bd 上实测的三条，用**原样的载荷**钉住它们已关闭。

    载荷取自验证报告（真名 / 邮箱换成合成值）。三条都是「体是 JSON 容器、scope 生效、
    体里带身份字段」却被逐字节放行的形态 —— 关闭之后它们不再是未脱敏情形，所以这里
    断言的是替换**发生了**（判决为 SCRUB_ACTED），而不是枚举表里有一条。
    """
    reported = [
        ("backend-api/me", {"user": {"id": "u-1", "real_name": "John Smith",
                                     "display_name": "Johnny"}}),
        ("backend-api/me", {"id": "u-1", "display_name": "Johnny", "address": "1 Main St"}),
        ("backend-alt/me", {"id": "u-1", "email": "owner@example.com", "name": "Real Owner",
                            "phone_number": "+1 555 0100"}),
    ]
    for path, payload in reported:
        body = json.dumps(payload)
        scrubbed = _scrub(body, path=path)
        assert scrubbed != body, f"{path} 仍逐字节原样返回：{payload}"
        for value in ("John Smith", "Johnny", "1 Main St", "Real Owner", "+1 555 0100",
                      "owner@example.com"):
            assert value not in scrubbed, f"{value} 仍在响应里（path={path}）"
        assert _verdict(path, body) == frozenset({reverseProxy.SCRUB_ACTED})

    # 剩下的残留必须在枚举表里有名字，而不是留一句「体里没有身份字段」。
    names = set(reverseProxy.UNSCRUBBED_CASES)
    assert {reverseProxy.UNSCRUBBED_IDENTITY_FIELD_OUTSIDE_IDENTITY_NODES,
            reverseProxy.UNSCRUBBED_IDENTITY_FIELD_WITH_AN_UNRECOGNIZED_KEY} <= names


@pytest.mark.parametrize('path,ctype,body', [
    ('cdn/assets/icons-abcd.svg', 'image/svg+xml', b'<svg xmlns="http://www.w3.org/2000/svg"><symbol id="send"/></svg>'),
    ('assets/font-abcd.woff2', 'font/woff2', b'wOF2\x00\xff\x80'),
    ('assets/module-abcd.wasm', 'application/octet-stream', b'\x00asm\xff\x80'),
])
def test_public_binary_assets_preserve_bytes_on_cold_and_hot_paths(conversation_upstream, path, ctype, body):
    from utils import resp_cache
    resp_cache.invalidate_all()
    conversation_upstream.update(body=body, content_type=ctype)
    cold = asyncio.run(reverseProxy.chatgpt_reverse_proxy(_proxy_request(path), path))
    hot = asyncio.run(reverseProxy.chatgpt_reverse_proxy(_proxy_request(path), path))
    assert cold.body == hot.body == body
    assert cold.headers['content-type'] == hot.headers['content-type'] == ctype
    assert hot.headers['x-resp-cache'] == 'hit'
    assert conversation_upstream['calls'] == 1
    resp_cache.invalidate_all()
