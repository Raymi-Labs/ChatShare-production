"""One operator-issued production-runtime invitation, consumed by staging only."""
import fcntl
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse

from .service import BusinessError


STAGING = 'https://site.acceptance.chat.chatshare.tv'
RUNTIME = 'https://mirror.chatshare.tv'
TICKET = re.compile(r'[A-Za-z0-9_-]{43}')
SUBJECT = re.compile(r'[A-Za-z0-9_-]{1,80}')
WY_EMAIL = re.compile(r'wy[^@\s]*@[^@\s]+', re.I)
MAX_OFFER_SEC = 60


def consume_offer(path, uid, now):
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, 'r+b') as file:
        meta = os.fstat(file.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid!=os.geteuid()
                or meta.st_mode & 0o077 or meta.st_nlink!=1):
            return None
        fcntl.flock(file,fcntl.LOCK_EX)
        raw = file.read(1025)
        if len(raw)>1024:
            return None
        try:
            offer = json.loads(raw)
        except (ValueError, UnicodeError):
            return None
        if (not isinstance(offer,dict) or set(offer)!={'subject','ticket','expires_at'}
                or offer['subject']!=uid or type(offer['expires_at']) is not int
                or not 0 < offer['expires_at']-now <= MAX_OFFER_SEC
                or not isinstance(offer['ticket'],str) or not TICKET.fullmatch(offer['ticket'])):
            return None
        # No redelivery if network outcome is unknown. Production still has the hard TTL.
        file.seek(0)
        file.truncate()
        file.flush()
        os.fsync(file.fileno())
        return offer['ticket']


def install(app, cfg, user, clock):
    if not cfg.qa_seat_offer_file:
        return

    def authorized(request):
        if cfg.base_url!=STAGING or request.url.hostname!='site.acceptance.chat.chatshare.tv':
            raise BusinessError('forbidden',403)
        who = user(request)
        if (who['is_admin'] or who['id']!=cfg.qa_seat_subject
                or not WY_EMAIL.fullmatch(who['email'])):
            raise BusinessError('forbidden',403)
        return who

    @app.get('/api/acceptance/runtime-seat/status')
    def seat_status(request: Request):
        authorized(request)
        return {'wy_subject_confirmed': True, 'runtime': RUNTIME, 'single_use': True}

    @app.post('/api/acceptance/runtime-seat/enter')
    def enter(request: Request):
        if request.headers.get('origin')!=STAGING:
            raise BusinessError('forbidden',403)
        who = authorized(request)
        ticket = consume_offer(cfg.qa_seat_offer_file,who['id'],clock())
        if not ticket:
            raise BusinessError('not_found',404)
        return RedirectResponse(RUNTIME+'/enter?'+urlencode({'t':ticket}),303,
                                headers={'Referrer-Policy':'no-referrer','Cache-Control':'no-store'})


def check_handoff():
    path = Path('/run/chatshare-qa/offer.json')
    if (os.environ.get('CHATSHARE_BASE_URL') != STAGING
            or os.environ.get('CHATSHARE_QA_SEAT_OFFER_FILE') != str(path)):
        raise SystemExit('not an enabled acceptance site')
    subject = os.environ.get('CHATSHARE_QA_SEAT_SUBJECT','')
    if not SUBJECT.fullmatch(subject):
        raise SystemExit('invalid QA subject')
    database = Path(os.environ.get('CHATSHARE_DATABASE_PATH','/state/business.sqlite3'))
    with sqlite3.connect(database.absolute().as_uri()+'?mode=ro',uri=True,timeout=1) as db:
        identity = db.execute('SELECT email,is_admin FROM users WHERE id=? AND banned_at IS NULL',(subject,)).fetchone()
    if not identity or identity[1] or not WY_EMAIL.fullmatch(identity[0]):
        raise SystemExit('invalid QA subject')
    meta = path.parent.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid!=os.geteuid() or meta.st_mode&0o077:
        raise SystemExit('unsafe offer directory')
    return path, subject


def stage_from_pipe():
    path, subject = check_handoff()
    ticket = sys.stdin.read(80).strip()
    if not TICKET.fullmatch(ticket):
        raise SystemExit('invalid QA handoff')
    # Replacing an old offer is safe: only one lease can be held at the owner,
    # and a ticket for a prior released/expired lease cannot be redeemed.
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            os.fchmod(file.fileno(),0o600)
            json.dump(dict(subject=subject,ticket=ticket,expires_at=int(time.time())+MAX_OFFER_SEC),file)
            file.flush()
            os.fsync(file.fileno())
            os.replace(tmp,path)
        finally:
            tmp.unlink(missing_ok=True)
    print('acceptance_offer_staged')


if __name__ == '__main__':
    if sys.argv[1:]==['--check']:
        check_handoff()
        print('acceptance_subject_ready')
    elif len(sys.argv)==1:
        stage_from_pipe()
    else:
        raise SystemExit('invalid QA handoff command')
