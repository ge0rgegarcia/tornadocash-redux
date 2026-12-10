from contextlib import closing
from hexbytes import HexBytes
from pathlib import Path
from unittest.mock import Mock
import pytest
import sqlite3
import subprocess
import sys

from blockchain.database import SQLite, indexed, read_connection
from blockchain.sync import EventDeposit, EventWithdraw
from util.executor import Job
from util.mytype import ChainID, Symbol, TornadoUnit
import config


def test_inspection_failure_checkpoints_committed_wal_after_process_exit(tmp_path: Path) -> None:
    path = tmp_path / 'interrupted.sqlite'
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        writer.execute('CREATE TABLE records(value INTEGER)')
    # Leave a committed row in WAL without running SQLite's last-close cleanup.
    subprocess.run([sys.executable, '-c', """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('INSERT INTO records VALUES (42)')
db.commit()
os._exit(0)
""", str(path)], check=True)
    wal = Path(str(path) + '-wal')
    shm = Path(str(path) + '-shm')
    assert wal.stat().st_size > 32
    with pytest.raises(KeyboardInterrupt):
        with read_connection(path) as reader:
            reader.execute('BEGIN')
            assert reader.execute('SELECT value FROM records').fetchall() == [(42,)]
            with pytest.raises(sqlite3.OperationalError):
                reader.execute('DELETE FROM records')
            raise KeyboardInterrupt
    assert not wal.exists() and not shm.exists()
    with read_connection(path) as reader:
        assert reader.execute('PRAGMA journal_mode').fetchone() == ('wal',)
        assert reader.execute('SELECT value FROM records').fetchall() == [(42,)]


def test_inspection_close_respects_active_writer(tmp_path: Path) -> None:
    path = tmp_path / 'shared.sqlite'
    wal = Path(str(path) + '-wal')
    shm = Path(str(path) + '-shm')
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE records(value INTEGER)')
        writer.execute('INSERT INTO records VALUES (1)')
        writer.commit()
        with read_connection(path) as reader:
            reader.execute('BEGIN')
            assert reader.execute('SELECT value FROM records').fetchall() == [(1,)]
            writer.execute('INSERT INTO records VALUES (2)')
            writer.commit()
            assert reader.execute('SELECT value FROM records').fetchall() == [(1,)]
        assert wal.exists() and shm.exists()
        writer.execute('INSERT INTO records VALUES (3)')
        writer.commit()
    assert not wal.exists() and not shm.exists()
    with read_connection(path) as reader:
        assert reader.execute('SELECT SUM(value) FROM records').fetchone() == (6,)


def test_inspection_falls_back_to_readonly_and_never_creates_a_file(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / 'read only #1.sqlite'
    with pytest.raises(sqlite3.OperationalError):
        with read_connection(path):
            pytest.fail('Missing database was created')
    assert not list(tmp_path.iterdir())
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE records(value INTEGER)')
    connect = sqlite3.connect
    modes = []

    def readonly(database, **kwargs):
        modes.append(database.split('?mode=')[-1])
        if modes[-1] == 'rw':
            raise sqlite3.OperationalError('permission denied')
        return connect(database, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', readonly)
    with read_connection(path) as reader:
        assert reader.execute('SELECT COUNT(*) FROM records').fetchone() == (0,)
        with pytest.raises(sqlite3.OperationalError):
            reader.execute('INSERT INTO records VALUES (1)')
    assert modes == ['rw', 'ro']


def test_event_counts_use_persisted_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain, symbol, unit = ChainID.SEPOLIA, Symbol.ETH, TornadoUnit.UNIT_0_1
    monkeypatch.setitem(config.DATABASE_PATHS[chain][symbol], unit, str(tmp_path / 'events.sqlite'))
    db: SQLite = SQLite()
    try:
        assert db.open(chain, symbol, unit)
        assert db.get_event_counts() == (0, 0)
        checkpoint: int = db.get_latest_block_number()
        deposit   : EventDeposit  = EventDeposit(1, checkpoint + 1, HexBytes('01' * 32), HexBytes('02' * 32), 0)
        withdrawal: EventWithdraw = EventWithdraw(checkpoint + 2, HexBytes('03' * 32), HexBytes('04' * 32), '0x' + '00' * 20, 0)
        assert db.add_synchronized(checkpoint + 2, [deposit], [withdrawal])
        assert db.get_event_counts() == (1, 1)
        # Re-reading a block must not inflate the UI's historical totals.
        assert db.add_synchronized(checkpoint + 2, [deposit], [withdrawal])
        assert db.get_event_counts() == (1, 1)
        assert db.get_unspent_count() == 0
        assert db.check_integrity()
    finally:
        db.close()


@pytest.fixture
def opened_database(tmp_path: Path):
    path: Path = tmp_path / 'events.sqlite'
    db  : SQLite = SQLite()
    assert db.open(ChainID.SEPOLIA, Symbol.ETH, TornadoUnit.UNIT_0_1, path=str(path))
    assert db.check_integrity()
    try:
        yield db, path, db.get_latest_block_number()
    finally:
        if db.opened:
            db.close()


def deposit(leaf: int, block: int) -> EventDeposit:
    return EventDeposit(block, block, HexBytes((leaf + 1).to_bytes(32, 'big')), HexBytes((leaf + 100).to_bytes(32, 'big')), leaf)


def withdrawal(block: int, nullifier: int = 1) -> EventWithdraw:
    return EventWithdraw(block, HexBytes((nullifier + 200).to_bytes(32, 'big')), HexBytes(nullifier.to_bytes(32, 'big')), '0x' + 'ab' * 20, 0)


def test_deposit_gap_rolls_back_the_entire_batch(opened_database) -> None:
    db, _, checkpoint = opened_database
    assert not db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1), deposit(2, checkpoint + 1)], [])
    assert db.get_event_counts() == (0, 0)
    assert db.get_latest_block_number() == checkpoint
    assert db.get_unspent_count() == 0
    assert db.check_integrity()


