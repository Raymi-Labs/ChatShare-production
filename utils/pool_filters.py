"""Pure inventory facets: one snapshot, OR within a dimension, AND between them."""
DIMENSIONS = ('plan', 'purpose', 'vehicle', 'health', 'admission', 'occupancy', 'research_quota')
LABELS = {
    'research_quota': {'available':'有余量', 'exhausted':'已用尽', 'unknown':'未测量', 'stale':'待同步'},
    'plan': {'plus': 'Plus', 'pro': 'Pro', 'prolite': 'Pro Lite', 'free': 'Free', 'unknown': '未核实'},
    'purpose': {'paid': '正式运营', 'benefits': '福利体验', 'free': 'Free公益', 'unknown': '未核实'},
    'vehicle': {'idle': '未组车', '1': '独享', '3': '3人拼车', '5': '5人拼车', 'na': '不适用', 'unknown': '车型待核实'},
    'health': {'healthy': '健康', 'unverified': '待检测／待确认'},
    'admission': {'ready': '可分配', 'blocked': '暂不能分配', 'paused': '手动暂停', 'disabled': '已停用'},
    'occupancy': {'empty': '无占用', 'occupied': '有用户', 'vacant': '有空位', 'nearly': '仅剩1席', 'full': '已满'},
}


def values(params, name):
    raw = params.getlist(name) if hasattr(params, 'getlist') else [params.get(name, '')]
    return list(dict.fromkeys(v for part in raw for v in str(part).split(',') if v))


def normalize(params):
    query = {name: ','.join(values(params, name)) for name in DIMENSIONS}
    for name in ('q', 'search_in', 'state', 'claims', 'group', 'tag', 'bound', 'enabled', 'circuit', 'backoff',
                 'mount_min', 'mount_max', 'sort', 'dir', 'view', 'batch'):
        query[name] = str(params.get(name, '')).strip()[:200]
    if query['state'] == 'archived':
        query['admission'] = ''
    if query['mount_min'] or query['mount_max']:
        if not set(values(query, 'purpose')) or not set(values(query, 'purpose')) <= {'benefits', 'free'}:
            raise ValueError('挂载人数范围请选择福利或Free用途')
        try:
            low = int(query['mount_min'] or 0)
            high = int(query['mount_max']) if query['mount_max'] else None
        except ValueError:
            raise ValueError('挂载人数范围必须为整数') from None
        if low < 0 or (high is not None and high < low):
            raise ValueError('挂载人数范围不能为负数或下限大于上限')
    return query


def row_values(row, dimension):
    if dimension == 'research_quota':
        return [row.get('research_quota', 'unknown')]
    if dimension == 'plan':
        return [row['tier']]
    if dimension == 'purpose':
        return [row['pool_purpose']]
    if dimension == 'vehicle':
        return [row['vehicle']]
    if dimension == 'health':
        if row['health'] == 'healthy':
            return ['healthy']
        return [e['key'] for e in row['health_reasons']] or ['unverified']
    if dimension == 'admission':
        return [row['admission']]
    result = ['occupied' if row['used'] or row['mounts'] else 'empty']
    if row['vehicle'] not in ('idle', 'na', 'unknown'):
        vacant = row['physical_vacant']
        result += (['vacant'] if vacant > 0 else ['full'])
        if vacant == 1:
            result.append('nearly')
    # An executing request counts as occupancy but not an invented user mount.
    if row['trials'] or row['protection']['in_flight'] or row['protection']['research']:
        result = [v for v in result if v != 'empty']
    return result


def matches(row, query, ignore=None):
    if row['archived'] != (query['state'] == 'archived'):
        return False
    for dimension in DIMENSIONS:
        selected = values(query, dimension)
        if dimension != ignore and selected and not set(selected).intersection(row_values(row, dimension)):
            return False
    legacy = {'failed': row['health'] != 'healthy', 'idle': row['vehicle'] == 'idle',
              'full': 'full' in row_values(row, 'occupancy'), 'vacant': row['vacant'] > 0,
              'nearly': row['vacant'] == 1, 'paused': row['paused']}
    if query['state'] in legacy and not legacy[query['state']]:
        return False
    if query['batch'] and query['batch'] not in row.get('import_batches', []):
        return False
    search = query['q'].lower()
    if search:
        fields = {'account': [row['email'], row['id'], row['nickname']], 'note': [row['note']],
                  'user': [s['email'] for s in row['seats'] + row['trials'] + row.get('mount_users', [])]}
        text = fields.get(query['search_in'], sum(fields.values(), []))
        if search not in ' '.join(text).lower():
            return False
    if query['claims'] and not set(values(query, 'claims')).intersection(s['state'] for s in row['seats']):
        return False
    for key in ('group', 'tag'):
        chosen = values(query, key)
        if key == 'tag' and chosen and not row.get('tags_available', True):
            return False
        actual = ([row['group']] if key == 'group' and row['group'] else [] if key == 'group' else row['tags']) or ['__none__']
        if chosen and not set(chosen).intersection(actual):
            return False
    if query['bound'] and bool(row['used']) != (query['bound'] == 'bound'):
        return False
    if query['enabled'] and row['disabled'] != (query['enabled'] == 'disabled'):
        return False
    if query['circuit'] and row['circuit'] not in values(query, 'circuit'):
        return False
    if query['backoff'] and str(row['backoff_level']) not in values(query, 'backoff'):
        return False
    if query['mount_min'] and row['mounts'] < int(query['mount_min']):
        return False
    if query['mount_max'] and row['mounts'] > int(query['mount_max']):
        return False
    return True


def apply(rows, query):
    result = [r for r in rows if matches(r, query)]
    sort = {'users': lambda r: r['used'] + r['mounts'], 'checked': lambda r: r['last_check'],
            'created': lambda r: r.get('created_at', 0), 'sellable': lambda r: r['vacant'],
            'email': lambda r: r['email'], 'vacant': lambda r: r['physical_vacant']}
    if query['sort'] in sort:
        result.sort(key=sort[query['sort']], reverse=query['dir'] == 'desc' if query['dir'] else query['sort'] != 'email')
    elif query['state'] == 'failed':
        result.sort(key=lambda r: (not bool(r['used']), r['health'] in ('unverified','recovering')))
    return result


def facets(rows, query, history):
    result = {}
    for dimension in DIMENSIONS:
        labels = dict(LABELS[dimension])
        if dimension == 'health':
            labels.update({e['key']: e['label'] for e in history if e['count']})
        for row in rows:
            for value in row_values(row, dimension):
                labels.setdefault(value, f'{value}人拼车' if dimension == 'vehicle' else value)
        counts = {value: 0 for value in labels}
        for row in rows:
            if matches(row, query, ignore=dimension):
                for value in set(row_values(row, dimension)):
                    counts[value] += 1
        result[dimension] = [{'value': value, 'label': label, 'count': counts[value]}
                             for value, label in labels.items()]
    return result
