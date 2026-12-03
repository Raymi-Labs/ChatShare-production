"""Operator markers that identify synthetic (non-user) feedback tickets.

One list, shared by submission defaults, the migration backfill and reports.
The bare word "测试" is deliberately absent: real users write it (for example
"希望能多帮忙测试"), and counting them as synthetic would hide real feedback.
"""

MARKERS = ('运维合成测试', '运维验收测试', '发布验收测试', '验收测试', '合成测试', '测试工单',
           '此为测试', '无需处理', '不包含真实用户信息', '不含用户隐私', '【运维测试】')


def is_synthetic(text) -> bool:
    return any(mark in (text or '') for mark in MARKERS)
