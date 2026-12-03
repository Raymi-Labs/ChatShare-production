"""Stable public account names; no conversation index or automatic selection."""
from . import public_benefit as pb

NAMES = ('风清扬', '令狐冲', '任盈盈', '东方白', '张无忌', '赵敏', '周芷若',
         '张三丰', '郭靖', '黄蓉', '杨过', '小龙女', '洪七公', '黄药师',
         '周伯通', '一灯', '乔峰', '段誉', '虚竹', '王语嫣', '慕容复',
         '阿朱', '阿紫', '天山童姥', '李秋水', '独孤求败', '韦小宝',
         '陈近南', '胡斐', '苗人凤', '程灵素', '袁承志', '夏雪宜',
         '狄云', '水笙', '石破天', '白自在', '丁典', '萧十一郎', '楚留香',
         '陆小凤', '花满楼', '西门吹雪', '叶孤城', '李寻欢', '阿飞',
         '傅红雪', '沈浪', '白飞飞', '燕南天', '江小鱼', '花无缺')


def label(number):
    return f'{number:02d} · {NAMES[number-1] if number <= len(NAMES) else "侠客"+str(number)}'


def register_on(conn):
    conn.execute('''INSERT INTO pb_account_names(account_id)
        SELECT a.account_id FROM accounts a LEFT JOIN pb_account_names n USING(account_id)
        WHERE n.number IS NULL AND a.tier IN ('free','plus','pro') AND
          (a.purpose<>'off' OR EXISTS (SELECT 1 FROM pb_leases l WHERE l.account_id=a.account_id))
        ORDER BY a.created_at,a.account_id''')


def register_external_on(conn, accounts):
    """给借来的商业号分配目录名，并把档位对齐到控制面。

    名字是**目录序号**，不是账号身份；它只决定页面上显示第几号侠客。
    已登记过的号保持原号——换号会让用户的收藏链接失效。

    档位也要对齐：公益本地表里这些号是历史导入的，实测有一个 Pro 号被记成
    `free`（2026-11-21）。目录展示用控制面的档位、租约行用本地的，两边不一致
    时额度与容量报表会各说各话。控制面是库存权威，以它为准。
    """
    pairs = list(accounts)
    for account_id, tier in pairs:
        conn.execute('INSERT OR IGNORE INTO pb_account_names(account_id) VALUES (?)',
                     (account_id,))
        if tier in ('free', 'plus', 'pro'):
            conn.execute('UPDATE accounts SET tier=? WHERE account_id=? AND tier<>?',
                         (tier, account_id, tier))
    if not pairs:
        return {}
    ids = tuple(account_id for account_id, _ in pairs)
    placeholders = ','.join('?' * len(ids))
    return {r['account_id']: r['number'] for r in conn.execute(
        f'SELECT account_id,number FROM pb_account_names WHERE account_id IN ({placeholders})',
        ids)}


def name_on(conn, account_id):
    row = conn.execute('SELECT number FROM pb_account_names WHERE account_id=?', (account_id,)).fetchone()
    return label(row[0]) if row else ''


def local_accounts_on(conn):
    """Accounts this site itself serves. Parked (off/paused) accounts are the
    commercial ones borrowed through the control plane, not local inventory."""
    return {r[0] for r in conn.execute(
        "SELECT account_id FROM accounts WHERE status='active' AND purpose<>'off'")}


def is_local_on(conn, account_id):
    return conn.execute(
        "SELECT 1 FROM accounts WHERE account_id=? AND status='active' AND purpose<>'off'",
        (account_id,)).fetchone() is not None


def _tier_usage_on(control):
    """Per-tier ``已用 / 共`` from the control's category waterlines.

    ``quota`` is what the control is willing to lend (capacity − commercial −
    reserve); ``public_occupied`` is what public visitors already hold. The
    heading's numerator and denominator come from here, not from ``capacity``
    or local leases. ``reserve`` is still carried for callers that need the
    waterline, but it is never explained on the public page; the row shares
    below absorb it implicitly.
    """
    usage = {}
    for item in (control or {}).get('categories') or []:
        if not isinstance(item, dict):
            continue
        tier = item.get('tier') or str(item.get('category') or '').split(':', 1)[0]
        if tier not in ('free', 'plus', 'pro'):
            continue
        bucket = usage.setdefault(tier, {'used': 0, 'quota': 0, 'reserve': 0})
        bucket['used'] += max(0, int(item.get('public_occupied') or 0))
        bucket['quota'] += max(0, int(item.get('quota') or 0))
        bucket['reserve'] += max(0, int(item.get('reserve') or 0))
    return usage


