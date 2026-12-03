import hashlib
import hmac
import re
import secrets

EMAIL=re.compile(r'^[^\s@]{1,64}@[^\s@.]+(?:\.[^\s@.]+)+$')
def email(value):
    value=str(value).strip().lower()
    if len(value)>254 or not EMAIL.fullmatch(value):raise ValueError('invalid_email')
    return value

def digest(value):return hashlib.sha256(value.encode()).hexdigest()
def challenge_hash(secret,email,purpose,code):return hmac.new(secret.encode(),f'{email}\0{purpose}\0{code}'.encode(),hashlib.sha256).hexdigest()
def password_hash(password):
    if not isinstance(password,str) or not 8<=len(password)<=256:raise ValueError('invalid_password')
    salt=secrets.token_bytes(16)
    value=hashlib.scrypt(password.encode(),salt=salt,n=16384,r=8,p=1).hex()
    return 'scrypt$'+salt.hex()+'$'+value

def password_matches(password,stored):
    try:
        if stored.startswith('pbkdf2_sha256$'):
            _,iterations,salt,expected=stored.split('$');iterations=int(iterations)
            if not 100000<=iterations<=2000000 or not isinstance(password,str) or len(password)>256:return False
            actual=hashlib.pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),iterations).hex()
            return hmac.compare_digest(actual,expected)
        _,salt,expected=stored.split('$')
        if not isinstance(password,str) or len(password)>256:return False
        actual=hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1).hex()
        return hmac.compare_digest(actual,expected)
    except (ValueError,TypeError):return False
