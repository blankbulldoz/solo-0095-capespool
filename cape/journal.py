import json
import time


def event(db, name, generation, **details):
    db.execute('INSERT INTO event(event,generation,recorded,details) VALUES (?,?,?,?)',
               (name, generation, time.time(), json.dumps(details)))


def recent(db):
    return [dict(row) | {'details': json.loads(row['details'])} for row in
            db.execute('SELECT * FROM event ORDER BY id DESC LIMIT 24')]
