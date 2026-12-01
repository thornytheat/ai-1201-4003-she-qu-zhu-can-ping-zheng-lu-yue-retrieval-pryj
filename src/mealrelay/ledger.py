from contextlib import contextmanager
from pathlib import Path
import sqlite3
import json
import time

from .domain import (MealShiftView, InputError, RevisionConflict, CounterRevision,
                     canonical, fingerprint, integer, CounterListing, live)
from .operations.contracts import menu_digest


class CanteenJournal:
    """Temporal tables identify revisions by the release that wrote them."""

    def __init__(self, path):
        self.database = Path(path)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as cursor:
            cursor.execute('PRAGMA journal_mode = WAL')
            cursor.executescript('''
                CREATE TABLE IF NOT EXISTS notices(revision INTEGER PRIMARY KEY, opened INTEGER NOT NULL,
                    view_id INTEGER NOT NULL, notice TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS editions(view_id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attributes(view_id INTEGER, name TEXT, contents TEXT NOT NULL,
                    PRIMARY KEY(view_id,name), FOREIGN KEY(view_id) REFERENCES editions(view_id));
                CREATE TABLE IF NOT EXISTS deliverables(token TEXT, viewer TEXT, content TEXT NOT NULL,
                    PRIMARY KEY(token,viewer));
                CREATE TABLE IF NOT EXISTS topics(viewer TEXT, dialog TEXT, revision INTEGER, permissions TEXT,
                    message INTEGER, subject TEXT, PRIMARY KEY(viewer,dialog));
                CREATE TABLE IF NOT EXISTS rollback_requests(request_key TEXT PRIMARY KEY, request_at INTEGER NOT NULL,
                    cursor INTEGER NOT NULL, generation INTEGER NOT NULL, digest TEXT NOT NULL,
                    response TEXT NOT NULL, created_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS operational_events(event_id TEXT PRIMARY KEY, kind TEXT NOT NULL,
                    stall TEXT NOT NULL, at INTEGER NOT NULL, payload TEXT NOT NULL, ingested_at INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS time_order ON notices(opened,revision);
                CREATE INDEX IF NOT EXISTS op_events_time ON operational_events(at);
            ''')

    @contextmanager
    def connect(self):
        handle = sqlite3.connect(self.database,isolation_level=None,timeout=8)
        handle.execute('PRAGMA foreign_keys = ON')
        try:
            yield handle
        finally:
            handle.close()

    @contextmanager
    def session(self, write=False):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN DEFERRED')
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    def head(self, db):
        return db.execute('SELECT revision,opened,view_id,notice FROM notices ORDER BY revision DESC LIMIT 1').fetchone()

    def document(self,db,view):
        checks = db.execute('SELECT fingerprint FROM editions WHERE view_id=?',(view,)).fetchone()
        if checks is None:
            raise InputError('unknown edition')
        contents = db.execute('SELECT name,contents FROM attributes WHERE view_id=?',(view,))
        return checks[0],{name:json.loads(body) for name,body in contents}

    @contextmanager
    def next_release(self, expected, starts):
        integer(expected,'expected release number')
        integer(starts,'release timestamp')
        with self.session(write=True) as db:
            previous = self.head(db)
            cursor = previous[0] if previous else 0
            if cursor != expected:
                raise RevisionConflict(f'expected cursor {expected}, current {cursor}')
            if previous and starts < previous[1]:
                raise InputError('new publication precedes current activation')
            yield db,cursor+1,previous

    def publish(self, expected, at, mutate):
        with self.next_release(expected,at) as (db,point,last):
            inherited = self.document(db,last[2])[1] if last else {}
            proposed = mutate(inherited)
            try:
                hashed = fingerprint(proposed)
                columns = [(point,name,canonical(body)) for name,body in proposed.items()]
            except (ValueError,TypeError) as error:
                raise InputError('publication attributes cannot be persisted') from error
            db.execute('INSERT INTO editions VALUES (?,?)',(point,hashed))
            db.executemany('INSERT INTO attributes VALUES (?,?,?)',columns)
            db.execute("INSERT INTO notices VALUES (?,?,?,'publish')",(point,at,point))
            return MealShiftView(CounterRevision(point,point,hashed),proposed)

    def rollback(self, expected, at, target):
        integer(target,'source revision',1)
        with self.next_release(expected,at) as (db,update,_):
            if target >= update:
                raise InputError('cannot select a future snapshot')
            digest, data = self.document(db,target)
            db.execute("INSERT INTO notices VALUES (?,?,?,'restore')",(update,at,target))
            return MealShiftView(CounterRevision(update,target,digest),data)

    @staticmethod
    def _insert_operational(db, event, moment):
        payload = canonical(event)
        existing = db.execute('SELECT payload FROM operational_events WHERE event_id=?',
                              (event['id'],)).fetchone()
        if existing is not None:
            if canonical(json.loads(existing[0])) != payload:
                raise InputError(f"confirmation {event['id']} was already recorded with different content")
            return 'duplicate'
        db.execute('INSERT INTO operational_events VALUES (?,?,?,?,?,?)',
                   (event['id'], event['kind'], event['stall'], int(event['at']), payload, moment))
        return 'inserted'

    def add_operational_events(self, events, ingested_at=None):
        moment = int(ingested_at if ingested_at is not None else time.time())
        summary = {'recorded': 0, 'duplicates': 0}
        with self.session(write=True) as db:
            for event in events:
                outcome = self._insert_operational(db, event, moment)
                summary['duplicates' if outcome == 'duplicate' else 'recorded'] += 1
        summary['total'] = self.count_operational_events()
        return summary

    def count_operational_events(self):
        with self.connect() as db:
            return db.execute('SELECT COUNT(*) FROM operational_events').fetchone()[0]

    def operational_conflict(self, events):
        """Return the first confirmation id already stored with other content."""
        with self.connect() as db:
            for event in events:
                row = db.execute('SELECT payload FROM operational_events WHERE event_id=?',
                                 (event['id'],)).fetchone()
                if row is not None and canonical(json.loads(row[0])) != canonical(event):
                    return event['id']
        return None

    def operational_events(self, as_of=None):
        with self.session() as db:
            if as_of is None:
                rows = db.execute('SELECT payload FROM operational_events ORDER BY at ASC, rowid ASC').fetchall()
            else:
                rows = db.execute('SELECT payload FROM operational_events WHERE at<=? '
                                  'ORDER BY at ASC, rowid ASC', (int(as_of),)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def find_verified_card(self, stall, digest, at):
        """Find a live card in any published edition whose menu matches digest."""
        with self.session() as db:
            return self._find_verified_card_on(db, stall, digest, at)

    @staticmethod
    def _find_verified_card_on(db, stall, digest, at):
        rows = db.execute("SELECT view_id, contents FROM attributes WHERE name='records' ORDER BY view_id DESC").fetchall()
        for view_id, body in rows:
            try:
                cards = json.loads(body)
            except (ValueError, TypeError):
                continue
            if not isinstance(cards, list):
                continue
            for row in cards:
                if not isinstance(row, dict) or str(row.get('id', '')).strip() != stall:
                    continue
                try:
                    card = CounterListing.parse(row)
                except InputError:
                    continue
                if menu_digest(card) == digest and live(card, int(at)):
                    found = dict(row)
                    found['_edition'] = view_id
                    return found
        return None

    def rollback_request(self, request_key, expected, at, target, confirmations=(), ingested_at=None):
        """Idempotent rollback entry.

        A retry with the same ``request_key`` returns the originally stored
        receipt and writes neither a notice nor confirmation rows.  New
        confirmations carried by the request are persisted in the same write
        transaction as the restore.
        """
        from .operations.service import evaluate_confirmations

        integer(expected, 'expected release number')
        integer(at, 'release timestamp')
        integer(target, 'source revision', 1)
        moment = int(ingested_at if ingested_at is not None else at)
        with self.session(write=True) as db:
            cached = db.execute('SELECT response FROM rollback_requests WHERE request_key=?',
                                (request_key,)).fetchone()
            if cached is not None:
                return json.loads(cached[0]), True

            previous = self.head(db)
            cursor = previous[0] if previous else 0
            if cursor != expected:
                raise RevisionConflict(f'expected cursor {expected}, current {cursor}')
            if previous and at < previous[1]:
                raise InputError('new publication precedes current activation')
            update = cursor + 1
            if target >= update:
                raise InputError('cannot select a future snapshot')
            digest, data = self.document(db, target)

            for event in confirmations:
                self._insert_operational(db, event, moment)

            db.execute("INSERT INTO notices VALUES (?,?,?,'restore')", (update, at, target))
            events = [json.loads(row[0]) for row in db.execute(
                'SELECT payload FROM operational_events ORDER BY at ASC, rowid ASC')]
            projected, denials, verdicts, identity, _active = evaluate_confirmations(
                data, events, at,
                card_resolver=lambda stall, binding, point: self._find_verified_card_on(db, stall, binding, point))
            response = {
                'cursor': update,
                'generation': target,
                'digest': digest,
                'operation_identity': identity,
                'confirmations': list(verdicts),
                'operation_denials': denials,
            }
            encoded = canonical(response)
            db.execute('INSERT INTO rollback_requests VALUES (?,?,?,?,?,?,?)',
                       (request_key, at, update, target, digest, encoded, moment))
            return response, False

    def frame(self, as_of):
        with self.session() as db:
            notice = db.execute('''SELECT revision,view_id FROM notices WHERE opened<=?
                ORDER BY opened DESC,revision DESC LIMIT 1''',(as_of,)).fetchone()
            previous = self.head(db)
            serial = previous[0] if previous else 0
            if not notice:
                return MealShiftView(CounterRevision(0,0,fingerprint({})),{}),serial
            cursor,generation = notice
            sha,records = self.document(db,generation)
            return MealShiftView(CounterRevision(cursor,generation,sha),records),serial

    def status(self):
        with self.connect() as db:
            prior = self.head(db)
        keys = ('cursor','effective','generation','operation')
        return {'status':'ready'} | dict(zip(keys,prior or (0,None,0,None)))

    def timeline(self):
        with self.connect() as db:
            lookup = db.execute('SELECT revision,opened,view_id,notice FROM notices ORDER BY revision DESC LIMIT 50')
            return [dict(cursor=n,at=moment,generation=version,operation=reason) for n,moment,version,reason in lookup]

    def contextual_hint(self, actor, session, turn, cursor, visibility):
        with self.connect() as db:
            latest = db.execute('SELECT revision,permissions,message,subject FROM topics WHERE viewer=? AND dialog=?',
                                (actor,session)).fetchone()
        if latest is None:
            return ''
        release, scope, ordinal, phrase = latest
        return phrase if release==cursor and scope==visibility and ordinal+1==turn else ''

    def record(self, actor, request, service_revision, reply, conversation=None):
        with self.session(write=True) as db:
            sql = 'SELECT content FROM deliverables WHERE token=? AND viewer=?'
            capture = db.execute(sql,(request,actor)).fetchone()
            if capture:
                return json.loads(capture[0])
            encoded = canonical(reply)
            db.execute('INSERT INTO deliverables VALUES (?,?,?)',(request,actor,encoded))
            head = self.head(db)
            if conversation is None or head is None or head[0]!=service_revision.cursor:
                return json.loads(encoded)
            session, turn, scope, anchor = conversation
            old = db.execute('SELECT revision,message FROM topics WHERE viewer=? AND dialog=?',(actor,session)).fetchone()
            if old is None or (service_revision.cursor,turn)>old:
                db.execute('REPLACE INTO topics VALUES (?,?,?,?,?,?)',(actor,session,service_revision.cursor,scope,turn,anchor))
            return json.loads(encoded)
