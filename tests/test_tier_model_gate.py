"""档位模型门禁：白名单必须覆盖该档账号上游真实提供的型号。

本文件钉死一条被实测证伪过的契约：**Pro 档用户必须能用 Pro 档型号**。

背景（2026-09-13 浏览器实测，两个账号并存对照）：

  - Pro 账号的 ``/backend-api/models`` 提供 ``gpt-5-5-pro`` / ``gpt-5-6-pro`` /
    ``gpt-6-pro`` / ``o3-pro``，模型选择器是 5 档滑杆（含「Pro」）；
  - Plus 账号的同一接口**一个 pro 型号都没有**，滑杆只有 3 档。

而 ``_DEFAULT_TIERS`` 里 plus 与 pro 两个档的 ``models`` 逐字相同，且都照着 Plus 账号的
列表建 —— 于是 Pro 档用户点开滑杆第 5 档「Pro (GPT-6)」发消息，网关在
``gateway/f_conversation_gateway.py`` 判 403，界面显示「当前档位不包含此模型」。
付了 Pro 的钱、用不了 Pro 的档，这是收入级缺陷。

修法是把四个 pro 型号只加进 pro 档。本文件同时钉死「只加 pro 档」这一半 ——
Plus 账号上游不提供它们，写进 plus 档等于给 Plus 用户开一个必然失败的选择。

纯函数测试，不碰数据层。
"""
import utils.tiers as tiers

# 2026-09-13 实测：Pro 账号上游提供、Plus 账号不提供的型号。
PRO_ONLY_MODELS = ("gpt-5-5-pro", "gpt-5-6-pro", "gpt-6-pro", "o3-pro")

# 两个档共同具备、且已在线上用了很久的型号（回归保护：修 pro 档不能碰掉这些）。
SHARED_MODELS = (
    "gpt-5-5", "gpt-5-5-instant", "gpt-5-6", "gpt-5-6-instant",
    "gpt-5-5-thinking", "gpt-5-6-thinking",
    "gpt-5.5-wm", "gpt-5.6-sol-wm", "gpt-5.6-terra-wm", "gpt-5.6-luna-wm", "gpt-6-astra-wm",
    "gpt-5-3-mini", "gpt-5-5-mini", "gpt-5-6-mini", "gpt-5-4-t-mini", "gpt-5-6-t-mini",
    "research",
)


def test_pro_tier_allows_every_pro_model_its_accounts_serve():
    """Pro 档必须放行 Pro 账号上游提供的全部 pro 型号。

    这是被实测证伪的那条：四个全判 False 时，Pro 用户的选择器第 5 档点了就报
    「当前档位不包含此模型」。
    """
    blocked = [m for m in PRO_ONLY_MODELS if not tiers.tier_allows_model("pro", m)]
    assert blocked == [], f"Pro 档仍拦住了上游提供给他的型号: {blocked}"


def test_plus_tier_rejects_pro_models_its_accounts_cannot_serve():
    """Plus 档不得放行 pro 型号 —— Plus 账号上游根本不提供。

    放行它们不会「多给用户一点」，只会让 Plus 用户选中一个号池必然拒绝的选项：
    与本次修复前 Pro 档的故障是同一个形状，只是换了受害者。
    """
    leaked = [m for m in PRO_ONLY_MODELS if tiers.tier_allows_model("plus", m)]
    assert leaked == [], f"Plus 档错误地放行了账号无法提供的型号: {leaked}"


def test_pro_tier_is_a_superset_of_plus_for_shared_models():
    """Pro 账号的上游列表是 Plus 的超集，档位白名单不能反向收窄。

    只钉住共同的型号：它们两档都得放行。若哪天有人「清理」pro 档列表时漏掉一条，
    这条会先红，而不是等 Pro 用户在界面上发现。
    """
    missing_pro = [m for m in SHARED_MODELS if not tiers.tier_allows_model("pro", m)]
    missing_plus = [m for m in SHARED_MODELS if not tiers.tier_allows_model("plus", m)]
    assert missing_pro == [], f"pro 档漏了共有型号: {missing_pro}"
    assert missing_plus == [], f"plus 档漏了共有型号: {missing_plus}"


def test_empty_and_auto_models_stay_open():
    """空模型与 ``auto`` 不受白名单约束（既有语义，本修不应改变）。"""
    for tier_id in ("plus", "pro"):
        assert tiers.tier_allows_model(tier_id, "") is True
        assert tiers.tier_allows_model(tier_id, "auto") is True


def test_unknown_model_is_still_refused():
    """白名单仍然是白名单：未知型号照拒，修 pro 档没有把它变成放行一切。"""
    assert tiers.tier_allows_model("pro", "gpt-9-nonexistent") is False
