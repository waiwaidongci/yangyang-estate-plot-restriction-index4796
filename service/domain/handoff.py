"""Offline crew batch handoff.

Field crews check routes against the map version stored on their device and
upload a batch when they return to the office.  The handoff keeps the device
version and conclusion immutable, replays every route against the current
release with the shared semantics engine, and forms two readable lists in one
ingest:

* ``release_list``  – checks whose original conclusion still holds;
* ``recheck_list``  – checks affected by newer closures, source warnings or
  other evidence drift that must be re-inspected before handoff is complete.

A batch is idempotent by ``batch`` identifier: retrying the same upload returns
the stored manifest and never adds rows.  Entries repeated inside one upload
are collapsed by route query.  A recheck completion is a one-way transition: a
completed item leaves the pending list permanently and can never be moved back.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import decisions, journal, postings, semantics, withdrawals

MAX_ITEMS = 100

# Normalize the verdict vocabulary used by field re-checks onto the two
# terminal dispositions.  ``confirmed`` follows the existing review wording.
RECHECK_VERDICTS = {
    'cleared': 'cleared',
    'clear': 'cleared',
    'confirmed': 'cleared',
    'pass': 'cleared',
    'passed': 'cleared',
    'ok': 'cleared',
    'recheck_clear': 'cleared',
    'rechecked_clear': 'cleared',
    'recheck-confirmed': 'cleared',
    '放行': 'cleared',
    '合格': 'cleared',
    '通过': 'cleared',
    '复检合格': 'cleared',
    'blocked': 'blocked',
    'closed': 'blocked',
    'unpassable': 'blocked',
    'recheck_blocked': 'blocked',
    'rechecked_blocked': 'blocked',
    '不通': 'blocked',
    '封闭': 'blocked',
    '确认封闭': 'blocked',
}

PENDING = 'pending'
NOT_REQUIRED = 'not_required'
COMPLETED = 'completed'
RELEASED = 'released'
PENDING_RECHECK = 'pending_recheck'


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS handoff_batch(
        batch_id TEXT PRIMARY KEY,
        crew TEXT NOT NULL DEFAULT '',
        device TEXT NOT NULL DEFAULT '',
        payload_digest TEXT NOT NULL,
        synced_version INTEGER NOT NULL,
        incident_sequence INTEGER NOT NULL,
        entry_count INTEGER NOT NULL,
        item_count INTEGER NOT NULL,
        duplicate_count INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS handoff_item(
        batch_id TEXT NOT NULL REFERENCES handoff_batch(batch_id),
        item_key TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        route_digest TEXT NOT NULL,
        query TEXT NOT NULL,
        device_version INTEGER NOT NULL,
        device_outcome TEXT NOT NULL,
        device_snapshot TEXT,
        device_signature TEXT,
        current_version INTEGER NOT NULL,
        current_outcome TEXT NOT NULL,
        current_result TEXT NOT NULL,
        disposition TEXT NOT NULL CHECK(disposition IN ('released','pending_recheck')),
        reason TEXT NOT NULL,
        reason_detail TEXT NOT NULL DEFAULT '',
        recheck_state TEXT NOT NULL DEFAULT 'not_required'
            CHECK(recheck_state IN ('not_required','pending','completed')),
        recheck_verdict TEXT,
        recheck_operator TEXT,
        recheck_note TEXT,
        recheck_version INTEGER,
        recheck_incidents INTEGER,
        recheck_signature TEXT,
        rechecked_at TEXT,
        PRIMARY KEY(batch_id,item_key)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS handoff_duplicate(
        batch_id TEXT NOT NULL REFERENCES handoff_batch(batch_id),
        ordinal INTEGER NOT NULL,
        item_key TEXT NOT NULL,
        route_digest TEXT NOT NULL,
        reason TEXT NOT NULL,
        PRIMARY KEY(batch_id,ordinal)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS handoff_recheck_event(
        batch_id TEXT NOT NULL REFERENCES handoff_batch(batch_id),
        item_key TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        operator TEXT NOT NULL,
        verdict TEXT NOT NULL,
        note TEXT NOT NULL,
        checked_version INTEGER NOT NULL,
        checked_incidents INTEGER NOT NULL,
        checked_signature TEXT NOT NULL,
        assessed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(batch_id,item_key,ordinal)
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS handoff_item_pending ON handoff_item(recheck_state,batch_id)')


def _batch_id(data):
    return journal.identifier(data.get('batch', data.get('batch_id', data.get('handoff'))), 'batch')


def _optional_text(value, label, maximum=80):
    if value is None:
        return ''
    return journal.text(value, label, maximum)


def _item_key(raw):
    for field in ('item', 'item_key', 'route_id', 'check_id', 'case', 'case_id', 'id'):
        value = raw.get(field)
        if value is not None:
            return journal.identifier(value, 'item')
    return None


def _device_version(raw):
    version = raw.get('version', raw.get('device_version', raw.get('map_version')))
    if version is None and isinstance(raw.get('result'), dict):
        version = raw['result'].get('version')
    return journal.integer(version, 0, journal.MAX_SEQUENCE, 'version')


def _device_outcome(raw):
    outcome = raw.get('outcome', raw.get('status', raw.get('conclusion')))
    if outcome is None and isinstance(raw.get('result'), dict):
        outcome = raw['result'].get('outcome', raw['result'].get('status'))
    if not isinstance(outcome, str) or not outcome.strip():
        raise ValueError('each batch item needs the device saved outcome')
    outcome = outcome.strip()
    if len(outcome) > 80 or any(not ch.isprintable() for ch in outcome):
        raise ValueError('item outcome must be a short printable conclusion code')
    return outcome


def _query_of(raw):
    query = raw.get('query')
    if not isinstance(query, dict):
        if isinstance(raw.get('route'), list):
            query = {'plot': raw.get('plot'), 'route': raw['route']}
        else:
            raise ValueError('each batch item needs a query object')
    # semantics.query validates plot/route and normalizes coordinates.
    return query, semantics.query(query)


def _changed_records(db, device_version, current_version):
    if device_version == current_version:
        return set()
    report = postings.difference(db, {'previous': device_version, 'version': current_version})
    return {row['record'] for row in report['difference']}


def classify(db, item, current, archived):
    """Decide the handoff disposition from the re-synced evidence.

    The device conclusion is never rewritten; this only decides which list the
    item lands on for this handoff.  Every non-clear current outcome keeps the
    item out of the release list.
    """
    outcome = current['outcome']
    device_version = item['device_version']
    if outcome == 'route_intersects_work_bounds':
        changed = _changed_records(db, device_version, current['version'])
        new_closures = sorted({
            match['id'] for match in current['matches']
            if match.get('mode') == 'closed'
            and (match['id'] in changed or match.get('first_version', 0) > device_version)
        })
        if new_closures:
            return (PENDING_RECHECK, 'new_closure',
                    'new closed bounds cover the route: ' + ', '.join(new_closures))
        blocked = sorted({match['id'] for match in current['matches'] if match.get('affected_segments')})
        return (PENDING_RECHECK, 'work_bounds_conflict',
                'route intersects published work bounds: ' + ', '.join(blocked))
    if outcome == 'survey_review_required':
        warnings = sorted({
            note.get('incident', 'source')
            for match in current['matches'] for note in match.get('warnings', [])
        })
        detail = ('source alerts remain: ' + ', '.join(warnings)) if warnings \
            else 'source evidence carries review warnings'
        return PENDING_RECHECK, 'source_warning', detail
    if outcome == 'evidence_withheld':
        held = sorted(block['id'] for block in current.get('withheld', []))
        return PENDING_RECHECK, 'evidence_withheld', 'evidence withheld by active correction: ' + ', '.join(held)
    if outcome == 'topology_review_required':
        topology = current.get('topology', {})
        return (PENDING_RECHECK, 'topology_review',
                'topology needs correction review: ' + encode(topology))
    if outcome == 'plot_unpublished':
        return PENDING_RECHECK, 'plot_unpublished', 'the plot has no published evidence at the current version'
    # Current evidence is clear.  Auto-release only when the device saved the
    # same clear conclusion and replaying the device version agrees.
    if item['device_outcome'] == semantics.CONFIRMED and (
            archived is None or archived.get('outcome') == semantics.CONFIRMED):
        return RELEASED, 'unchanged_clear', ''
    return (PENDING_RECHECK, 'outcome_discrepancy',
            f"device recorded {item['device_outcome']} at version {device_version}; current outcome is {outcome}")


def _parse_items(data):
    raw_items = data.get('items', data.get('entries', data.get('routes')))
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_ITEMS:
        raise ValueError(f'items must contain 1–{MAX_ITEMS} route checks')
    parsed, duplicates = [], []
    seen_keys, seen_routes = {}, {}
    for ordinal, raw in enumerate(raw_items, 1):
        if not isinstance(raw, dict):
            raise ValueError('batch item must be a JSON object')
        original_query, prepared = _query_of(raw)
        route_digest = payload_hash(prepared)
        # Items without an explicit id are keyed by their canonical route.
        key = _item_key(raw) or f'route-{route_digest[:16]}'
        device_version = _device_version(raw)
        device_outcome = _device_outcome(raw)
        snapshot = raw.get('result', raw.get('device_result', raw.get('snapshot')))
        snapshot_json = encode(snapshot) if isinstance(snapshot, dict) else None
        signature = raw.get('signature', raw.get('device_signature'))
        if signature is not None and not isinstance(signature, str):
            raise ValueError('item signature must be a string')
        if key in seen_keys:
            if seen_keys[key] == route_digest:
                duplicates.append({'ordinal': ordinal, 'item_key': key,
                                   'route_digest': route_digest, 'reason': 'duplicate_item'})
                continue
            raise ServiceError(409, 'batch_item_conflict',
                                f'Item {key} is bound to two different routes in one batch')
        if route_digest in seen_routes:
            duplicates.append({'ordinal': ordinal, 'item_key': key,
                               'route_digest': route_digest, 'reason': 'duplicate_route'})
            continue
        seen_keys[key] = route_digest
        seen_routes[route_digest] = key
        parsed.append({
            'item_key': key, 'ordinal': ordinal, 'route_digest': route_digest,
            'query': original_query, 'query_json': encode(prepared),
            'device_version': device_version, 'device_outcome': device_outcome,
            'device_snapshot': snapshot_json, 'device_signature': signature,
        })
    if not parsed:
        raise ValueError('batch contains no unique route checks after deduplication')
    return parsed, duplicates, len(raw_items)


def _load_batch(db, batch_id):
    row = db.execute('SELECT * FROM handoff_batch WHERE batch_id=?', (batch_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'handoff_unknown', 'The requested offline batch does not exist')
    return row


def _effective_state(row):
    if row['recheck_state'] == COMPLETED:
        return 'recheck_cleared' if row['recheck_verdict'] == 'cleared' else 'recheck_blocked'
    if row['disposition'] == RELEASED:
        return RELEASED
    return PENDING_RECHECK


def item_dto(row):
    current = json.loads(row['current_result'])
    device = {'version': row['device_version'], 'outcome': row['device_outcome']}
    if row['device_snapshot']:
        device['result'] = json.loads(row['device_snapshot'])
    if row['device_signature']:
        device['signature'] = row['device_signature']
    dto = {
        'batch': row['batch_id'],
        'batch_id': row['batch_id'],
        'item': row['item_key'],
        'item_key': row['item_key'],
        'id': row['item_key'],
        'ordinal': row['ordinal'],
        'query': json.loads(row['query']),
        'route_digest': row['route_digest'],
        # The original device inspection: version and conclusion are immutable.
        'version': row['device_version'],
        'device_version': row['device_version'],
        'original_version': row['device_version'],
        'outcome': row['device_outcome'],
        'device_outcome': row['device_outcome'],
        'original_outcome': row['device_outcome'],
        'device': device,
        # Re-sync re-evaluation against the live release.
        'current_version': row['current_version'],
        'current_outcome': row['current_outcome'],
        'current': current,
        'disposition': row['disposition'],
        'reason': row['reason'],
        'reason_code': row['reason'],
        'reason_detail': row['reason_detail'],
        'recheck_state': row['recheck_state'],
        'state': _effective_state(row),
        'status': _effective_state(row),
    }
    if row['recheck_state'] == COMPLETED:
        dto['recheck'] = {
            'verdict': row['recheck_verdict'],
            'operator': row['recheck_operator'],
            'note': row['recheck_note'],
            'checked_version': row['recheck_version'],
            'checked_incident_sequence': row['recheck_incidents'],
            'signature': row['recheck_signature'],
            'assessed_at': row['rechecked_at'],
        }
    return dto


def build_manifest(db, batch_id):
    batch = _load_batch(db, batch_id)
    rows = db.execute(
        'SELECT * FROM handoff_item WHERE batch_id=? ORDER BY ordinal,item_key', (batch_id,),
    ).fetchall()
    items = [item_dto(row) for row in rows]
    duplicates = [dict(row) for row in db.execute(
        'SELECT ordinal,item_key,route_digest,reason FROM handoff_duplicate '
        'WHERE batch_id=? ORDER BY ordinal', (batch_id,)).fetchall()]
    release_list = [item for item in items if item['state'] in (RELEASED, 'recheck_cleared')]
    recheck_list = [item for item in items if item['recheck_state'] == PENDING]
    blocked_list = [item for item in items if item['state'] == 'recheck_blocked']
    pending = len(recheck_list)
    counts = {
        'entries': batch['entry_count'],
        'items': batch['item_count'],
        'duplicates': batch['duplicate_count'],
        'released_at_handoff': sum(1 for item in items if item['disposition'] == RELEASED),
        'pending_recheck': pending,
        'recheck_cleared': sum(1 for item in items if item['state'] == 'recheck_cleared'),
        'recheck_blocked': len(blocked_list),
        'release_total': len(release_list),
    }
    return {
        'batch': batch_id,
        'batch_id': batch_id,
        'crew': batch['crew'],
        'device': batch['device'],
        'created_at': batch['created_at'],
        'synced_version': batch['synced_version'],
        'current_version': batch['synced_version'],
        'incident_sequence': batch['incident_sequence'],
        'status': 'complete' if pending == 0 else 'awaiting_recheck',
        'item_count': len(items),
        'duplicate_count': len(duplicates),
        'release_count': len(release_list),
        'recheck_count': pending,
        'counts': counts,
        # Short aliases for callers that read the two lists by their nouns.
        'release_list': release_list,
        'recheck_list': recheck_list,
        'blocked_list': blocked_list,
        'release': release_list,
        'recheck': recheck_list,
        'released': release_list,
        'pending': recheck_list,
        'blocked': blocked_list,
        'release_keys': [item['item_key'] for item in release_list],
        'recheck_keys': [item['item_key'] for item in recheck_list],
        'blocked_keys': [item['item_key'] for item in blocked_list],
        'duplicates': duplicates,
        'duplicate_entries': duplicates,
        'items': items,
    }


# Canonical action: submit an offline batch and immediately form both lists.
def submit(db, data):
    batch_id = _batch_id(data)
    digest = payload_hash(data)
    existing = db.execute('SELECT payload_digest FROM handoff_batch WHERE batch_id=?', (batch_id,)).fetchone()
    if existing is not None:
        if existing['payload_digest'] != digest:
            raise ServiceError(409, 'batch_reused',
                               'Batch identifier is already bound to different upload content')
        manifest = build_manifest(db, batch_id)
        manifest['created'] = False
        return manifest

    parsed, duplicates, entry_count = _parse_items(data)
    current_version = journal.current(db)
    if current_version == 0:
        raise ServiceError(409, 'unpublished', 'Publish an evidence packet before handing off an offline batch')
    watermark = withdrawals.sequence(db)
    crew = _optional_text(data.get('crew'), 'crew')
    device = _optional_text(data.get('device'), 'device')

    db.execute('''INSERT INTO handoff_batch(batch_id,crew,device,payload_digest,synced_version,
        incident_sequence,entry_count,item_count,duplicate_count)
        VALUES(?,?,?,?,?,?,?,?,?)''',
               (batch_id, crew, device, digest, current_version, watermark,
                entry_count, len(parsed), len(duplicates)))
    for duplicate in duplicates:
        db.execute('''INSERT INTO handoff_duplicate(batch_id,ordinal,item_key,route_digest,reason)
            VALUES(?,?,?,?,?)''',
                   (batch_id, duplicate['ordinal'], duplicate['item_key'],
                    duplicate['route_digest'], duplicate['reason']))

    for item in parsed:
        if item['device_version'] > 0:
            journal.require_version(db, item['device_version'])
        current = decisions.live_search(db, item['query'])
        archived = (decisions.live_search(db, item['query'], item['device_version'])
                    if item['device_version'] > 0 else None)
        disposition, reason, detail = classify(db, item, current, archived)
        initial_recheck_state = PENDING if disposition == PENDING_RECHECK else NOT_REQUIRED
        db.execute('''INSERT INTO handoff_item(batch_id,item_key,ordinal,route_digest,query,
            device_version,device_outcome,device_snapshot,device_signature,
            current_version,current_outcome,current_result,disposition,reason,reason_detail,
            recheck_state)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (batch_id, item['item_key'], item['ordinal'], item['route_digest'],
                    item['query_json'], item['device_version'], item['device_outcome'],
                    item['device_snapshot'], item['device_signature'],
                    current['version'], current['outcome'], encode(current),
                    disposition, reason, detail, initial_recheck_state))

    manifest = build_manifest(db, batch_id)
    manifest['created'] = True
    return manifest


# Read back the persisted release and recheck lists.
def read(db, data):
    batch_id = _batch_id(data)
    return build_manifest(db, batch_id)


def list_batches(db, data):
    before = data.get('before')
    if before is not None:
        journal.identifier(before, 'before')
    limit = journal.integer(data.get('limit', 25), 1, 100, 'limit')
    rows = db.execute('''SELECT b.batch_id,b.crew,b.device,b.entry_count,b.item_count,
        b.duplicate_count,b.synced_version,b.incident_sequence,b.created_at,
        (SELECT COUNT(*) FROM handoff_item AS i WHERE i.batch_id=b.batch_id AND i.recheck_state='pending') AS pending_count,
        (SELECT COUNT(*) FROM handoff_item AS i WHERE i.batch_id=b.batch_id AND i.recheck_state='completed') AS completed_count
        FROM handoff_batch AS b WHERE (? IS NULL OR b.batch_id<?)
        ORDER BY b.batch_id DESC LIMIT ?''', (before, before, limit + 1)).fetchall()
    batches = [dict(row) for row in rows[:limit]]
    return {'batches': batches, 'next_before': batches[-1]['batch_id'] if len(rows) > limit else None}


def recheck_queue(db, data):
    before = data.get('before')
    if before is not None:
        journal.identifier(before, 'before')
    limit = journal.integer(data.get('limit', 50), 1, 150, 'limit')
    rows = db.execute('''SELECT i.batch_id,i.item_key,i.ordinal,i.query,i.device_version,
        i.device_outcome,i.current_version,i.current_outcome,i.reason,i.reason_detail,
        b.crew,b.device,b.created_at AS batch_created_at
        FROM handoff_item AS i JOIN handoff_batch AS b ON b.batch_id=i.batch_id
        WHERE i.recheck_state='pending' AND (? IS NULL OR i.batch_id<?)
        ORDER BY i.batch_id DESC, i.ordinal ASC LIMIT ?''', (before, before, limit + 1)).fetchall()
    items = []
    for row in rows[:limit]:
        item = dict(row)
        item['query'] = json.loads(item['query'])
        items.append(item)
    return {'pending': items, 'items': items,
            'next_before': items[-1]['batch_id'] if len(rows) > limit else None}


def _normalize_verdict(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('verdict must be one of cleared or blocked')
    verdict = RECHECK_VERDICTS.get(value.strip().lower())
    if verdict is None:
        raise ValueError('verdict must be cleared (re-inspected pass) or blocked (closure confirmed)')
    return verdict


def complete(db, data):
    batch_id = _batch_id(data)
    item_key = _item_key(data)
    if item_key is None:
        raise ValueError('complete-handoff-recheck needs the item identifier')
    operator = journal.identifier(data.get('operator'), 'operator')
    note = journal.text(data.get('note', 'Field re-inspection completed'), 'note', 300)
    verdict = _normalize_verdict(data.get('verdict'))

    batch = _load_batch(db, batch_id)
    item = db.execute('SELECT * FROM handoff_item WHERE batch_id=? AND item_key=?',
                      (batch_id, item_key)).fetchone()
    if item is None:
        raise ServiceError(404, 'handoff_item_unknown',
                           f'Batch {batch_id} has no item {item_key}')
    if item['recheck_state'] == NOT_REQUIRED:
        raise ServiceError(409, 'recheck_not_open',
                           'This item was released at handoff and is not on the pending recheck list')

    current_version = journal.current(db)
    watermark = withdrawals.sequence(db)
    expected_version = data.get('expected_version')
    if expected_version is not None:
        journal.integer(expected_version, 1, journal.MAX_SEQUENCE, 'expected_version')
        if expected_version != current_version:
            raise ServiceError(409, 'stale_handoff_evidence',
                               'Recheck must reference the current release version')
    expected_incidents = data.get('expected_incident_sequence')
    if expected_incidents is not None:
        journal.integer(expected_incidents, 0, journal.MAX_SEQUENCE, 'expected_incident_sequence')
        if expected_incidents != watermark:
            raise ServiceError(409, 'stale_handoff_evidence',
                               'Recheck must reference the latest incident sequence')
    checked_version = expected_version if expected_version is not None else current_version
    checked_incidents = expected_incidents if expected_incidents is not None else watermark

    live = decisions.live_search(db, json.loads(item['query']))
    signature = decisions.sign(live)

    if item['recheck_state'] == COMPLETED:
        event = db.execute('''SELECT ordinal,operator,verdict,note FROM handoff_recheck_event
            WHERE batch_id=? AND item_key=? ORDER BY ordinal DESC LIMIT 1''',
                           (batch_id, item_key)).fetchone()
        if event is not None and (event['operator'], event['verdict'], event['note']) == (operator, verdict, note):
            manifest = build_manifest(db, batch_id)
            return {'batch': batch_id, 'batch_id': batch_id, 'item': item_key, 'item_key': item_key,
                    'ordinal': event['ordinal'], 'verdict': verdict,
                    'status': COMPLETED,
                    'recheck_state': COMPLETED, 'state': _effective_state(item),
                    'batch_status': manifest['status'], 'pending_keys': manifest['recheck_keys'],
                    'release_keys': manifest['release_keys'], 'blocked_keys': manifest['blocked_keys'],
                    'manifest': manifest, 'replayed': True}
        raise ServiceError(409, 'recheck_already_completed',
                           'This item already completed re-inspection; it cannot return to the pending list')

    ordinal = db.execute('''SELECT COALESCE(MAX(ordinal),0)+1 FROM handoff_recheck_event
        WHERE batch_id=? AND item_key=?''', (batch_id, item_key)).fetchone()[0]
    db.execute('''INSERT INTO handoff_recheck_event(batch_id,item_key,ordinal,operator,verdict,note,
        checked_version,checked_incidents,checked_signature)
        VALUES(?,?,?,?,?,?,?,?,?)''',
               (batch_id, item_key, ordinal, operator, verdict, note,
                checked_version, checked_incidents, signature))
    updated = db.execute('''UPDATE handoff_item SET recheck_state=?,recheck_verdict=?,recheck_operator=?,
        recheck_note=?,recheck_version=?,recheck_incidents=?,recheck_signature=?,
        rechecked_at=CURRENT_TIMESTAMP
        WHERE batch_id=? AND item_key=? AND recheck_state=?''',
                        (COMPLETED, verdict, operator, note, checked_version, checked_incidents,
                         signature, batch_id, item_key, PENDING)).rowcount
    if updated != 1:
        raise ServiceError(409, 'recheck_state_conflict', 'The item state changed before completion')

    manifest = build_manifest(db, batch_id)
    return {'batch': batch_id, 'batch_id': batch_id, 'item': item_key, 'item_key': item_key,
            'ordinal': ordinal, 'verdict': verdict, 'status': COMPLETED,
            'recheck_state': COMPLETED,
            'state': 'recheck_cleared' if verdict == 'cleared' else 'recheck_blocked',
            'current_outcome': live['outcome'], 'current_version': live['version'],
            'batch_status': manifest['status'], 'pending_keys': manifest['recheck_keys'],
            'release_keys': manifest['release_keys'], 'blocked_keys': manifest['blocked_keys'],
            'manifest': manifest, 'replayed': False}


# Descriptive aliases for direct domain use and alternate action wiring.
submit_batch = submit
read_manifest = read
complete_recheck = complete
handoff_queue = recheck_queue
