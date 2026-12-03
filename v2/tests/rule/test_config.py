"""配置的读取口径。

一条规矩值得单独测：**设了但为空的按没设处理。**

运维在 `.env` 里留一行 `COOLDOWN_429=`（想给自己留个位置提醒要填）是很自然的
写法。`os.getenv` 对「设了但为空」返回空串，于是 `int("")` 会在**导入时**直接崩，
报错是「invalid literal for int() with base 10: ''」——没人看得出是那一行引起的，
而且整个应用起不来。空值当成没设，默认值就生效，这和运维的直觉一致。
"""
from __future__ import annotations

import pytest

from chatshare import config


@pytest.fixture
def env(monkeypatch):
    def _set(name: str, value: str | None) -> None:
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    return _set


def test_空值的整数配置走默认值(env):
    env("COOLDOWN_429", "")
    assert config.load().cooldown_429 == 900


def test_空值的布尔配置走默认值(env):
    """不这样处理的话，`SMTP_SSL=` 会把默认的 True 悄悄变成 False——
    那是「以为开了加密其实没开」，而且没有任何提示。"""
    env("SMTP_SSL", "")
    assert config.load().smtp_ssl is True


def test_空值的字符串配置走默认值(env):
    env("SITE_ORIGIN", "")
    assert config.load().site_origin == "https://chatshare.tv"


def test_配置了就用配置的(env):
    env("COOLDOWN_429", "60")
    assert config.load().cooldown_429 == 60


def test_只有空白的也算没设(env):
    env("COOLDOWN_429", "   ")
    assert config.load().cooldown_429 == 900


def test_没有默认值的项空着就是空(env):
    """`CHAT_PLUS_ORIGIN` 空着不能编一个出来——聊天域没配是一个要被人看见的事实，
    不是可以用默认值糊过去的东西（`entry.chat_origin` 会据此明确报错）。"""
    env("CHAT_PLUS_ORIGIN", "")
    assert config.load().chat_origins.get("plus") == ""


def test_后台任务默认不开(env):
    """生产上只有主站那一个进程该开（`docker-compose.yml` 里 site=1、chat=0）。
    默认值是 0 是安全的一侧：忘记配顶多是不跑，配反了会重复执行每一轮任务。"""
    env("RUN_SCHEDULER", None)
    assert config.load().run_scheduler is False