def allocate_row_shares(rows, quota):
    """Split one tier's quota across the rows shown, in stable 武侠 order.

    The row denominator is the account's share of the tier quota, not its raw
    bus size: the category reserve is a single waterline and cannot be pinned
    to one account. A deterministic waterfall keeps the page arithmetic honest:

    * each row, in ascending stable ``number`` order, takes
      ``min(own lendable, remaining quota)``;
    * an account is never granted more than ``capacity − commercial_occupied``,
      the seats it can actually lend to the public;
    * therefore ``sum(shares) == min(tier quota, sum(lendable))``, and the
      heading uses that same granted total as its denominator.

    So a five-seat bus with three commercial seats can be granted at most two,
    and the rows always add up to exactly the heading. The reserve is absorbed
    by the waterfall rather than disclosed in a parenthetical.
    """
    remaining = max(0, int(quota or 0))
    shares = {}
    for row in sorted(rows, key=lambda item: item['number']):
        share = min(max(0, int(row['capacity'] or 0)), remaining)
        shares[row['account_id']] = share
        remaining -= share
    return shares, max(0, int(quota or 0)) - remaining


def list_on(conn, token, at, control=None):
    """The public directory.

    ``control`` is the control allocator's ``directory`` view::

        {'categories':[{'category': 'plus:5', 'public_occupied': 1,
                        'quota': 1, ...}],
         'accounts':[{'account_id': ..., 'tier': 'plus', 'capacity': 5,
                      'public_occupied': 1, 'can_enter': False, ...}]}

    When it is supplied it is the **only** source of the display set and the
    seat numbers: it sees commercial occupancy, the category reserve waterline
    and every serviceable account in the merged pool, **including full ones**.
    Computing ``5 - local_leases`` here would hide accounts and advertise
    seats the allocator refuses.

    The display set is narrower than "serviceable": an account is a row only
    when it is **currently part of the public lending pool** — it already has
    a public seat lent (``public_occupied > 0``) or it still has room to lend
    (``can_enter``). A commercial bus that happens to be serviceable but lends
    no public seat is not public inventory; showing it reads as "nobody is
    using it and I still cannot enter". Local Free accounts are not rows
    either; a visitor holding one keeps only the hidden-lease release control.

    ``control=None`` keeps the legacy local-only path used when the control
    allocator is not configured (tests, local development). A configured but
    unreachable control is *not* represented by ``None`` here: the caller must
    show the explicit unavailable state instead of local arithmetic.
    """
    register_on(conn)
    pb.sweep_on(conn, at)
    all_held = conn.execute(
        'SELECT account_id, lease_id, face FROM pb_leases WHERE visitor_hash=? AND released_at IS NULL',
        (pb._digest(token),)).fetchall() if token else []
    # face > 0 的租约按 face 编号索引；普通租约按 account_id 索引
    held_face = {r['face']: r['lease_id'] for r in all_held if r['face'] > 0}
    held = {r['account_id']: r['lease_id'] for r in all_held if r['face'] == 0}

    if control is None:
        healthy = {r['account_id'] for r in pb._eligible_on(conn, at)}
        occupied = dict(conn.execute('SELECT account_id,count(*) FROM pb_leases WHERE released_at IS NULL GROUP BY account_id'))
        # --- faces 展开 ---
        face_rows = conn.execute(
            'SELECT f.number, f.account_id, f.display_seats, f.real_seats, a.tier '
            'FROM pb_account_faces f JOIN accounts a USING(account_id)').fetchall()
        accounts = []
        usage = {}
        face_account_ids = set()
        for f in face_rows:
            aid = f['account_id']
            if aid not in healthy:
                continue
            face_account_ids.add(aid)
            real_occupied = conn.execute(
                'SELECT COUNT(*) FROM pb_leases WHERE face=? AND released_at IS NULL',
                (f['number'],)).fetchone()[0]
            displayed = min(f['display_seats'], real_occupied + 1)
            full = real_occupied >= f['real_seats']
            lease_id = held_face.get(f['number'], '')
            accounts.append(dict(
                number=f['number'], name=label(f['number']), tier=f['tier'],
                account_id=aid,
                occupied=displayed, real_occupied=real_occupied,
                capacity=f['display_seats'], share=f['display_seats'],
                real_seats=f['real_seats'],
                available=bool(lease_id) or not full,
                state='已满' if full else '可进入',
                lease_id=lease_id))
            bucket = usage.setdefault(f['tier'], {'used': 0, 'quota': 0, 'reserve': 0})
            bucket['used'] += displayed
            bucket['quota'] += f['display_seats']
        # --- 普通 names 行（跳过已在 faces 中的账号）---
        rows = conn.execute('''SELECT n.number,a.account_id,a.tier
            FROM pb_account_names n JOIN accounts a USING(account_id) ORDER BY n.number''').fetchall()
        for row in rows:
            aid = row['account_id']
            if aid not in healthy:
                continue
            if aid in face_account_ids:
                continue
            used = occupied.get(aid, 0)
            full = used >= pb.SEATS_PER_ACCOUNT
            lease_id = held.pop(aid, '')
            accounts.append(dict(number=row['number'], name=label(row['number']), tier=row['tier'],
                                 account_id=aid,
                                 occupied=used, capacity=pb.SEATS_PER_ACCOUNT,
                                 share=pb.SEATS_PER_ACCOUNT,
                                 available=bool(lease_id) or not full,
                                 state='已满' if full else '可进入', lease_id=lease_id))
            bucket = usage.setdefault(row['tier'], {'used': 0, 'quota': 0, 'reserve': 0})
            bucket['used'] += used
            bucket['quota'] += pb.SEATS_PER_ACCOUNT
        accounts.sort(key=lambda r: r['number'])
        # A hidden account must not strand its current visitor's lease. Expose only
        # that visitor's release control, with no hidden account details.
        shown_faces = {r['number'] for r in accounts if r.get('real_seats')}
        stranded = [lease for face_no, lease in held_face.items() if face_no not in shown_faces]
        return accounts, list(held.values()) + stranded, usage

    items = [(item.get('account_id'), item) for item in control.get('accounts') or []
             if item.get('account_id')]
    # Names are a directory concern, not an allocation concern: register a
    # stable 武侠 number for every account in the control view, and align the
    # local tier to the authority's.
    register_external_on(conn, [(aid, item.get('tier', '')) for aid, item in items])
    numbers = {r['account_id']: r['number'] for r in conn.execute(
        'SELECT account_id,number FROM pb_account_names')}
    tiers = {r['account_id']: r['tier'] for r in conn.execute(
        'SELECT account_id,tier FROM accounts')}
    # Local public accounts still owe the public eligibility gate (fresh
    # health, serviceability, breaker). Accounts parked off/paused locally are
    # commercial accounts borrowed through the control plane; their own
    # allocator already applied health and serviceability, so they bypass the
    # local gate.
    eligible = {r['account_id'] for r in pb._eligible_on(conn, at)}
    local = local_accounts_on(conn)
    accounts = []
    for aid, item in items:
        if aid not in numbers:
            continue
        if aid in local and aid not in eligible:
            continue
        # Per-account public occupancy is the row numerator; the denominator is
        # the row's share of the tier quota, assigned by allocate_row_shares.
        # Commercial seats and the reserve can make a row 已满 while this number
        # is below capacity, but the reserve is never explained to visitors.
        used = max(0, int(item.get('public_occupied') or 0))
        can_enter = bool(item.get('can_enter'))
        # Only accounts that are actually part of the public lending pool:
        # a seat is lent right now, or there is still room to lend. A full
        # commercial bus with no public seat is not public inventory.
        if used == 0 and not can_enter:
            continue
        # ``capacity`` is the row's own lendable size; the heading denominator
        # and each row's denominator come from allocate_row_shares below.
        capacity = max(0, int(item.get('capacity') or 0))
        lendable = max(0, capacity - max(0, int(item.get('commercial_occupied') or 0)))
        lease_id = held.pop(aid, '')
        accounts.append(dict(number=numbers[aid], name=label(numbers[aid]),
                             tier=item.get('tier') or tiers.get(aid, ''),
                             account_id=aid, occupied=used, capacity=lendable,
                             available=bool(lease_id) or can_enter,
                             state='可进入' if can_enter else '已满',
                             lease_id=lease_id))
    accounts.sort(key=lambda row: row['number'])
    # Headings stay ``已用 X / 共 Y 席``: X is the category's public occupancy,
    # Y is the quota granted to the rows actually shown. ``allocate_row_shares``
    # is the single place both the heading and the row denominators come from,
    # so ``sum(row numerators) == X`` and ``sum(row denominators) == Y``.
    # A tier whose accounts were all filtered out must disappear entirely — no
    # heading, no 「暂无账号」.
    category_usage = _tier_usage_on(control)
    rows_by_tier = {}
    for row in accounts:
        rows_by_tier.setdefault(row['tier'], []).append(row)
    usage = {}
    for tier, tier_rows in rows_by_tier.items():
        category = category_usage.get(tier, {})
        shares, granted = allocate_row_shares(tier_rows, category.get('quota', 0))
        for row in tier_rows:
            row['share'] = shares[row['account_id']]
        usage[tier] = {'used': category.get('used', 0), 'quota': granted,
                       'reserve': category.get('reserve', 0)}
    # A hidden account must not strand its current visitor's lease. Expose only
    # that visitor's release control, with no hidden account details.
    return accounts, list(held.values()), usage


