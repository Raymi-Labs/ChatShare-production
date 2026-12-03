"""Startup diagnostics must never print operator credentials."""
import os
import subprocess
import sys
from pathlib import Path


def test_startup_logs_omit_auth_and_proxy_credentials():
    env = dict(os.environ, PROXY_URL='socks5h://fixture-user:fixture-proxy-secret@proxy.example.test:1080',
               EXPORT_PROXY_URL='http://fixture-user:fixture-export-secret@proxy.example.test:8080',
               AUTHORIZATION='fixture-authorization-secret', AUTH_KEY='fixture-auth-key-secret')
    result = subprocess.run(
        [sys.executable, '-c',
         'from unittest.mock import patch\n'
         'with patch("dotenv.load_dotenv"):\n'
         '    import utils.configs\n'],
        cwd=Path(__file__).resolve().parents[1], env=env,
        capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, 'configuration import failed (output withheld)'
    output = result.stdout + result.stderr
    leaked = any(secret in output for secret in (
        'fixture-proxy-secret', 'fixture-export-secret',
        'fixture-authorization-secret', 'fixture-auth-key-secret'))
    assert not leaked, 'startup diagnostics exposed fixture credentials (output withheld)'


def _startup_output(extra_env):
    """用夹具环境导入 configs，返回它打印出来的启动日志。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith('SMTP_')}
    env.update(extra_env)
    result = subprocess.run(
        [sys.executable, '-c',
         'from unittest.mock import patch\n'
         'with patch("dotenv.load_dotenv"):\n'
         '    import utils.configs\n'],
        cwd=Path(__file__).resolve().parents[1], env=env,
        capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, 'configuration import failed (output withheld)'
    return result.stdout + result.stderr


def test_startup_log_says_when_mail_cannot_be_sent():
    """SMTP 未配置必须在启动日志里明说，不能静默。

    静默的代价是两条链路一起失效：注册邮箱验证、以及**找回密码** —— 后者是账号
    进不去时唯一的自助通道。实测生产上一个 SMTP 变量都没配，而日志里查不到任何
    迹象，只能靠用户报「收不到信」才发现。
    """
    output = _startup_output({})
    assert 'SMTP:' in output, '启动日志里必须有 SMTP 这一行'
    assert '未配置' in output and '不会发出' in output, (
        '未配置时必须说清楚邮件发不出去，而不是留一行空白')


def test_startup_log_reports_smtp_without_leaking_its_credentials():
    """已配置时报主机与端口就够；SMTP_PASSWORD 绝不能进日志。"""
    output = _startup_output({
        'SMTP_HOST': 'smtp.example.test',
        'SMTP_PORT': '465',
        'SMTP_USER': 'fixture-smtp-user',
        'SMTP_PASSWORD': 'fixture-smtp-secret',
        'SMTP_FROM': 'noreply@example.test',
    })
    assert 'smtp.example.test:465' in output, '至少要知道信是从哪台机器发的'
    assert 'fixture-smtp-secret' not in output, '启动日志泄漏了 SMTP 密码'
