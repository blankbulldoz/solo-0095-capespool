"""成套校准套件（CapeSpool suite）。

套件把若干已经发布的 ``系列/版号`` 成员（主表、补偿表、说明包……）固定为一个
可重试的成套入口：

* ``PUT /cape/suite/{id}`` 是幂等的登记兼确认入口。同一标识、同一成员规范的
  重投返回同一份套件；同一标识换成员返回 409 ``suite-conflict`` 并保留原套件。
* 成员尚未全部发布时，登记以 ``pending`` 持久化，接口返回 409
  ``suite-incomplete``；设备侧 ``GET /cape/suite/{id}`` 对未确认套件一律拒绝，
  因此不会读到半套。补齐后用同一请求重试即原子冻结成员摘要与字节身份。
* 确认时冻结的是每个成员的内容摘要与字节数；共享成员只按摘要引用既有发布，
  不会复制成第二份对象。
* ``POST /cape/suite/{id}/activate`` 把设备当前指针切到某个已确认套件；指针
  只可能指向完整套件，切换本身是一次目录写事务。
"""

import hashlib
import json
import re
import time

from cape import catalog, journal
from cape.blobkey import HASH, LABEL
from cape.failures import Rejected

MAX_MEMBERS = 12
ROLE = re.compile(r'[A-Za-z0-9_\-一-鿿]{1,32}')


