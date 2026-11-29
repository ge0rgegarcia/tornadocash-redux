from hexbytes import HexBytes
from pathlib import Path
from typing import Iterator
import pytest

from blockchain.database import SQLite
from blockchain.sync import EventDeposit, EventWithdraw
from util.executor import Job
from util.mytype import ChainID, Symbol, TornadoUnit
import config


def test_event_counts_use_persisted_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain, symbol, unit = ChainID.SEPOLIA, Symbol.ETH, TornadoUnit.UNIT_0_1
    monkeypatch.setitem(config.DATABASE_PATHS[chain][symbol], unit, str(tmp_path / 'events.sqlite'))
    db: SQLite = SQLite()
    try:
        assert db.open(chain, symbol, unit)
        assert db.get_event_counts() == (0, 0)
        checkpoint: int = db.get_latest_block_number()
        deposit   : EventDeposit  = EventDeposit(1, 1, HexBytes('01' * 32), HexBytes('02' * 32), 0)
        withdrawal: EventWithdraw = EventWithdraw(2, HexBytes('03' * 32), HexBytes('04' * 32), '0x' + '00' * 20, 0)
        assert db.add_synchronized(checkpoint + 1, [deposit], [withdrawal])
        assert db.get_event_counts() == (1, 1)
        # Re-reading a block must not inflate the UI's historical totals.
        assert db.add_synchronized(checkpoint + 1, [deposit], [withdrawal])
        assert db.get_event_counts() == (1, 1)
    finally:
        db.close()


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


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SQLite]:
    chain, symbol, unit = ChainID.SEPOLIA, Symbol.ETH, TornadoUnit.UNIT_0_1
    monkeypatch.setitem(config.DATABASE_PATHS[chain][symbol], unit, str(tmp_path / 'events.sqlite'))
    db: SQLite = SQLite()
    try:
        assert db.open(chain, symbol, unit)
        yield db
    finally:
        db.close()


def deposit(leaf_index: int) -> EventDeposit:
    return EventDeposit(leaf_index, leaf_index + 1,
                        HexBytes((leaf_index + 1).to_bytes(32, byteorder='big')),
                        HexBytes((leaf_index + 1000).to_bytes(32, byteorder='big')), leaf_index)


def state(db: SQLite) -> tuple:
    return db.get_latest_block_number(), db.get_latest_leaf_index(), db.get_unspent_count(), db.get_event_counts()


@pytest.mark.parametrize(('initial', 'missing', 'complete'), [
    ([], [0, 2], [0, 1, 2]),
    ([0, 1], [3, 4], [2, 3, 4]),
])
def test_deposit_gap_rolls_back_entire_batch(database: SQLite, initial: list[int],
                                           missing: list[int], complete: list[int]) -> None:
    checkpoint: int = database.get_latest_block_number()
    if initial:
        assert database.add_synchronized(checkpoint + 1, [deposit(index) for index in initial], [])
    before: tuple = state(database)
    withdrawal: EventWithdraw = EventWithdraw(checkpoint + 2, HexBytes('aa' * 32), HexBytes('bb' * 32), '0x' + '00' * 20, 0)
    assert not database.add_synchronized(checkpoint + 2, [deposit(index) for index in missing], [withdrawal])
    assert state(database) == before
    assert database.check_integrity()
    # Re-reading the complete range succeeds from the unchanged checkpoint.
    assert database.add_synchronized(checkpoint + 2, [deposit(index) for index in complete], [withdrawal])
    total: int = len(initial) + len(complete)
    assert state(database) == (checkpoint + 2, total - 1, total - 1, (total, 1))
    assert database.check_integrity()


def test_repeated_events_do_not_change_persisted_counters(database: SQLite) -> None:
    checkpoint: int = database.get_latest_block_number()
    withdrawal: EventWithdraw = EventWithdraw(checkpoint + 1, HexBytes('aa' * 32), HexBytes('bb' * 32), '0x' + '00' * 20, 0)
    deposits: list[EventDeposit] = [deposit(0), deposit(0), deposit(1), deposit(1)]
    assert database.add_synchronized(checkpoint + 1, deposits, [withdrawal, withdrawal])
    before: tuple = state(database)
    assert before == (checkpoint + 1, 1, 1, (2, 1))
    assert database.add_synchronized(checkpoint + 1, deposits, [withdrawal, withdrawal])
    assert state(database) == before
    assert database.add_synchronized(checkpoint + 2, [deposit(2), deposit(0), deposit(2), deposit(3)], [withdrawal])
    assert state(database) == (checkpoint + 2, 3, 3, (4, 1))
    assert database.check_integrity()


def test_conflicting_deposit_rolls_back_without_advancing_checkpoint(database: SQLite) -> None:
    checkpoint: int = database.get_latest_block_number()
    assert database.add_synchronized(checkpoint + 1, [deposit(0)], [])
    before: tuple = state(database)
    conflict: EventDeposit = deposit(0)
    conflict.commitment = HexBytes('ff' * 32)
    assert not database.add_synchronized(checkpoint + 2, [deposit(1), conflict], [])
    assert state(database) == before
    assert database.check_integrity()


def test_sql_failure_rolls_back_events_and_allows_the_same_range_to_retry(database: SQLite) -> None:
    checkpoint: int = database.get_latest_block_number()
    assert database.add_synchronized(checkpoint + 1, [deposit(0)], [])
    before: tuple = state(database)
    withdrawal: EventWithdraw = EventWithdraw(checkpoint + 2, HexBytes('aa' * 32), HexBytes('bb' * 32), '0x' + '00' * 20, 0)
    assert database.taskq.run_sync(Job('refuse withdrawal', lambda: database.connection.execute(
        "CREATE TRIGGER refuse_withdrawal BEFORE INSERT ON t_event_withdraw BEGIN SELECT RAISE(ABORT, 'refused write'); END;")))
    assert not database.add_synchronized(checkpoint + 2, [deposit(1)], [withdrawal])
    assert state(database) == before
    assert database.taskq.run_sync(Job('allow withdrawal', lambda: database.connection.execute('DROP TRIGGER refuse_withdrawal;')))
    assert database.add_synchronized(checkpoint + 2, [deposit(1)], [withdrawal])
    assert state(database) == (checkpoint + 2, 1, 1, (2, 1))
    assert database.check_integrity()
