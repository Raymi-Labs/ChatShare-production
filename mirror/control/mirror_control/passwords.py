import hashlib
import hmac
import secrets

ITERATIONS = 100_000

DUMMY_HASH = ("pbkdf2_sha256$100000$"
              "00000000000000000000000000000000$"
              "0000000000000000000000000000000000000000000000000000000000000000")

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"

def check_password(password: str, stored: str) -> bool:
    """密码对不对。格式不认识时返回 False 而不是抛错。

    不抛错是因为这条路径上的输入可能是任何东西（迁移过来的旧格式、
    被改坏的行），而「登录失败」是比「500」好的失败方式。
    """
    try:
        algorithm, iterations, salt_hex, want = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                  bytes.fromhex(salt_hex), int(iterations))
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(got.hex(), want)
