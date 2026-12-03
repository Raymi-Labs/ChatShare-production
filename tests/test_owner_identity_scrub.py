"""上游 SSR 标记里的账号持有者身份必须在下发前被擦除。

背景（2026-09-13 浏览器实测）：官方前端模板是**上游服务端渲染**出来的，标记里带着
账号持有者的真实显示名 —— 侧栏头像按钮的 ``aria-label="<姓名>  Pro, open profile
menu"`` 与紧邻的可见文本节点，Plus 页与 Pro 页各 2 处。``_rewrite_client_bootstrap``
只重写了 client-bootstrap 的 JSON，因此真名会随首屏一起到浏览器，React 接管后才被
匿名 session 覆盖（实测窗口约 300ms）。

修法是在**取回时**就擦除：缓存产物本身干净，``_static_shell`` 也才真正与账号无关
（否则不同姓名会算出不同 ``build_key``，把模板壳缓存按姓名打散）。

本文件钉死擦除的判据，尤其是**不误伤**的那一半：短名、已是匿名名、无姓名三种情况
都必须原样放行。
"""
import gateway.frontend_sync as fs


def _page(*names):
    """构造一份形状贴近真实模板的最小 HTML：aria-label + 可见文本各一处。"""
    label, text = names[0], names[-1]
    return (
        '<html><body>'
        f'<button data-testid="accounts-profile-button" aria-label="{label}  Pro, open profile menu">'
        f'<div class="truncate">{text}</div></button>'
        '</body></html>'
    )


def test_owner_name_is_removed_from_markup_and_aria_label():
    """两处真名都要消失 —— 这正是实测到的那两个位置。"""
    html = _page('Laura Evuh')
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'Laura Evuh'}})
    assert 'Laura Evuh' not in out
    assert n == 2
    assert 'ChatGPT  Pro, open profile menu' in out


def test_visible_text_node_is_also_scrubbed():
    """可见文本节点必须一起擦 —— 只擦 aria-label 的话，用户眼里还是真名。"""
    html = '<div class="truncate">Amy Donaghey</div>'
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'Amy Donaghey'}})
    assert 'Amy Donaghey' not in out
    assert out == '<div class="truncate">ChatGPT</div>'
    assert n == 1


def test_account_level_names_are_scrubbed_too():
    """``account.name`` / ``account_name`` 与 ``user.name`` 同等处理。"""
    html = '<span>Acme Workspace</span><span>Acme</span>'
    out, n = fs._scrub_owner_identity(
        html, {'user': {}, 'account': {'name': 'Acme Workspace', 'account_name': 'Acme'}})
    assert 'Acme' not in out
    assert n == 2


def test_anonymised_name_is_left_alone():
    """上游已经用通用名渲染时无事可做，且不能把它替换成别的。"""
    html = _page('ChatGPT')
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'ChatGPT'}})
    assert out == html
    assert n == 0


def test_short_names_are_not_touched():
    """长度 < 3 的名字跳过：两三个字符的串太容易是正文的一部分。

    宁可漏擦一个短名，也不能把正文里的普通词替换掉 —— 那会静默破坏页面。
    """
    html = '<p>The AI model is good.</p>'
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'AI'}})
    assert out == html
    assert n == 0


def test_missing_or_malformed_names_do_not_raise():
    """字段缺失 / 非字符串 / 空会话都必须安全返回。"""
    html = '<p>hello</p>'
    for session in ({}, {'user': None}, {'user': {'name': None}},
                    {'user': {'name': 123}}, {'user': {'name': '   '}}):
        out, n = fs._scrub_owner_identity(html, session)
        assert out == html
        assert n == 0


def test_empty_html_is_returned_unchanged():
    assert fs._scrub_owner_identity('', {'user': {'name': 'Laura Evuh'}}) == ('', 0)


