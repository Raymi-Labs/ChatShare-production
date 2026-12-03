"""错误。

分成几类不是为了好看，是因为**调用方要据此做不同的事**：
`NotFound` 是 404，`Denied` 是 403，`Conflict` 是「再试一次也没用，状态变了」，
`SoldOut` 是「现在不行，以后可能行」。合成一个的话，每个 except 都要去读错误文本。
"""
from __future__ import annotations


class CarpoolError(Exception):
    """所有自己抛的错误的根。

    带中文消息，因为这些消息**会直接给用户看**。写的时候就当是在跟用户说话，
    不要写「invalid state transition」这种只有自己看得懂的话。
    """


class NotFound(CarpoolError):
    pass


class Denied(CarpoolError):
    pass


class Conflict(CarpoolError):
    pass


class SoldOut(CarpoolError):
    """席位卖满了。

    和 `Conflict` 分开，因为它是**暂时的**：商品页要显示「暂时售罄」并列出
    其他选择，而不是「操作失败」。
    """


class PaymentRejected(CarpoolError):
    """付款通知不可信（金额不符、验签失败）。

    **不能当成「付款失败」**：钱可能真的收了。这条一律转人工，
    不自动开通也不自动退。
    """
