"""领域错误。

只有调用方真的会分别处理的错误才建类型；其余用 ValueError。
不写兜底式 except —— 让不该发生的异常直接暴露，比静默吞掉好。
"""


class ChatShareError(Exception):
    """本系统所有可预期错误的基类。"""


class NotFound(ChatShareError):
    """对象不存在。"""


class Conflict(ChatShareError):
    """状态冲突：当前状态不允许这个操作。"""


class Denied(ChatShareError):
    """鉴权或权益不足。"""


# --- 号池 ---
class NoCapacity(ChatShareError):
    """没有可分配的同车型空号。"""


class AccountUnavailable(ChatShareError):
    """这个上游号当前不可用（冷却中、故障或已停用）。"""


class AccountMisconfigured(ChatShareError):
    """这个号在库里的资料不足以发一次请求（典型：画像缺 impersonate）。

    **不是网络问题，不是上游问题，是这个号自己的数据有问题。** 只能靠人处理：
    要么把画像补全，要么把它下线。所以健康检查把它判成**故障**——
    它确实接不了客，而「接不了客」正是故障的定义。

    单独一个类型是为了让调用方能精确地认出它：不接住的话，一个资料有问题的号
    会让整轮健康检查抛异常停摆，其余几十个号的复查跟着一起做不了。
    """


# --- 闸口 ---
class Cooling(Exception):
    """闸口拒绝放行：账号在冷却。

    带一个明确的「几点可以再试」，调用方要如实告诉用户，
    不要把它包装成 500 或空成功。
    """

    def __init__(self, account_id: str, retry_at: int, reason: str) -> None:
        super().__init__(f"{account_id} cooling until {retry_at}: {reason}")
        self.account_id = account_id
        self.retry_at = retry_at
        self.reason = reason


# --- 支付 ---
class PaymentRejected(ChatShareError):
    """渠道回复不可信：验签失败、金额不符、订单状态不允许。"""


class OrderClosed(ChatShareError):
    """订单已关闭，不能再付款。"""
