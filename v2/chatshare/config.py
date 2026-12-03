"""配置。

单一来源。所有配置项在这里声明默认值并集中读取，
其他模块只 `from chatshare import config`，不再自己读环境变量。
"""
import os
import secrets
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    """读一个字符串配置。**设了但为空的，按没设处理。**

    `.env` 里留一行 `COOLDOWN_429=`（想留个位置提醒自己填）是很自然的写法，
    而 `os.getenv` 对「设了但为空」返回空串——那样 `int("")` 会在**导入时**
    直接崩，报错还是「invalid literal for int()」，没人看得出是那一行引起的。
    空值当成没设，默认值就生效，与运维的直觉一致。
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip()


def _flag(name: str, default: bool) -> bool:
    """读一个布尔配置。空值同样按没设处理——否则 `SMTP_SSL=` 会把默认的 True
    悄悄变成 False，而那是「以为开了加密其实没开」。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # --- 基础 ---
    data_dir: Path
    site_origin: str                 # 主站，例如 https://chatshare.tv
    chat_origins: dict               # {'plus': 'https://plus...', 'pro': ..., 'free': ...}
    file_host: str                   # 文件 CDN 主机
    upstream_base: str               # https://chatgpt.com
    session_days: int                # 登录态滑动有效期
    days_before_free: float          # 两次试用间隔

    # --- 闸口 ---
    cooldown_429: int                # 429 后的冷却秒数
    cooldown_fault: int              # 故障复查间隔
    probe_idle_hours: int            # 多久没有成功生成就补一次探活
    busy_upgrade_minutes: int        # 繁忙升级为故障（用户发不出消息）
    busy_upgrade_hours: int          # 繁忙升级为故障（其他）

    # --- 访问保护（对齐 v1 的 antiban，见 docs/ALGORITHM_ANTIBAN.md）---
    #
    # 这三条是「不要在一辆车上连续踩油门」。缺了它们，一个号会被连打，
    # 而 Cloudflare 的反应是**越来越多地回人机挑战**——实测：同一个号从 5/5 正常
    # 恶化到 7/8 挑战，只用了十几分钟。
    account_min_interval: int        # 出口不健康时，这个号多久之内不再接新请求
    account_pace_all: bool           # 无条件限速（v1 的语义；默认关，见 gate._on_success）
    account_interval_jitter: float   # 上面那个间隔的随机浮动比例（0.3 = ±30%）
    challenge_cooldown: int          # 人机挑战之后的冷却；挑战通常是 IP 问题，要够长
    egress_probe_seconds: int        # 出口活性探测的间隔
    egress_recover_seconds: int      # 探测连续成功多久才把出口放回健康

    # --- 号池 ---
    max_accounts_per_egress: int
    max_trials_per_account: int
    retention_days: int              # 保留期统一 3 天
    trial_credits: int
    trial_credit_days: int

    # --- 支付 ---
    epay_url: str
    epay_pid: str
    epay_key: str
    pay_channel: str                 # alipay
    order_pending_seconds: int

    # --- 邮件 ---
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_from: str
    smtp_ssl: bool

    # --- 管理后台 ---
    # 只有一份账号密码（用户 2026-09-30 的原话：「只做一个就可以，一份账号密码就足够了」）。
    # 口令存摘要不存明文——`ids.digest(password, salt=f"admin-password:{user}")`。
    admin_user: str
    admin_password_hash: str
    admin_session_secret: str           # 签管理会话 cookie；不配则用进程内随机值

    # --- 调度 ---
    # 后台任务只在**一个**进程里跑。生产上主站和聊天域是两个进程，
    # 两边都跑会让每轮任务执行两次（重复换号、重复补时的来源）。
    run_scheduler: bool

    # --- 日志 ---
    log_dir: Path
    log_retain_days: int
    log_daily_budget_mb: int

    @property
    def db_path(self) -> Path:
        return self.data_dir / "chatshare.db"


def load() -> Settings:
    data_dir = Path(_env("CHATSHARE_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")))
    origins = {"plus": _env("CHAT_PLUS_ORIGIN"), "pro": _env("CHAT_PRO_ORIGIN")}
    if free := _env("CHAT_FREE_ORIGIN"):
        origins["free"] = free
    return Settings(
        data_dir=data_dir,
        site_origin=_env("SITE_ORIGIN", "https://chatshare.tv"),
        chat_origins=origins,
        file_host=_env("FILE_HOST"),
        upstream_base=_env("CHATGPT_BASE_URL", "https://chatgpt.com"),
        session_days=int(_env("SESSION_DAYS", "30")),
        days_before_free=float(_env("DAYS_BEFORE_FREE", "30")),
        cooldown_429=int(_env("COOLDOWN_429", "900")),
        cooldown_fault=int(_env("COOLDOWN_FAULT", str(6 * 3600))),
        probe_idle_hours=int(_env("PROBE_IDLE_HOURS", "6")),
        busy_upgrade_minutes=int(_env("BUSY_UPGRADE_MINUTES", "30")),
        busy_upgrade_hours=int(_env("BUSY_UPGRADE_HOURS", "24")),
        account_min_interval=int(_env("ACCOUNT_MIN_INTERVAL_SECONDS", "60")),
        account_pace_all=_env("ACCOUNT_PACE_ALL", "").lower() in ("1", "true", "yes"),
        account_interval_jitter=float(_env("ACCOUNT_INTERVAL_JITTER", "0.3")),
        challenge_cooldown=int(_env("CHALLENGE_COOLDOWN", str(3600))),
        egress_probe_seconds=int(_env("EGRESS_PROBE_SECONDS", "60")),
        egress_recover_seconds=int(_env("EGRESS_RECOVER_SECONDS", "300")),
        max_accounts_per_egress=int(_env("MAX_ACCOUNTS_PER_EGRESS", "3")),
        max_trials_per_account=int(_env("MAX_TRIALS_PER_ACCOUNT", "10")),
        retention_days=int(_env("RETENTION_DAYS", "3")),
        trial_credits=int(_env("TRIAL_CREDITS", "10")),
        trial_credit_days=int(_env("TRIAL_CREDIT_DAYS", "7")),
        epay_url=_env("EPAY_URL"),
        epay_pid=_env("EPAY_PID"),
        epay_key=_env("EPAY_KEY"),
        pay_channel=_env("PAY_CHANNEL", "alipay"),
        order_pending_seconds=int(_env("ORDER_PENDING_SECONDS", "900")),
        smtp_host=_env("SMTP_HOST"),
        smtp_port=int(_env("SMTP_PORT", "465")),
        smtp_user=_env("SMTP_USER"),
        smtp_password=_env("SMTP_PASSWORD"),
        smtp_from=_env("SMTP_FROM") or _env("SMTP_USER"),
        smtp_ssl=_flag("SMTP_SSL", True),
        admin_user=_env("ADMIN_USER"),
        admin_password_hash=_env("ADMIN_PASSWORD_HASH"),
        # 不配就用进程内随机值：管理会话在重启后失效。管理后台不是用户入口，
        # 重启频率低，而多配一个必填密钥只会让人想塞一个默认值进去。
        admin_session_secret=_env("ADMIN_SESSION_SECRET") or secrets.token_hex(32),
        run_scheduler=_flag("RUN_SCHEDULER", False),
        log_dir=Path(_env("LOG_DIR", str(data_dir / "logs"))),
        log_retain_days=int(_env("LOG_RETAIN_DAYS", "7")),
        log_daily_budget_mb=int(_env("LOG_DAILY_BUDGET_MB", "200")),
    )


settings = load()