def test_late_conflict_rolls_back_deposit_and_state(opened_database) -> None:
    db, _, checkpoint = opened_database
    existing: EventWithdraw = withdrawal(checkpoint + 1)
    assert db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1)], [existing])
    conflicting: EventWithdraw = withdrawal(checkpoint + 1)
    conflicting.fee = 1
    assert not db.add_synchronized(checkpoint + 2, [deposit(1, checkpoint + 2)], [conflicting])
    assert db.get_event_counts() == (1, 1)
    assert db.get_latest_block_number() == checkpoint + 1
    assert db.get_latest_leaf_index() == 0
    assert db.get_unspent_count() == 0


def test_exact_duplicate_in_a_batch_does_not_inflate_counts(opened_database) -> None:
    db, _, checkpoint = opened_database
    item: EventDeposit = deposit(0, checkpoint + 1)
    assert db.add_synchronized(checkpoint + 1, [item, item], [])
    assert db.get_event_counts() == (1, 0)
    assert db.get_unspent_count() == 1
    assert db.check_integrity()


def test_conflicting_deposit_leaf_is_rejected(opened_database) -> None:
    db, _, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1)], [])
    conflict: EventDeposit = deposit(0, checkpoint + 1)
    conflict.commitment = HexBytes('ff' * 32)
    assert not db.add_synchronized(checkpoint + 2, [conflict], [])
    assert db.get_event_counts() == (1, 0)
    assert db.get_latest_block_number() == checkpoint + 1


def test_new_history_before_the_cursor_is_rejected(opened_database) -> None:
    db, _, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 2, [deposit(0, checkpoint + 2)], [])
    assert not db.add_synchronized(checkpoint + 3, [deposit(1, checkpoint + 1)], [])
    assert db.get_latest_block_number() == checkpoint + 2
    assert db.get_event_counts() == (1, 0)


def test_event_outside_the_saved_interval_is_rejected(opened_database) -> None:
    db, _, checkpoint = opened_database
    assert not db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 2)], [])
    assert db.get_latest_block_number() == checkpoint
    assert db.get_event_counts() == (0, 0)


def test_withdrawals_cannot_make_the_balance_negative(opened_database) -> None:
    db, _, checkpoint = opened_database
    assert not db.add_synchronized(checkpoint + 1, [], [withdrawal(checkpoint + 1)])
    assert db.get_event_counts() == (0, 0)
    assert db.get_latest_block_number() == checkpoint


@pytest.mark.parametrize('statement', [
    'UPDATE t_info SET unspent_count = 0',
    'UPDATE t_info SET latest_leaf_index = 1',
    'UPDATE t_info SET latest_blk_num = 0',
    'UPDATE t_event_deposit SET leaf_index = 1',
])
@pytest.mark.parametrize('full', [False, True])
def test_integrity_rejects_inconsistent_history(opened_database, statement: str, full: bool) -> None:
    db, path, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1)], [])
    with sqlite3.connect(path) as connection:
        connection.execute(statement)
    assert not db.check_integrity(full=full)
    assert not db.add_synchronized(checkpoint + 2, [], [])