def transition_on(conn, token, at, visible_numbers):
    if not token:
        return []
    digest = pb._digest(token)
    changed = conn.execute('UPDATE pb_directory_transition SET shown_at=? WHERE visitor_hash=? AND shown_at=0',
                           (at,digest)).rowcount
    if not changed:
        return []
    # Snapshot the old account mapping once, never read titles or conversation bodies.
    from .public_history import affinity_on
    familiar = affinity_on(conn, digest)
    return [dict(number=r['number'], name=label(r['number'])) for r in conn.execute(
        'SELECT number,account_id FROM pb_account_names ORDER BY number')
        if r['number'] in visible_numbers and r['account_id'] in familiar]


def _account_on(conn, number):
    row = conn.execute('SELECT f.account_id, a.tier, f.real_seats, f.display_seats '
                       'FROM pb_account_faces f JOIN accounts a USING(account_id) '
                       'WHERE f.number=?', (number,)).fetchone()
    if row:
        return dict(row, is_face=True)
    row = conn.execute('SELECT a.account_id, a.tier FROM pb_account_names n '
                       'JOIN accounts a USING(account_id) WHERE n.number=?', (number,)).fetchone()
    return dict(row, is_face=False, real_seats=None, display_seats=None) if row else None


def visible_on(conn, number, at):
    row = _account_on(conn, number)
    if row is None:
        return False
    if row.get('is_face'):
        # face 行：只要账号可服务，face 本身就可见
        return any(r['account_id'] == row['account_id'] for r in pb._eligible_on(conn, at))
    return any(r['account_id'] == row['account_id'] for r in pb._eligible_on(conn, at))


