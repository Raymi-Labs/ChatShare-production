"""画像的规则层测试：自洽、不漂移、一号一份、出网白名单。

不需要上游，也不需要网络——画像的每条约束都能在本地证伪。
"""
import asyncio
import hashlib
import json

import pytest

from chatshare.errors import NotFound
from chatshare.upstream import fingerprint as fp_mod

# 生成多少个账号来抽查自洽性。39 是生产账号量级，300 用来暴露池子撞衫。
SAMPLE = 300


def _generate_many(count=SAMPLE):
    return [fp_mod.generate(f"a_{i:019d}") for i in range(count)]


def _ensure(db, account):
    return asyncio.run(db.run_write(lambda conn: fp_mod.ensure(conn, account)))


def _clear_fingerprint(db, account):
    with db.write() as conn:
        conn.execute("UPDATE accounts SET fingerprint='{}' WHERE account_id=?", (account,))


def _store_fingerprint(db, account, value):
    with db.write() as conn:
        conn.execute("UPDATE accounts SET fingerprint=? WHERE account_id=?",
                     (json.dumps(value), account))


def _stored_fingerprint(db, account):
    with db.read() as conn:
        row = conn.execute("SELECT fingerprint FROM accounts WHERE account_id=?",
                           (account,)).fetchone()
    return json.loads(row[0]) if row else None


# ---------------------------------------------------------------------------
# 生成与自洽
# ---------------------------------------------------------------------------

def test_生成的画像覆盖全部必需字段():
    required = {
        "user-agent", "impersonate", "oai-device-id", "oai-session-id", "nav_platform",
        "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
        "sec-ch-ua-platform-version", "sec-ch-ua-arch", "sec-ch-ua-bitness",
        "sec-ch-ua-full-version", "sec-ch-ua-full-version-list", "sec-ch-ua-form-factors",
        "screen", "viewport", "pixel_ratio", "hardware_concurrency", "device_memory",
        "languages", "fonts", "font_list_hash", "canvas_hash", "audio", "webgl",
    }
    fp = fp_mod.generate("a_0000000000000000001")
    assert required <= set(fp)
    # 环境层要有实体值，不能是空壳
    assert fp["screen"]["width"] > 0 and fp["screen"]["color_depth"] in (24, 30)
    assert fp["viewport"]["page_height"] > 0
    assert fp["fonts"] and fp["languages"]
    assert fp["audio"]["base_value"]


def test_三百个账号的画像全部自洽():
    for fp in _generate_many():
        fp_mod.assert_consistent(fp)  # 不通过就抛


def test_同一账号生成结果永远一样():
    """画像由 account_id 派生，同一账号反复生成必须一模一样（取证可复现）。"""
    assert fp_mod.generate("a_0000000000000000042") == fp_mod.generate("a_0000000000000000042")


def test_UA主版本与impersonate对齐():
    """连接层（TLS/HTTP2）与请求头层说同一件事，否则就是自报家门。"""
    for fp in _generate_many():
        major = int(fp["user-agent"].split("Chrome/")[1].split(".")[0])
        assert fp["impersonate"] == f"chrome{major}"
        assert f'"{major}"' in fp["sec-ch-ua"]


def test_nav_platform从sec_ch_ua_platform反推():
    for fp in _generate_many():
        expected = {"windows": "Win32", "macos": "MacIntel"}[fp["os"]]
        assert fp["nav_platform"] == expected


def test_字体表与系统同源():
    """Windows 号不能出现 DejaVu 这种 Linux 字体，macOS 号不能出现 Segoe UI。"""
    for fp in _generate_many():
        for font in fp["fonts"]:
            assert font in fp_mod._FONTS_BY_OS[fp["os"]]
        assert hashlib.sha256("|".join(fp["fonts"]).encode()).hexdigest()[:32] == fp["font_list_hash"]


def test_设备组合成套_不是字段独立随机():
    """真实机器有搭配规律：小核配小内存，大核配大内存，高分屏配独显。"""
    for fp in _generate_many():
        cores, memory = fp["hardware_concurrency"], fp["device_memory"]
        assert (cores <= 4) == (memory == 4)
        if fp["screen"]["width"] >= 3840:
            assert cores >= 16
            assert fp["webgl"]["renderer"].startswith("ANGLE (NVIDIA")


def test_架构与显卡同源():
    """Apple 芯片报 arm，Intel 集显报 x86——同一台机器不会各说各话。"""
    for fp in _generate_many():
        assert (fp["sec-ch-ua-arch"] == '"arm"') == fp["webgl"]["vendor"].startswith("Apple")


def test_一号一份_画像不重样():
    fps = _generate_many(40)
    identity = {(fp["oai-device-id"], fp["canvas_hash"], fp["font_list_hash"]) for fp in fps}
    assert len(identity) == len(fps)
    # 连接层也要散得开：旧系统 39 个号里 15 个共用 chrome120
    assert len({fp["impersonate"] for fp in fps}) >= 3