def test_close_releases_connection_even_if_cursor_close_fails(opened_database) -> None:
    db, path, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1)], [])
    connection = db.connection = Mock(wraps=db.connection)
    db.cursor = Mock(close=Mock(side_effect=sqlite3.ProgrammingError('cursor close failed')))
    db.close()
    assert not db.opened and db.taskq.worker is None
    assert not Path(str(path) + '-wal').exists() and not Path(str(path) + '-shm').exists()
    connection.close.assert_called_once_with()


def test_duplicate_history_cannot_open_and_leaks_no_worker(tmp_path: Path) -> None:
    path: Path = tmp_path / 'duplicate.sqlite'
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute('CREATE TABLE t_event_deposit(timestamp INTEGER, blk_num INTEGER, tx_hash TEXT, commitment TEXT, leaf_index INTEGER)')
        connection.executemany('INSERT INTO t_event_deposit VALUES (?, ?, ?, ?, ?)', [(1, 1, 'a', 'a', 0), (2, 2, 'b', 'b', 0)])
    db: SQLite = SQLite()
    assert not db.open(ChainID.SEPOLIA, Symbol.ETH, TornadoUnit.UNIT_0_1, path=str(path))
    assert not db.opened
    assert db.connection is None
    assert db.taskq.worker is None
    assert not Path(str(path) + '-wal').exists()
    assert not Path(str(path) + '-shm').exists()
    with read_connection(path) as reader:
        assert reader.execute('SELECT COUNT(*) FROM t_event_deposit').fetchone() == (2,)
        assert reader.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [('t_event_deposit',)]


def test_sync_rejects_a_refused_write_without_advancing_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain : ChainID     = ChainID.SEPOLIA
    symbol: Symbol      = Symbol.ETH
    unit  : TornadoUnit = TornadoUnit.UNIT_0_1
    monkeypatch.setitem(config.DATABASE_PATHS[chain][symbol], unit, str(tmp_path / 'events.sqlite'))
    db: SQLite = SQLite()
    try:
        assert db.open(chain, symbol, unit)
        checkpoint: int | None = db.get_latest_block_number()
        assert checkpoint is not None
        with monkeypatch.context() as refused:
            refused.setattr(db.taskq, 'run_sync', lambda job: False)
            assert not db.add_synchronized(checkpoint + 1, [], [])
        assert db.get_latest_block_number() == checkpoint
    finally:
        db.close()


def trace_database(db: SQLite) -> list[str]:
    statements: list[str] = []
    assert db.taskq.run_sync(Job('Trace integrity SQL', lambda: db.connection.set_trace_callback(statements.append)))
    return statements


def test_fast_integrity_uses_indexes_without_full_scans(opened_database) -> None:
    db, _, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1)], [])
    statements = trace_database(db)
    assert db.check_integrity(full=False)
    sql: str = '\n'.join(statements).upper()
    assert 'INDEXED BY IDX_DEPOSIT_LEAF' in sql
    assert 'INDEXED BY IDX_WITHDRAW_NULLIFIER' in sql
    assert 'ORDER BY LEAF_INDEX DESC LIMIT 1' in sql
    assert 'DISTINCT' not in sql
    assert 'LAG(' not in sql
    assert 'PRAGMA INTEGRITY_CHECK' not in sql


def test_fast_integrity_rejects_a_middle_gap_with_consistent_state_count(opened_database) -> None:
    db, path, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 1, [deposit(i, checkpoint + 1) for i in range(3)], [])
    with sqlite3.connect(path) as connection:
        connection.execute('DELETE FROM t_event_deposit WHERE leaf_index = 1')
        connection.execute('UPDATE t_info SET unspent_count = 2')
    assert not db.check_integrity(full=False)


@pytest.mark.parametrize('name, definition', [
    ('idx_deposit_leaf', None),
    ('idx_deposit_leaf', 'CREATE INDEX idx_deposit_leaf ON t_event_deposit(leaf_index)'),
    ('idx_deposit_leaf', 'CREATE UNIQUE INDEX idx_deposit_leaf ON t_event_deposit(timestamp)'),
    ('idx_deposit_leaf', 'CREATE UNIQUE INDEX idx_deposit_leaf ON t_event_deposit(leaf_index) WHERE leaf_index >= 0'),
    ('idx_deposit_commitment', 'CREATE UNIQUE INDEX idx_deposit_commitment ON t_event_deposit(commitment COLLATE BINARY)'),
    ('idx_deposit_block', 'CREATE INDEX idx_deposit_block ON t_event_deposit(leaf_index)'),
])
def test_fast_integrity_falls_back_when_required_index_is_missing_or_wrong(
    opened_database, name: str, definition: str | None,
) -> None:
    db, path, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1)], [])
    with sqlite3.connect(path) as connection:
        assert indexed(connection)
        connection.execute(f'DROP INDEX {name}')
        if definition is not None:
            connection.execute(definition)
        assert not indexed(connection)
    statements = trace_database(db)
    assert db.check_integrity(full=False)
    sql: str = '\n'.join(statements).upper()
    assert 'PRAGMA INTEGRITY_CHECK' in sql
    assert 'DISTINCT' in sql