def acquire_on(conn, token, number, at, account_limit, *, external_tier='', lease_id=''):
    row = _account_on(conn, number)
    if row is None:
        from .errors import Denied
        raise Denied('这个账号不存在，请返回账号目录。')
    if row.get('is_face'):
        real_occupied = conn.execute(
            'SELECT COUNT(*) FROM pb_leases WHERE face=? AND released_at IS NULL',
            (number,)).fetchone()[0]
        if real_occupied >= row['real_seats']:
            from .errors import Denied
            raise Denied('这个席位已满，请返回首页选择其他席位。')
        return pb.acquire_on(conn, token, row['tier'], at, account_id=row['account_id'],
                             account_limit=account_limit, face=number, queue_enabled=False)
    if external_tier:
        return pb.acquire_on(conn, token, row['tier'], at, account_id=row['account_id'],
                             external_tier=external_tier, lease_id=lease_id,
                             account_limit=account_limit, queue_enabled=False)
    if row['account_id'] not in {r['account_id'] for r in pb._eligible_on(conn, at)}:
        from .errors import Denied
        raise Denied('这个账号暂不可用，请返回账号目录；已有席位可以释放，原对话不会迁移。')
    return pb.acquire_on(conn, token, row['tier'], at, account_id=row['account_id'],
                         account_limit=account_limit, queue_enabled=False)
