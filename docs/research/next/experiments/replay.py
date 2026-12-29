"""A single synthetic job. Run with assertions enabled. No external actions."""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def claim(db, expected_epoch, key, owner):
    """Caller owns the transaction. An unresolved intent retains ownership."""
    changed = db.execute("""
        UPDATE job SET epoch = epoch + 1, tested = NULL
        WHERE epoch = ? AND NOT EXISTS (SELECT 1 FROM run WHERE id = ?)
          AND NOT EXISTS (SELECT 1 FROM run WHERE run.epoch = job.epoch
                          AND state IN ('intent', 'running'))
    """, (expected_epoch, key)).rowcount
    if changed:
        db.execute("INSERT INTO run VALUES (?, ?, ?, 'intent')",
                   (expected_epoch + 1, key, owner))
    return changed


def reconcile(db, key):
    return db.execute("""
        UPDATE run SET state = 'running' WHERE id = ? AND state = 'intent'
        AND EXISTS (SELECT 1 FROM fake_receipt WHERE id = run.id)
    """, (key,)).rowcount


def finish(db, epoch, status):
    """Simulated turn/completed. The status field matters."""
    assert status in ('completed', 'failed', 'interrupted')
    return db.execute("""
        UPDATE run SET state = ? WHERE epoch = ? AND state = 'running'
        AND epoch = (SELECT epoch FROM job)
    """, (status, epoch)).rowcount


def test_passed(db, epoch, revision):
    return db.execute("""
        UPDATE job SET tested = rev WHERE epoch = ? AND rev = ?
        AND EXISTS (SELECT 1 FROM run WHERE run.epoch = job.epoch
                    AND state = 'completed')
    """, (epoch, revision)).rowcount


def ready(db):
    return db.execute("""
        SELECT EXISTS (SELECT 1 FROM job JOIN run USING (epoch)
                       WHERE state = 'completed' AND tested = rev)
    """).fetchone()[0]


def main(path):
    with closing(sqlite3.connect(path, timeout=0, autocommit=False)) as a, \
            closing(sqlite3.connect(path, timeout=0, autocommit=False)) as b:
        a.executescript("""
            CREATE TABLE job (epoch INTEGER, rev TEXT, tested TEXT);
            INSERT INTO job VALUES (0, 'r1', NULL);
            CREATE TABLE run (epoch INTEGER PRIMARY KEY, id TEXT UNIQUE,
                              owner TEXT, state TEXT);
            CREATE TABLE fake_receipt (id TEXT);
        """)
        a.commit()  # Make the schema visible before the two writers contend.
        with a:
            assert claim(a, 0, 'k1', 'agent-A') == 1
            try:
                with b:
                    claim(b, 0, 'k2', 'agent-B')
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            else:
                raise AssertionError('second writer did not encounter SQLITE_BUSY')
        with b:
            assert claim(b, 0, 'k2', 'agent-B') == 0
        print('PASS 1  write conflict, one owner')
        with a:
            # The mock accepted a request. The caller never received its reply.
            a.execute("INSERT INTO fake_receipt VALUES ('k1')")

    with closing(sqlite3.connect(path, autocommit=False)) as db, db:
        assert db.execute('SELECT owner, state FROM run').fetchall() == [
            ('agent-A', 'intent')]
        assert claim(db, 1, 'k2', 'agent-B') == 0
        assert reconcile(db, 'k1') == 1
        assert reconcile(db, 'k1') == 0
        assert db.execute('SELECT count(*) FROM fake_receipt').fetchone() == (1,)
        print('PASS 2  recovery by receipt, no new attempt')

        assert claim(db, 1, 'k2', 'agent-B') == 0
        assert finish(db, 1, 'interrupted') == 1
        assert test_passed(db, 1, 'r1') == 0 and not ready(db)
        assert finish(db, 1, 'interrupted') == 0
        assert finish(db, 1, 'completed') == 0
        assert claim(db, 1, 'k1', 'agent-A') == 0
        assert claim(db, 0, 'k2', 'agent-B') == 0
        print('PASS 3  interrupted, duplicate event and request rejected')

        assert claim(db, 1, 'k2', 'agent-B') == 1
        assert reconcile(db, 'k2') == 0
        assert claim(db, 2, 'k3', 'human') == 0
        db.execute("INSERT INTO fake_receipt VALUES ('k2')")
        assert reconcile(db, 'k2') == 1
        assert finish(db, 2, 'failed') == 1
        assert test_passed(db, 2, 'r1') == 0 and not ready(db)
        print('PASS 4  failed turn cannot qualify')

        assert claim(db, 2, 'k3', 'human') == 1
        db.execute("INSERT INTO fake_receipt VALUES ('k3')")
        assert reconcile(db, 'k3') == 1
        assert db.execute('SELECT owner FROM run JOIN job USING (epoch)').fetchone() == ('human',)
        assert finish(db, 3, 'completed') == 1 and not ready(db)
        print('PASS 5  handoff, completion alone is insufficient')

        assert test_passed(db, 1, 'r1') == 0 and not ready(db)
        assert test_passed(db, 3, 'r1') == 1 and ready(db)
        print('PASS 6  stale owner rejected, current check accepted')

        db.execute("UPDATE job SET rev = 'r2'")
        assert not ready(db) and test_passed(db, 3, 'r1') == 0
        assert test_passed(db, 3, 'r2') == 1 and ready(db)
        print('PASS 7  revision change invalidates prior check')


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Run without -O. This test requires assert statements.')
    print('Python', sys.version.split()[0], 'SQLite', sqlite3.sqlite_version)
    with TemporaryDirectory(dir=Path.cwd()) as root:
        main(Path(root) / 'toy.sqlite')
    assert not Path(root).exists()
    print('PASS  temporary directory removed')
