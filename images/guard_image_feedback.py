"""Store only scoped and explicitly confirmed image corrections."""
from contextlib import contextmanager, closing
import sqlite3
import time

DAY = 86400


class ImageFeedback:
    def __init__(self, directory):
        self.path = directory / "image_feedback.sqlite3" if directory else None

    @contextmanager
    def connect(self):
        if self.path is None:
            raise OSError("image_feedback_directory_unavailable")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS feedback (
                key TEXT PRIMARY KEY, scope TEXT NOT NULL, source TEXT NOT NULL,
                kind TEXT NOT NULL, model TEXT NOT NULL, scene TEXT NOT NULL,
                version TEXT NOT NULL, created REAL NOT NULL, correction TEXT DEFAULT '',
                successor TEXT DEFAULT '', confirmed REAL, invalidated INTEGER DEFAULT 0)""")
            db.execute("CREATE INDEX IF NOT EXISTS feedback_scope ON feedback(scope,model,scene,version)")
            db.execute("DELETE FROM feedback WHERE (confirmed IS NULL AND created<?) OR confirmed<?",
                       (time.time() - 7 * DAY, time.time() - 30 * DAY))
            yield db

    def add(self, key, scope, source, kind, model, scene, version):
        with self.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO feedback(key,scope,source,kind,model,scene,version,created) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (key, scope, source, kind, model, scene, version, time.time())).rowcount
            if inserted:
                # A new defect reported on a successful successor disproves that repair.
                db.execute("UPDATE feedback SET invalidated=1 WHERE scope=? AND successor=?",
                           (scope, source))
            return bool(inserted)

    def link(self, key, successor, correction, model, scene, version):
        if not correction:
            return
        with self.connect() as db:
            db.execute("UPDATE feedback SET successor=?,correction=?,model=?,scene=?,version=? "
                       "WHERE key=? AND successor=''",
                       (successor, correction, model, scene, version, key))

    def confirm(self, scope, successor, version):
        with self.connect() as db:
            row = db.execute("SELECT key,model,scene,confirmed FROM feedback WHERE scope=? "
                             "AND successor=? AND version=? AND correction!='' AND invalidated=0",
                             (scope, successor, version)).fetchone()
            if not row:
                return False
            key, model, scene, confirmed = row
            if confirmed is None:
                db.execute("UPDATE feedback SET confirmed=? WHERE key=?", (time.time(), key))
            db.execute("DELETE FROM feedback WHERE scope=? AND model=? AND scene=? AND confirmed IS NOT NULL "
                       "AND key NOT IN (SELECT key FROM feedback WHERE scope=? AND model=? AND scene=? "
                       "AND confirmed IS NOT NULL ORDER BY confirmed DESC LIMIT 20)",
                       (scope, model, scene, scope, model, scene))
            return True

    def learned(self, scope, model, scene, version):
        if not self.path or not self.path.exists() or not scope or not scene:
            return []
        with self.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT DISTINCT correction FROM feedback WHERE scope=? AND model=? AND scene=? AND version=? "
                "AND confirmed IS NOT NULL AND invalidated=0 ORDER BY confirmed DESC LIMIT 3",
                (scope, model, scene, version))]