def test_explicit_full_integrity_keeps_physical_and_order_checks(opened_database) -> None:
    db, _, _ = opened_database
    statements = trace_database(db)
    assert db.check_integrity()
    sql: str = '\n'.join(statements).upper()
    assert 'PRAGMA INTEGRITY_CHECK' in sql
    assert 'LAG(' in sql


def persisted_state(db: SQLite) -> tuple:
    return db.get_latest_block_number(), db.get_latest_leaf_index(), db.get_unspent_count(), db.get_event_counts()


@pytest.mark.parametrize(('initial', 'missing', 'complete'), [
    ([], [0, 2], [0, 1, 2]),
    ([0, 1], [3, 4], [2, 3, 4]),
])
def test_deposit_gap_rolls_back_entire_batch(opened_database, initial: list[int],
                                           missing: list[int], complete: list[int]) -> None:
    db, _, checkpoint = opened_database
    if initial:
        assert db.add_synchronized(checkpoint + 1, [deposit(index, checkpoint + 1) for index in initial], [])
    before: tuple = persisted_state(db)
    item: EventWithdraw = withdrawal(checkpoint + 2)
    assert not db.add_synchronized(checkpoint + 2, [deposit(index, checkpoint + 2) for index in missing], [item])
    assert persisted_state(db) == before
    assert db.check_integrity()
    assert db.add_synchronized(checkpoint + 2, [deposit(index, checkpoint + 2) for index in complete], [item])
    total: int = len(initial) + len(complete)
    assert persisted_state(db) == (checkpoint + 2, total - 1, total - 1, (total, 1))
    assert db.check_integrity()


def test_repeated_events_do_not_change_persisted_counters(opened_database) -> None:
    db, _, checkpoint = opened_database
    item: EventWithdraw = withdrawal(checkpoint + 1)
    deposits: list[EventDeposit] = [deposit(index, checkpoint + 1) for index in (0, 0, 1, 1)]
    assert db.add_synchronized(checkpoint + 1, deposits, [item, item])
    before: tuple = persisted_state(db)
    assert before == (checkpoint + 1, 1, 1, (2, 1))
    assert db.add_synchronized(checkpoint + 1, deposits, [item, item])
    assert persisted_state(db) == before
    assert db.add_synchronized(checkpoint + 2, [deposit(2, checkpoint + 2), deposit(0, checkpoint + 1),
                                               deposit(2, checkpoint + 2), deposit(3, checkpoint + 2)], [item])
    assert persisted_state(db) == (checkpoint + 2, 3, 3, (4, 1))
    assert db.check_integrity()


def test_conflicting_deposit_rolls_back_without_advancing_checkpoint(opened_database) -> None:
    db, _, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1)], [])
    before: tuple = persisted_state(db)
    conflict: EventDeposit = deposit(0, checkpoint + 1)
    conflict.commitment = HexBytes('ff' * 32)
    assert not db.add_synchronized(checkpoint + 2, [deposit(1, checkpoint + 2), conflict], [])
    assert persisted_state(db) == before
    assert db.check_integrity()


def test_sql_failure_rolls_back_events_and_allows_the_same_range_to_retry(opened_database) -> None:
    db, _, checkpoint = opened_database
    assert db.add_synchronized(checkpoint + 1, [deposit(0, checkpoint + 1)], [])
    before: tuple = persisted_state(db)
    item: EventWithdraw = withdrawal(checkpoint + 2)
    assert db.taskq.run_sync(Job('refuse withdrawal', lambda: db.connection.execute(
        "CREATE TRIGGER refuse_withdrawal BEFORE INSERT ON t_event_withdraw BEGIN SELECT RAISE(ABORT, 'refused write'); END;")))
    assert not db.add_synchronized(checkpoint + 2, [deposit(1, checkpoint + 2)], [item])
    assert persisted_state(db) == before
    assert db.taskq.run_sync(Job('allow withdrawal', lambda: db.connection.execute('DROP TRIGGER refuse_withdrawal;')))
    assert db.add_synchronized(checkpoint + 2, [deposit(1, checkpoint + 2)], [item])
    assert persisted_state(db) == (checkpoint + 2, 1, 1, (2, 1))
    assert db.check_integrity()
