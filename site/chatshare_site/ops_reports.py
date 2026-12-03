"""Admin-only, read-only report snapshots; no access to the producer's databases."""
import contextlib
import json
import re
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from chatshare_site import asset_hash

DAY = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
PATROL = re.compile(r'(?:CHK|MAN)-patrol-[0-9]{1,10}')
LIMIT = 256 * 1024
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent/'templates'))
TEMPLATES.env.globals['asset_hash'] = asset_hash


def valid_day(value):
    try:
        return bool(DAY.fullmatch(value)) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def snapshot(root, key):
    try:
        path = root/(key+'.json')
        if not path.is_file() or path.is_symlink():
            return None
        with path.open('rb') as f:
            raw = f.read(LIMIT+1)
        if len(raw) > LIMIT:
            return None
        data = json.loads(raw)
        if (not isinstance(data,dict) or data.get('version') != 1
                or not valid_day(data.get('day',''))
                or (key != 'preview' and (data.get('report_id') != key if PATROL.fullmatch(key) else data['day'] != key))
                or not all(isinstance(data.get(k), t) for k,t in
                           [('items',list),('facts',dict),('unknown',list),('evidence',dict),('generated',str)])
                or any(not isinstance(item,dict) or not isinstance(item.get('evidence'),list) for item in data['items'])):
            return None
        return data
    except (ValueError, TypeError, OSError, RecursionError):
        return None


def install(app, settings, user):
    @app.get('/manage/ops-report')
    @app.get('/manage/ops-report/{report_day}')
    def page(request: Request, report_day: str = ''):
        round_key = bool(PATROL.fullmatch(report_day))
        explicit = valid_day(report_day) or round_key
        who = request.state.user
        if not who or not who['is_admin']:
            # Reconstruct only the fixed internal destination, never an arbitrary next URL.
            path = '/manage/ops-report' + ('/'+report_day if explicit else '')
            return RedirectResponse('/login?'+urlencode({'next':path,'admin':'1'}),303)
        user(request, True)
        root = Path(settings.ops_report_dir) if settings.ops_report_dir else None
        days = []
        if root is not None:
            with contextlib.suppress(OSError):
                days = sorted((p.stem for p in root.iterdir()
                               if p.suffix=='.json' and valid_day(p.stem)), reverse=True)[:30]
        key = report_day or (days[0] if days else 'preview')
        data = snapshot(root,key) if root is not None and (not report_day or explicit) else None
        return TEMPLATES.TemplateResponse(request, 'ops-report.html',
            {'report':data,'days':days,'preview':key=='preview' and not report_day,
             'missing_day':bool(report_day),'patrol':round_key}, status_code=404 if report_day and data is None else 200,
             headers={'Cache-Control':'no-store'})