def _sha256_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _canonical_members(members):
    """Canonical, order-preserving member specification for conflict checks."""
    return json.dumps(members, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def parse_body(body):
    if isinstance(body, list):
        raw_members = body
    elif isinstance(body, dict):
        raw_members = body.get('members')
        if raw_members is None:
            raw_members = body.get('items', body.get('entries'))
        if not isinstance(raw_members, list):
            raise Rejected(400, 'invalid-suite-body', details={
                'expected': '{"members":[{"role":"main","family":"...","edition":"..."}]}'})
    else:
        raise Rejected(400, 'invalid-suite-body', details={
            'expected': '{"members":[{"role":"main","family":"...","edition":"..."}]}'})
    if not 1 <= len(raw_members) <= MAX_MEMBERS:
        raise Rejected(400, 'invalid-suite-members', details={'max_members': MAX_MEMBERS})
    members, seen = [], set()
    for position, item in enumerate(raw_members):
        role, locator = _parse_member(item, position)
        signature = json.dumps([role, locator], ensure_ascii=False, separators=(',', ':'))
        if signature in seen:
            raise Rejected(400, 'suite-member-duplicate', details={'position': position})
        seen.add(signature)
        members.append({'role': role, 'locator': locator})
    return members


def _parse_member(item, position):
    if isinstance(item, str):
        parts = item.split('/')
        if len(parts) != 2 or not LABEL.fullmatch(parts[0]) or not LABEL.fullmatch(parts[1]):
            raise Rejected(400, 'invalid-suite-member', details={'position': position})
        return f'member-{position + 1}', {'kind': 'edition', 'family': parts[0], 'edition': parts[1]}
    if not isinstance(item, dict):
        raise Rejected(400, 'invalid-suite-member', details={'position': position})
    role = item.get('role') or f'member-{position + 1}'
    if not isinstance(role, str) or not ROLE.fullmatch(role):
        raise Rejected(400, 'invalid-suite-role', details={'position': position, 'role': role})
    if 'digest' in item:
        digest = item['digest']
        if not isinstance(digest, str) or not HASH.fullmatch(digest):
            raise Rejected(400, 'invalid-digest', details={'position': position})
        return role, {'kind': 'digest', 'digest': digest}
    family = item.get('family', item.get('series'))
    edition = item.get('edition', item.get('version'))
    if not isinstance(family, str) or not LABEL.fullmatch(family):
        raise Rejected(400, 'invalid-label', details={'position': position, 'field': 'family'})
    if not isinstance(edition, str) or not LABEL.fullmatch(edition):
        raise Rejected(400, 'invalid-label', details={'position': position, 'field': 'edition'})
    return role, {'kind': 'edition', 'family': family, 'edition': edition}


def resolve(db, locator):
    if locator['kind'] == 'edition':
        row = db.execute('SELECT digest, bytes FROM publication WHERE family=? AND edition=?',
                         (locator['family'], locator['edition'])).fetchone()
    else:
        row = db.execute('SELECT digest, bytes FROM publication WHERE digest=? LIMIT 1',
                         (locator['digest'],)).fetchone()
    if row is None:
        return None
    return row['digest'], row['bytes']


def _freeze_digest(members, frozen):
    view = [{'role': m['role'], 'digest': frozen[i][0], 'bytes': frozen[i][1]}
            for i, m in enumerate(members)]
    return _sha256_text(_canonical_members(view))


def _member_view(row):
    view = {'position': row['position'], 'role': row['role'],
            'family': row['family'], 'edition': row['edition'],
            'digest': row['digest'], 'bytes': row['bytes']}
    if row['family'] and row['edition']:
        view['url'] = f"/cape/edition/{row['family']}/{row['edition']}"
    elif row['digest']:
        view['url'] = f"/cape/bytes/{row['digest']}"
    return view


def manifest(db, row):
    members = [_member_view(r) for r in db.execute(
        'SELECT * FROM suite_member WHERE suite_id=? ORDER BY position', (row['id'],))]
    missing = [{'position': m['position'], 'role': m['role'],
                'family': m['family'], 'edition': m['edition']}
               for m in members if not m['digest']]
    return {
        'suite': row['id'],
        'status': row['status'],
        'receipt': row['receipt'],
        'suite_digest': row['suite_digest'],
        'created_at': row['created'],
        'confirmed_at': row['confirmed'],
        'members': members,
        'member_digests': [m['digest'] for m in members if m['digest']],
        'missing': missing,
    }


def _insert_pending(db, sid, members, spec, spec_digest, now):
    """Persist the declared spec.

    Members that already resolve to a published edition keep their frozen content
    identity on the row; only genuinely absent references stay unbound so the
    pending response can name the exact gap without exposing a half suite.
    """
    db.execute('INSERT INTO suite(id,status,spec,spec_digest,created) VALUES(?,?,?,?,?)',
               (sid, 'pending', spec, spec_digest, now))
    unresolved = []
    for position, member in enumerate(members):
        loc = member['locator']
        found = resolve(db, loc)
        if found is None:
            unresolved.append(position)
            db.execute('''INSERT INTO suite_member(suite_id,position,role,family,edition)
                VALUES(?,?,?,?,?)''',
                (sid, position, member['role'], loc.get('family'), loc.get('edition')))
        else:
            digest, size = found
            db.execute('''INSERT INTO suite_member(suite_id,position,role,family,edition,digest,bytes)
                VALUES(?,?,?,?,?,?,?)''',
                (sid, position, member['role'], loc.get('family'), loc.get('edition'), digest, size))
    return unresolved


def _freeze(db, sid, members, frozen, now, generation):
    for position, pair in enumerate(frozen):
        digest, size = pair
        db.execute('UPDATE suite_member SET digest=?, bytes=? WHERE suite_id=? AND position=?',
                   (digest, size, sid, position))
    suite_digest = _freeze_digest(members, frozen)
    receipt = db.execute('SELECT COALESCE(MAX(receipt),0)+1 FROM suite').fetchone()[0]
    db.execute('''UPDATE suite SET status='confirmed', suite_digest=?, receipt=?, confirmed=?
        WHERE id=?''', (suite_digest, receipt, now, sid))
    journal.event(db, 'suite-confirm', generation, suite=sid, receipt=receipt,
                  members=len(members), suite_digest=suite_digest)
    return receipt, suite_digest


def _advance(db, sid, members, now):
    frozen, missing = [], []
    for position, member in enumerate(members):
        found = resolve(db, member['locator'])
        if found is None:
            missing.append(position)
            frozen.append(None)
        else:
            frozen.append(found)
    if missing:
        return False
    from cape import route
    generation = route.current(db).generation
    _freeze(db, sid, members, frozen, now, generation)
    return True


def submit(sid, body):
    members = parse_body(body)
    spec = _canonical_members(
        [{'role': m['role'], 'locator': m['locator']} for m in members])
    spec_digest = _sha256_text(spec)
    now = time.time()
    with catalog.open_db(write=True) as db:
        row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
        if row is not None:
            if row['spec_digest'] != spec_digest:
                stored = manifest(db, row)
                raise Rejected(409, 'suite-conflict', details={
                    'suite': sid, 'stored_status': row['status'],
                    'stored_spec_digest': row['spec_digest'],
                    'submitted_spec_digest': spec_digest,
                    'stored_members': [{'role': m['role'], 'family': m['family'],
                                       'edition': m['edition'], 'digest': m['digest']}
                                      for m in stored['members']]})
            if row['status'] == 'confirmed':
                return 200, manifest(db, row)
            if _advance(db, sid, members, now):
                row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
                return 201, manifest(db, row)
            row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
            view = manifest(db, row)
            view['reason'] = 'suite-incomplete'
            return 409, view
        missing = _insert_pending(db, sid, members, spec, spec_digest, now)
        if not missing:
            frozen = [resolve(db, m['locator']) for m in members]
            _freeze(db, sid, members, frozen, now, _generation(db))
            row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
            return 201, manifest(db, row)
        row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
        view = manifest(db, row)
        view['reason'] = 'suite-incomplete'
        return 409, view


def _generation(db):
    from cape import route
    return route.current(db).generation


def _stored_members(db, row):
    members = []
    for m in db.execute('SELECT * FROM suite_member WHERE suite_id=? ORDER BY position', (row['id'],)):
        if m['digest'] and m['bytes'] is not None and not (m['family'] or m['edition']):
            locator = {'kind': 'digest', 'digest': m['digest']}
        elif m['family'] and m['edition']:
            locator = {'kind': 'edition', 'family': m['family'], 'edition': m['edition']}
        else:
            # Pending reference: rebuild the original locator from the labels.
            locator = ({'kind': 'edition', 'family': m['family'], 'edition': m['edition']}
                       if m['family'] else {'kind': 'digest', 'digest': m['digest']})
        members.append({'role': m['role'], 'locator': locator})
    return members


def get(sid):
    with catalog.open_db() as db:
        row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
        if row is None:
            raise Rejected(404, 'suite-missing', details={'suite': sid})
        view = manifest(db, row)
        if row['status'] != 'confirmed':
            raise Rejected(409, 'suite-not-confirmed', details={
                'suite': sid, 'status': 'pending', 'missing': view['missing']})
        return view


def confirm(sid, body=None):
    with catalog.open_db(write=True) as db:
        row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
        if row is None:
            raise Rejected(404, 'suite-missing', details={'suite': sid})
        if body:
            members = parse_body(body)
            spec_digest = _sha256_text(_canonical_members(
                [{'role': m['role'], 'locator': m['locator']} for m in members]))
            if spec_digest != row['spec_digest']:
                raise Rejected(409, 'suite-conflict', details={
                    'suite': sid, 'stored_status': row['status']})
        else:
            members = _stored_members(db, row)
        if row['status'] == 'confirmed':
            return manifest(db, row)
        now = time.time()
        if _advance(db, sid, members, now):
            row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
            view = manifest(db, row)
            view['transitioned'] = True
            return view
        view = manifest(db, row)
        raise Rejected(409, 'suite-incomplete', details={
            'suite': sid, 'status': 'pending', 'missing': view['missing']})


def activate(sid):
    with catalog.open_db(write=True) as db:
        row = db.execute('SELECT * FROM suite WHERE id=?', (sid,)).fetchone()
        if row is None:
            raise Rejected(404, 'suite-missing', details={'suite': sid})
        if row['status'] != 'confirmed':
            raise Rejected(409, 'suite-not-confirmed', details={
                'suite': sid, 'status': row['status'],
                'missing': manifest(db, row)['missing']})
        db.execute('''INSERT INTO suite_pointer(singleton, suite_id) VALUES(1,?)
            ON CONFLICT(singleton) DO UPDATE SET suite_id=excluded.suite_id''', (sid,))
        from cape import route
        journal.event(db, 'suite-activate', route.current(db).generation, suite=sid)
        view = manifest(db, row)
        view['activated'] = True
        return view


def current(db=None):
    own = db is None
    if own:
        context = catalog.open_db()
        db = context.__enter__()
    try:
        pointer = db.execute('SELECT suite_id FROM suite_pointer WHERE singleton=1').fetchone()
        if pointer is None:
            return None
        row = db.execute('SELECT * FROM suite WHERE id=?', (pointer['suite_id'],)).fetchone()
        if row is None or row['status'] != 'confirmed':
            return None
        return manifest(db, row)
    finally:
        if own:
            context.__exit__(None, None, None)


def list_all(limit=64):
    with catalog.open_db() as db:
        rows = db.execute('SELECT * FROM suite ORDER BY rowid DESC LIMIT ?', (limit,)).fetchall()
        return [manifest(db, row) for row in rows]


def overview(db, limit=12):
    rows = db.execute('SELECT * FROM suite ORDER BY rowid DESC LIMIT ?', (limit,)).fetchall()
    recent = []
    for row in rows:
        view = manifest(db, row)
        recent.append({k: view[k] for k in ('suite', 'status', 'receipt', 'suite_digest',
                                           'member_digests', 'missing', 'confirmed_at')})
    pointer = db.execute('SELECT suite_id FROM suite_pointer WHERE singleton=1').fetchone()
    current_id = pointer['suite_id'] if pointer else None
    current_view = None
    if current_id:
        row = db.execute('SELECT * FROM suite WHERE id=?', (current_id,)).fetchone()
        if row is not None and row['status'] == 'confirmed':
            current_view = manifest(db, row)
    return {'recent': recent, 'current': current_view}