# ---------------------------------------------------------------------------
# 自检能认出不自洽
# ---------------------------------------------------------------------------

def _other_os(fp):
    return "macos" if fp["os"] == "windows" else "windows"


def _flip_arch(fp):
    fp["sec-ch-ua-arch"] = '"x86"' if fp["sec-ch-ua-arch"] == '"arm"' else '"arm"'


@pytest.mark.parametrize("mutate, hint", [
    (lambda fp: fp.update({"os": _other_os(fp)}), "sec-ch-ua-platform"),
    (lambda fp: fp.update({"nav_platform": "Linux x86_64"}), "nav_platform"),
    (lambda fp: fp.update({"impersonate": "chrome99"}), "主版本"),
    (lambda fp: fp.update({"user-agent": fp["user-agent"].replace("Windows NT 10.0", "X11")
                           .replace("Macintosh", "X11")}), "UA"),
    (lambda fp: fp.update({"fonts": list(fp_mod._FONTS_BY_OS[_other_os(fp)])}), "字体"),
    (lambda fp: fp.update({"pixel_ratio": 1.5 if fp["os"] == "macos" else 3.0}), "pixel_ratio"),
    (lambda fp: fp["audio"].update({"base_value": 12.345}), "音频"),
    (lambda fp: fp["viewport"].update({"page_height": fp["screen"]["height"] + 10}), "可视区高度"),
    (lambda fp: fp["screen"].update({"avail_height": fp["screen"]["height"] + 1}), "可用屏幕区域"),
    (lambda fp: fp.update({"device_memory": 16}), "device_memory"),
    (lambda fp: fp["webgl"].update({"vendor": "Mesa"}), "vendor"),
    (lambda fp: _flip_arch(fp), "对不上"),
    (lambda fp: fp.__delitem__("canvas_hash"), "缺字段"),
    (lambda fp: fp.update({"oai-session-id": fp["oai-device-id"]}), "同一个值"),
])
def test_自检能认出不自洽的画像(mutate, hint):
    fp = fp_mod.generate("a_0000000000000000009")
    mutate(fp)
    with pytest.raises(fp_mod.Inconsistent) as exc:
        fp_mod.assert_consistent(fp)
    assert hint in str(exc.value)


def test_自检不管单个字段取值本身():
    """自检只查字段之间的推导关系；取值合不合理由池子负责，别指望它兜住一切。"""
    fp = fp_mod.generate("a_0000000000000000010")
    fp["user-agent"] = fp["user-agent"].replace("Safari/537.36", "Safari/537.36 Edg/1.0")
    fp_mod.assert_consistent(fp)  # Edg 后缀不改变主版本对齐，不该报错


# ---------------------------------------------------------------------------
# 出网白名单
# ---------------------------------------------------------------------------

def test_只有白名单字段能变成请求头():
    fp = fp_mod.generate("a_0000000000000000011")
    headers = fp_mod.header_fields(fp)
    assert "user-agent" in headers and "sec-ch-ua" in headers and "oai-device-id" in headers
    # 画像字段一个都不能漏出去
    for leaked in ("screen", "viewport", "fonts", "canvas_hash", "audio", "webgl",
                   "hardware_concurrency", "device_memory", "pixel_ratio", "languages",
                   "os", "font_list_hash", "impersonate"):
        assert leaked not in headers
    assert all(isinstance(value, str) for value in headers.values())


def test_白名单字段类型不对就报错():
    """画像字段是 dict/int，塞进请求头会发出「格式合法但语义错误」的头。"""
    fp = fp_mod.generate("a_0000000000000000012")
    fp["user-agent"] = 12345
    with pytest.raises(TypeError, match="user-agent"):
        fp_mod.header_fields(fp)


# ---------------------------------------------------------------------------
# ensure：不漂移
# ---------------------------------------------------------------------------

def test_没有画像就生成一份完整的并落库(db, seed):
    account = seed()
    _clear_fingerprint(db, account)
    fp = _ensure(db, account)
    fp_mod.assert_consistent(fp)
    assert _stored_fingerprint(db, account) == fp


def test_已有画像原样返回_不补字段(db, seed):
    """老号只缺字段（旧系统有 16 个这样的号）。补写等于给它换设备身份，更危险。"""
    account = seed()
    legacy = {"user-agent": "Mozilla/5.0 ... Chrome/119.0.0.0 Safari/537.36",
              "impersonate": "chrome119"}
    _store_fingerprint(db, account, legacy)
    assert _ensure(db, account) == legacy
    assert _stored_fingerprint(db, account) == legacy


def test_重复调用拿到同一份_不漂移(db, seed):
    account = seed()
    _clear_fingerprint(db, account)
    first = _ensure(db, account)
    assert _ensure(db, account) == first
    assert _stored_fingerprint(db, account) == first


def test_账号不存在就报错(db, seed):
    with pytest.raises(NotFound):
        _ensure(db, "a_0000000000000000000")
