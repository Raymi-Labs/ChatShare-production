"""在服务器上生成 v2 的 .env。

跑在业务机上，读两处**现有**配置，不新申请任何东西：
  1. `/opt/chat-mirror/.env` —— 域名与 SMTP
  2. 生产库 `meta` 表的 `payment:settings:v1` —— 易支付凭据

**密钥值全程不离开这台机器。** 脚本只往 /root/v2-migration/v2.env 写，
终端上只打印新生成的管理口令（那个用户要抄走）。
"""
import hashlib
import json
import pathlib
import secrets
import sqlite3
import string

SNAPSHOT = "/opt/chat-mirror/data/v2-snapshot.db"
OLD_ENV = "/opt/chat-mirror/.env"
OUT = pathlib.Path("/root/v2-migration/v2.env")


def read_env(path):
    values = {}
    for line in pathlib.Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def read_payment_settings():
    conn = sqlite3.connect(SNAPSHOT)
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", ("payment:settings:v1",)).fetchone()
    conn.close()
    if row is None:
        raise SystemExit("生产库里没有 payment:settings:v1 —— 支付配置不在库里")
    return json.loads(row[0])["values"]


def main():
    old = read_env(OLD_ENV)
    pay = read_payment_settings()

    admin_user = "operator"
    alphabet = string.ascii_letters + string.digits + "-_"
    admin_password = "".join(secrets.choice(alphabet) for _ in range(36))
    # v2 存摘要不存明文，算法与 `chatshare/ids.digest` 一致：
    # sha256(salt + 值)，salt = "admin-password:" + 账号名
    admin_hash = hashlib.sha256(
        f"admin-password:{admin_user}{admin_password}".encode()).hexdigest()

    lines = [
        "# ChatShare v2 环境配置。",
        "# **由旧系统现有配置映射而来**，不是新申请的东西。生成于 2026-09-30。",
        "# 密钥类值只在这台机器上出现过，没有经过任何其他机器。",
        "",
        "# --- 站点与域名（沿用线上现有域名）---",
        f"SITE_ORIGIN={old['CHAT_WEBSITE_ORIGIN']}",
        f"CHAT_PLUS_ORIGIN={old['CHAT_PLUS_ORIGIN']}",
        f"CHAT_PRO_ORIGIN={old['CHAT_PRO_ORIGIN']}",
        f"CHAT_FREE_ORIGIN={old['CHAT_FREE_ORIGIN']}",
        "",
        "# --- 支付（易支付）---",
        "# 旧系统把这几项存在数据库里、由管理后台维护；v2 放在环境变量里。",
        "# 要换商户号或密钥，改这里再重启（v2 没有做后台改配置的界面）。",
        f"EPAY_URL={pay['epay_url']}",
        f"EPAY_PID={pay['epay_pid']}",
        f"EPAY_KEY={pay['epay_key']}",
        f"PAY_CHANNEL={pay['epay_methods'][0]}",
        "",
        "# --- 邮件（沿用线上现有的 163 邮箱）---",
        f"SMTP_HOST={old['SMTP_HOST']}",
        f"SMTP_PORT={old['SMTP_PORT']}",
        f"SMTP_USER={old['SMTP_USER']}",
        f"SMTP_PASSWORD={old['SMTP_PASSWORD']}",
        f"SMTP_FROM={old['SMTP_FROM']}",
        f"SMTP_SSL={old['SMTP_SSL']}",
        "",
        "# --- 管理后台 ---",
        "# **新口令。** 旧口令（凭据总表第 4 节那个）已在多处出现过，那份表自己也建议换。",
        f"ADMIN_USER={admin_user}",
        f"ADMIN_PASSWORD_HASH={admin_hash}",
        "",
        "# --- 后台任务 ---",
        "# 只有主站进程该开；聊天域设 0，否则每一轮任务会执行两次。",
        "RUN_SCHEDULER=1",
        "",
    ]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines))
    OUT.chmod(0o600)

    print(f"已写入 {OUT}（权限 600）")
    print()
    print("=" * 64)
    print("新的管理后台口令 —— 只显示这一次，我没有保存：")
    print(f"  账号名  {admin_user}")
    print(f"  口令    {admin_password}")
    print("=" * 64)
    print()
    print("支付凭据来源核对（只报长度，不打印值）：")
    print(f"  epay_url   {pay['epay_url']}")
    print(f"  epay_pid   {pay['epay_pid']}")
    print(f"  epay_key   长度 {len(pay['epay_key'])}")
    print(f"  支付方式   {pay['epay_methods']}")


if __name__ == "__main__":
    main()