def test_scrubbing_preserves_the_bootstrap_contract():
    """擦除不能破坏 client-bootstrap 的定位与模板壳合成。

    ``<script>`` 里的那一份真名**刻意不在这里擦**：它是 bootstrap JSON，由
    ``_rewrite_client_bootstrap`` 的 ``sanitize_session`` 处理，而那条路径是
    fail-closed 的（定位不到 bootstrap 直接 ``FrontendSessionError``），
    不会把未脱敏的 session 下发。标记里那份才归本函数管。
    """
    html = (
        '<html><head>'
        '<script type="application/json" id="client-bootstrap">'
        '{"authStatus":"logged_in","session":{"user":{"name":"Laura Evuh"}}}'
        '</script></head>'
        '<body><button aria-label="Laura Evuh  Pro, open profile menu"></div></body></html>'
    )
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'Laura Evuh'}})
    assert 'aria-label="ChatGPT  Pro' in out
    assert n == 1, "只擦标记里那一处；脚本里那份另有归属"
    # 模板壳合成仍能找到 bootstrap 并替换成占位符
    shell = fs._static_shell(out)
    assert fs._BOOTSTRAP_MARKER in shell
    # build_key 因此只取决于 build，与账号姓名无关
    other = _page('Felix Gifo')
    other = fs._scrub_owner_identity(other, {'user': {'name': 'Felix Gifo'}})[0]
    assert fs._build_key(out) != '' and fs._build_key(other) != ''


def test_inline_scripts_are_never_rewritten():
    """一个叫 Max 的账号不该把内联脚本里的 MaxRetries 一起改掉。

    这是结构性保护而不是靠次数猜：名字只出现在 SSR 标记里，脚本块整段跳过，
    所以「名字撞上代码标识符」从构上不可能发生。
    """
    html = ('<script>var MaxRetries=3;var MaxSize=9;</script>'
            '<button aria-label="Max  Pro, open profile menu"></button>')
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'Max'}})
    assert 'MaxRetries' in out and 'MaxSize' in out, '脚本块必须原样保留'
    assert 'aria-label="ChatGPT  Pro' in out, '标记里那份仍要擦掉'
    assert n == 1


def test_html_escaped_name_is_scrubbed():
    """带撇号的名字在标记里是转义形态，只替换原串等于完全不生效。

    ``O'Connor`` 在 SSR 标记里写作 ``O&#x27;Connor``；只做 ``str.replace('O'Connor', ...)``
    会一个都匹配不上，而这条链路的失败形态是**隐私泄漏**，不是报错。
    """
    html = '<div>O&#x27;Connor</div><button aria-label="O&#x27;Connor  Pro, open profile menu">'
    out, n = fs._scrub_owner_identity(html, {'user': {'name': "O'Connor"}})
    assert "O'Connor" not in out and 'O&#x27;Connor' not in out
    assert n == 2


def test_unicode_escaped_name_is_scrubbed():
    """非 ASCII 名字在标记里可能是 \\uXXXX 形态，原串与转义形态都要擦掉。"""
    html = ('<div data-x="Jos\\u00e9 Alvarez">Jos\\u00e9 Alvarez</div>'
            '<div>José Alvarez</div>')
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'José Alvarez'}})
    assert 'José Alvarez' not in out and 'Jos\\u00e9 Alvarez' not in out
    assert n == 3


def test_implausibly_frequent_name_is_left_alone():
    """出现几十次的串不是显示名，是页面自己的标识符。

    全局替换会把内联脚本改坏（``MaxRetries`` → ``ChatGPTRetries``），交付一张
    坏页面。这条路径选择「不擦」而不是「擦坏」：一个人的显示名不会在一页里
    出现 40 次，而 ``Max``/``May`` 这类短词会。
    """
    html = '<script>var MaxRetries=3;var MaxSize=9;</script>' + 'Max ' * 40
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'Max'}})
    assert out == html, '高频串必须原样保留，否则会把页面改坏'
    assert n == 0


def test_scrub_still_works_below_the_frequency_guard():
    """守卫只挡异常高频，正常的两三处照擦。"""
    html = '<button aria-label="Zoe Park  Pro, open profile menu"></button><div>Zoe Park</div>'
    out, n = fs._scrub_owner_identity(html, {'user': {'name': 'Zoe Park'}})
    assert 'Zoe Park' not in out
    assert n == 2
