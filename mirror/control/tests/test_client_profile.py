"""客户端档案：一个号一台固定机器。

interview 的结论（docs/V3-IDENTITY.md）：时区锚点是出口 IP 的地理，界面语言
zh-CN，非 VM 号按账号 id 从模板池确定性分配，槽位号用 VM 导出的真实值，档案
不漂移。这一份只测档案本身的生成与自洽，不测网络。
"""
from __future__ import annotations

import json

import pytest

from mirror_control import identity


def test_同一个号永远同一条档案():
    first = identity.virtual_profile("acc-1", "Asia/Tokyo")
    second = identity.virtual_profile("acc-1", "Asia/Tokyo")
    assert first == second
    assert first.device_id == second.device_id


def test_模板在号与号之间会有差异():
    seen = {identity.virtual_profile(f"acc-{i}", "Asia/Tokyo").fingerprint
            for i in range(30)}
    assert len(seen) > 1, "所有号被分到同一条档案，号与号之间可以互相关联"


def test_每条模板都自洽():
    """UA 的 Chrome 大版本 == impersonate 目标。

    这条是档案池存在的理由：UA 说 145、TLS 说 150，是真实浏览器不会产生的组合。
    """
    for index in range(40):
        profile = identity.virtual_profile(f"acc-{index}", "UTC")
        profile.validate()
        major = profile.fingerprint.removeprefix("chrome")
        assert f"Chrome/{major}." in profile.user_agent
        assert profile.locale == identity.LOCALE
        assert profile.app_name == "chatgpt.com"


def test_槽位档案用导出的真实值():
    export = {
        "user_agent": ("Mozilla/5.0 (X11; Linux x86_64; rv:156.0) "
                       "Gecko/20100101 Firefox/156.0"),
        "screen": {"width": 1366, "height": 768},
        "viewport": {"width": 1366, "height": 657},
        "pixel_ratio": 1.0,
        "hardware_concurrency": 2,
        "platform": "Linux x86_64",
        "dark_mode": False,
        "device_id": "device-from-vm",
    }
    profile = identity.slot_profile("acc-1", "Asia/Tokyo", export)
    assert profile.user_agent.startswith("Mozilla/5.0 (X11; Linux")
    assert profile.fingerprint == "firefox147"
    assert profile.device_id == "device-from-vm"
    assert (profile.screen_width, profile.viewport_height) == (1366, 657)
    assert profile.timezone == "Asia/Tokyo"
    assert profile.locale == "zh-CN"


def test_槽位档案缺几何值时有兜底但_UA_不猜():
    profile = identity.slot_profile(
        "acc-1", "UTC", {"user_agent": "Mozilla/5.0 rv:144.0 Firefox/144.0"})
    assert profile.fingerprint == "firefox144"
    assert profile.screen_width == 1366
    with pytest.raises(ValueError):
        identity.slot_profile("acc-1", "UTC", {})


def test_时区不合法就拒绝():
    with pytest.raises(ValueError):
        identity.virtual_profile("acc-1", "Nowhere/Nope")


def test_档案可以存取():
    profile = identity.virtual_profile("acc-1", "Asia/Tokyo")
    row = {"client_profile": profile.as_json()}
    assert identity.from_row(row) == profile
    assert identity.from_row({"client_profile": ""}) is None
    assert identity.from_row({"client_profile": "not json"}) is None
    assert identity.from_row({"client_profile": json.dumps({"x": 1})}) is None


def test_设备号没有现成值时是确定性的():
    one = identity.deterministic_device_id("acc-1")
    assert one == identity.deterministic_device_id("acc-1")
    assert one != identity.deterministic_device_id("acc-2")
