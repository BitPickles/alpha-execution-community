"""Atomic, single-plan storage used only by the isolated lab."""
import json
from pathlib import Path
import sqlite3


_APPLICATION_ID = 0x544C4142


class Store:
    def __init__(self, path, *, application_id=_APPLICATION_ID, initial=None):
        self.path = Path(path)
        self.application_id = application_id
        self.initial = {'plan': None, 'history': [], 'events': []} if initial is None else initial
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.change(lambda _state: None)

    def change(self, mutate):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        try:
            db.execute('BEGIN IMMEDIATE')
            app_id = db.execute('PRAGMA application_id').fetchone()[0]
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if app_id == 0 and not tables:
                db.execute(f'PRAGMA application_id={self.application_id}')
                db.execute('CREATE TABLE plan_lab (slot INTEGER PRIMARY KEY CHECK(slot=1), state TEXT NOT NULL)')
                db.execute('INSERT INTO plan_lab VALUES(1,?)', (json.dumps(self.initial, allow_nan=False),))
            elif app_id != self.application_id or tables != [('plan_lab',)]:
                raise ValueError('只能打开双腿离线实验室的专用账本')
            raw = db.execute('SELECT state FROM plan_lab WHERE slot=1').fetchone()[0]
            state = json.loads(raw)
            result = mutate(state)
            changed = json.dumps(state, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            if changed != raw:
                db.execute('UPDATE plan_lab SET state=? WHERE slot=1', (changed,))
            db.commit()
            return result
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def read(self):
        db = sqlite3.connect(self.path.absolute().as_uri() + '?mode=ro', uri=True, timeout=5)
        try:
            app_id = db.execute('PRAGMA application_id').fetchone()[0]
            if app_id != self.application_id:
                raise ValueError('只能打开双腿离线实验室的专用账本')
            row = db.execute('SELECT state FROM plan_lab WHERE slot=1').fetchone()
            if row is None:
                raise ValueError('双腿计划账本缺少状态记录')
            return json.loads(row[0])
        finally:
            db.close()
