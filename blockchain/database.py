from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
from enum import Enum
from hexbytes import HexBytes
from pathlib import Path
from typing import Any
import os
import sqlite3
import threading

from .sync import EventDeposit, EventWithdraw
from util import helper_func, log
from util.executor import Job, Queue
from util.mytype import ChainID, Metadata, Symbol, TornadoUnit
import config


TABLE_STRUCTURE: dict = {
    't_event_deposit' : {
        'columns': ['timestamp', 'blk_num', 'tx_hash', 'commitment', 'leaf_index'],
        'types'  : ['INTEGER', 'INTEGER', 'TEXT', 'TEXT', 'INTEGER'],
    },
    't_event_withdraw': {
        'columns': ['blk_num', 'tx_hash', 'nullifier_hash', 'recipient', 'fee'],
        'types'  : ['INTEGER', 'TEXT', 'TEXT', 'TEXT', 'TEXT'],
    },
    't_info': {
        'columns': ['latest_blk_num', 'latest_leaf_index', 'unspent_count'],
        'types'  : ['INTEGER', 'INTEGER', 'INTEGER'],
    }
}


INDEX_STRUCTURE: dict[str, tuple[str, str, bool, str]] = {
    'idx_deposit_leaf'      : ('t_event_deposit', 'leaf_index', True, 'BINARY'),
    'idx_deposit_commitment': ('t_event_deposit', 'commitment', True, 'NOCASE'),
    'idx_withdraw_nullifier': ('t_event_withdraw', 'nullifier_hash', True, 'NOCASE'),
    'idx_deposit_block'     : ('t_event_deposit', 'blk_num', False, 'BINARY'),
    'idx_withdraw_block'    : ('t_event_withdraw', 'blk_num', False, 'BINARY'),
}


@contextmanager
def read_connection(path: Path) -> Iterator[sqlite3.Connection]:
    """Read an existing database while allowing SQLite to clean up WAL on last close."""
    uri = path.resolve().as_uri()
    try:
        connection = sqlite3.connect(uri + '?mode=rw', uri=True, isolation_level=None)
    except sqlite3.OperationalError:
        connection = sqlite3.connect(uri + '?mode=ro', uri=True, isolation_level=None)
    with closing(connection):
        connection.execute('PRAGMA query_only=ON')
        yield connection


def indexed(connection: sqlite3.Connection) -> bool:
    """Check the actual index definitions before relying on indexed invariants."""
    try:
        tables: dict[str, dict[str, tuple]] = {}
        for name, (table, column, unique, collation) in INDEX_STRUCTURE.items():
            if table not in tables:
                tables[table] = {row[1]: row for row in connection.execute(f'PRAGMA index_list({table});')}
            definition: tuple | None = tables[table].get(name)
            if definition is None or bool(definition[2]) != unique or definition[4]:
                return False
            columns: list[tuple] = connection.execute(f'PRAGMA index_info({name});').fetchall()
            if len(columns) != 1 or columns[0][2] != column:
                return False
            keys: list[tuple] = [row for row in connection.execute(f'PRAGMA index_xinfo({name});') if row[5]]
            if len(keys) != 1 or keys[0][3] or keys[0][4].upper() != collation:
                return False
        return True
    except sqlite3.Error:
        return False


class Backend(Enum):
    SQLITE = 'sqlite'


class Interface(object):

    def __init__(self, backend: Backend) -> None:
        self.backend: Backend = backend

    '''
    Open or Create a database if not exists
    '''
    def open(self, chain: ChainID, symbol: Symbol, unit: TornadoUnit, *, path: str | None = None) -> bool:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def check_integrity(self, *, full: bool = True) -> bool:
        raise NotImplementedError

    '''
    Get latest block number
    @return Latest synced block number
            None if error occurred
    '''
    def get_latest_block_number(self) -> int | None:
        raise NotImplementedError

    '''
    Get latest leaf index
    @return Latest synced leaf index
            None if error occurred
    '''
    def get_latest_leaf_index(self) -> int | None:
        raise NotImplementedError

    '''
    Get how many deposit remain unspent
    @return Number of unspent deposits
            None if error occurred
    '''
    def get_unspent_count(self) -> int | None:
        raise NotImplementedError

    '''
    Get commitments by leaf index range
    @return List of commitments
            None if error occurred
    '''
    def get_commitments(self) -> list[HexBytes] | None:
        raise NotImplementedError

    def get_event_counts(self) -> tuple[int, int] | None:
        raise NotImplementedError

    '''
    Add synchronized events in batch
    @param  block_number    Latest synced block number, will not be updated if less or equal to current value
    @param  deposits        List of deposit events, existing events (by tx_hash and commitment) will be ignored
    @param  withdrawals     List of withdraw events, existing events (by tx_hash and nullifier_hash) will be ignored
    @return True if succeed, False otherwise
    '''
    def add_synchronized(self, block_number: int, deposits: list[EventDeposit],
                         withdrawals: list[EventWithdraw]) -> bool:
        raise NotImplementedError

    '''
    Get how many deposit and withdrawal events happened after the note was deposited
    @param  commitment     Commitment of the note
    @return (num_deposits, num_withdrawals) if found, None otherwise
    '''
    def note_age(self, commitment: HexBytes) -> tuple[int, int] | None:
        raise NotImplementedError


class SQLite(Interface):

    def __init__(self):
        super().__init__(Backend.SQLITE)
        self.TAG       : str                       = __class__.__name__
        self.mutex     : threading.Lock            = threading.Lock()
        self.opened    : bool                      = False
        self.checked   : bool                      = False
        self.taskq     : Queue                     = Queue()
        self.connection: sqlite3.Connection | None = None
        self.cursor    : sqlite3.Cursor | None     = None

    def open(self, chain: ChainID, symbol: Symbol, unit: TornadoUnit, *, path: str | None = None) -> bool:
        meta: Metadata = helper_func.load_metadata()[chain]
        with self.mutex:
            # Create directory recursively if not exists
            url: str = config.DATABASE_PATHS[chain][symbol][unit] if path is None else path
            directory: str = os.path.dirname(url)
            if directory and not os.path.exists(directory):
                os.makedirs(directory, exist_ok=True)

            # Start worker threads
            if self.opened:
                log.warn(self.TAG, f'Already opened')
                return True
            else:
                self.taskq.start()

            # Create and open database
            def _() -> None:
                try:
                    self.connection = sqlite3.connect(url)
                    self.connection.execute('PRAGMA synchronous=FULL;')
                    self.connection.execute('PRAGMA journal_mode=WAL;')
                    self.connection.execute('PRAGMA temp_store=MEMORY;')
                    self.connection.execute('BEGIN IMMEDIATE;')
                    for table_name, table_structure in TABLE_STRUCTURE.items():
                        sql: str = f'CREATE TABLE IF NOT EXISTS {table_name} ('
                        for column, type_ in zip(table_structure['columns'], table_structure['types']):
                            sql += f'{column} {type_}, '
                        sql = sql[:-2] + ');'
                        self.connection.execute(sql)
                    for name, (table, column, unique, collation) in INDEX_STRUCTURE.items():
                        self.connection.execute(f'CREATE {"UNIQUE " if unique else ""}INDEX IF NOT EXISTS {name} ON {table} ({column} COLLATE {collation});')
                    # latest_blk_num, latest_leaf_index, unspent_count
                    self.connection.execute('INSERT INTO t_info(latest_blk_num, latest_leaf_index, unspent_count) SELECT ?, 0, 0 WHERE NOT EXISTS (SELECT 1 FROM t_info);', (max(0, meta.deployment[symbol][unit][1] - 1),))
                    self.connection.commit()
                    self.cursor = self.connection.cursor()
                    self.opened = True
                    self.checked = False
                except Exception as e_:
                    log.error(self.TAG, f'Open database exception, error: {e_}')
                    self._close_connection()
            if not self.taskq.run_sync(Job('open', _)) or not self.opened:
                self.taskq.stop()

            return self.opened

    def _close_connection(self) -> None:
        try:
            try:
                if self.cursor is not None:
                    self.cursor.close()
            finally:
                if self.connection is not None:
                    self.connection.close()
        except sqlite3.Error as error:
            log.error(self.TAG, f'Close database exception, error: {error}')
        finally:
            self.cursor     = None
            self.connection = None
            self.opened     = False
            self.checked    = False

    def close(self) -> None:
        with self.mutex:
            if not self.opened:
                log.warn(self.TAG, f'Already closed')
                return
            try:
                self.taskq.run_sync(Job('close', self._close_connection))
            finally:
                self.taskq.stop()

    def check_integrity(self, *, full: bool = True) -> bool:
        valid: bool = False
        with self.mutex:
            if not self.opened:
                return False

            def _() -> None:
                nonlocal valid
                try:
                    complete: bool = full or not indexed(self.connection)
                    if complete and self.connection.execute('PRAGMA integrity_check;').fetchall() != [('ok',)]:
                        return
                    for name, structure in TABLE_STRUCTURE.items():
                        columns: list[tuple] = self.connection.execute(f'PRAGMA table_info({name});').fetchall()
                        if [(row[1], row[2].upper()) for row in columns] != list(zip(structure['columns'], structure['types'])):
                            return
                    info: list[tuple] = self.connection.execute('SELECT * FROM t_info;').fetchall()
                    if len(info) != 1 or any(type(value) is not int for value in info[0]):
                        return
                    block, leaf, unspent = info[0]
                    if complete:
                        deposits: tuple = self.connection.execute('SELECT COUNT(*), COUNT(DISTINCT leaf_index), COUNT(DISTINCT commitment COLLATE NOCASE), MIN(leaf_index), MAX(leaf_index), MAX(blk_num), SUM(timestamp IS NULL OR timestamp < 0 OR blk_num IS NULL OR blk_num < 0 OR tx_hash IS NULL OR commitment IS NULL OR leaf_index IS NULL) FROM t_event_deposit;').fetchone()
                        withdrawals: tuple = self.connection.execute('SELECT COUNT(*), COUNT(DISTINCT nullifier_hash COLLATE NOCASE), MAX(blk_num), SUM(blk_num IS NULL OR blk_num < 0 OR tx_hash IS NULL OR nullifier_hash IS NULL OR recipient IS NULL OR fee IS NULL) FROM t_event_withdraw;').fetchone()
                        count, unique_leaf, unique_commitment, minimum, maximum, deposit_block, bad_deposits = deposits
                        withdraw_count, unique_nullifier, withdrawal_block, bad_withdrawals = withdrawals
                    else:
                        count = self.connection.execute('SELECT COUNT(*) FROM t_event_deposit INDEXED BY idx_deposit_leaf;').fetchone()[0]
                        withdraw_count = self.connection.execute('SELECT COUNT(*) FROM t_event_withdraw INDEXED BY idx_withdraw_nullifier;').fetchone()[0]
                        first: tuple | None = self.connection.execute('SELECT leaf_index FROM t_event_deposit INDEXED BY idx_deposit_leaf ORDER BY leaf_index ASC LIMIT 1;').fetchone()
                        last : tuple | None = self.connection.execute('SELECT leaf_index FROM t_event_deposit INDEXED BY idx_deposit_leaf ORDER BY leaf_index DESC LIMIT 1;').fetchone()
                        minimum = first[0] if first is not None else None
                        maximum = last[0] if last is not None else None
                        deposit_end: tuple | None = self.connection.execute('SELECT blk_num FROM t_event_deposit INDEXED BY idx_deposit_block ORDER BY blk_num DESC LIMIT 1;').fetchone()
                        withdrawal_end: tuple | None = self.connection.execute('SELECT blk_num FROM t_event_withdraw INDEXED BY idx_withdraw_block ORDER BY blk_num DESC LIMIT 1;').fetchone()
                        deposit_block = deposit_end[0] if deposit_end is not None else None
                        withdrawal_block = withdrawal_end[0] if withdrawal_end is not None else None
                        bad_deposits = self.connection.execute('SELECT 1 FROM t_event_deposit INDEXED BY idx_deposit_commitment WHERE commitment IS NULL LIMIT 1;').fetchone() is not None
                        bad_withdrawals = self.connection.execute('SELECT 1 FROM t_event_withdraw INDEXED BY idx_withdraw_nullifier WHERE nullifier_hash IS NULL LIMIT 1;').fetchone() is not None
                        for table, name in (('t_event_deposit', 'idx_deposit_block'), ('t_event_withdraw', 'idx_withdraw_block')):
                            oldest: tuple | None = self.connection.execute(f'SELECT blk_num FROM {table} INDEXED BY {name} ORDER BY blk_num ASC LIMIT 1;').fetchone()
                            if oldest is not None and (type(oldest[0]) is not int or oldest[0] < 0):
                                return
                        unique_leaf = unique_commitment = count
                        unique_nullifier = withdraw_count
                    if (block < 0 or unspent < 0 or bad_deposits or bad_withdrawals
                            or count != unique_leaf or count != unique_commitment
                            or withdraw_count != unique_nullifier or unspent != count - withdraw_count
                            or (count and (minimum != 0 or maximum != count - 1 or leaf != maximum))
                            or (not count and leaf not in (-1, 0))
                            or block < max(deposit_block or 0, withdrawal_block or 0)):
                        return
                    if complete:
                        disorder: tuple | None = self.connection.execute('SELECT 1 FROM (SELECT blk_num, LAG(blk_num) OVER (ORDER BY leaf_index) AS previous FROM t_event_deposit) WHERE blk_num < previous LIMIT 1;').fetchone()
                        if disorder is not None:
                            return
                    valid = True
                except Exception as error:
                    log.error(self.TAG, f'Integrity check failed: {error}')

            if not self.taskq.run_sync(Job('Check integrity', _)):
                return False
            self.checked = valid
            return valid

    def get_latest_block_number(self) -> int | None:
        sql: str = f'SELECT latest_blk_num FROM t_info;'
        with self.mutex:
            result: list[tuple] | None = self._query(sql)
            if result is None:
                return None
            return result[0][0]

    def get_latest_leaf_index(self) -> int | None:
        sql: str = f'SELECT latest_leaf_index FROM t_info;'
        with self.mutex:
            result: list[tuple] | None = self._query(sql)
            if result is None:
                return None
            return result[0][0]

    def get_unspent_count(self) -> int | None:
        sql: str = f'SELECT unspent_count FROM t_info;'
        with self.mutex:
            result: list[tuple] | None = self._query(sql)
            if result is None:
                return None
            return result[0][0]

    # Get commitments by leaf index range
    # @return List of commitments ordered by leaf index
    def get_commitments(self) -> list[HexBytes] | None:
        sql: str = f'SELECT commitment FROM t_event_deposit ORDER BY leaf_index ASC;'
        with self.mutex:
            result: list[tuple[str]] | None = self._query(sql)
            if result is None:
                return None
            return [HexBytes.fromhex(x[0][2:] if x[0].startswith('0x') else x[0]) for x in result]

    def get_event_counts(self) -> tuple[int, int] | None:
        with self.mutex:
            rows: list[tuple[int, int]] | None = self._query('SELECT (SELECT COUNT(*) FROM t_event_deposit), (SELECT COUNT(*) FROM t_event_withdraw);')
        return tuple(rows[0]) if rows else None

    def add_synchronized(self, block_number: int, deposits: list[EventDeposit],
                         withdrawals: list[EventWithdraw]) -> bool:
        if not self.checked and not self.check_integrity():
            return False
        succeed: bool = False
        with self.mutex:
            if not self.opened:
                return False

            def _() -> None:
                nonlocal succeed
                try:
                    if type(block_number) is not int or block_number < 0:
                        raise ValueError('Invalid synchronized block number.')
                    self.connection.execute('BEGIN IMMEDIATE;')
                    info: list[tuple] = self.connection.execute('SELECT * FROM t_info;').fetchall()
                    if len(info) != 1:
                        raise ValueError('Database must contain one synchronization state.')
                    checkpoint, stored_leaf, unspent = info[0]
                    last: tuple | None = self.connection.execute('SELECT leaf_index, blk_num FROM t_event_deposit ORDER BY leaf_index DESC LIMIT 1;').fetchone()
                    next_leaf   : int = 0 if last is None else last[0] + 1
                    previous_blk: int = 0 if last is None else last[1]
                    if stored_leaf != (last[0] if last is not None else 0) and not (last is None and stored_leaf == -1):
                        raise ValueError('Stored leaf state does not match deposit history.')
                    added_deposits: int = 0
                    added_withdrawals: int = 0
                    for event in sorted(deposits, key=lambda item: item.leaf_index):
                        if (type(event.leaf_index) is not int or event.leaf_index < 0
                                or type(event.blk_num) is not int or not 0 <= event.blk_num <= block_number
                                or type(event.timestamp) is not int or event.timestamp < 0
                                or len(event.tx_hash) != 32 or len(event.commitment) != 32):
                            raise ValueError('Invalid deposit event.')
                        row: tuple = (event.timestamp, event.blk_num, event.tx_hash.to_0x_hex(), event.commitment.to_0x_hex(), event.leaf_index)
                        existing: list[tuple] = self.connection.execute('SELECT timestamp, blk_num, tx_hash, commitment, leaf_index FROM t_event_deposit WHERE leaf_index = ? OR commitment = ? COLLATE NOCASE;', (event.leaf_index, row[3])).fetchall()
                        if existing:
                            same: bool = len(existing) == 1 and (existing[0][0], existing[0][1], existing[0][2].lower(), existing[0][3].lower(), existing[0][4]) == row
                            if not same:
                                raise ValueError(f'Conflicting deposit at leaf {event.leaf_index}.')
                            continue
                        if event.blk_num <= checkpoint or event.blk_num < previous_blk or event.leaf_index != next_leaf:
                            raise ValueError(f'Deposit history does not continue at leaf {next_leaf}.')
                        self.connection.execute('INSERT INTO t_event_deposit VALUES (?, ?, ?, ?, ?);', row)
                        next_leaf = event.leaf_index + 1
                        previous_blk = event.blk_num
                        added_deposits += 1
                    for event in withdrawals:
                        if (type(event.blk_num) is not int or not 0 <= event.blk_num <= block_number
                                or len(event.tx_hash) != 32 or len(event.nullifier_hash) != 32
                                or len(event.recipient) != 42 or not event.recipient.startswith('0x')
                                or int(event.recipient[2:], 16) < 0 or event.fee < 0):
                            raise ValueError('Invalid withdrawal event.')
                        row = (event.blk_num, event.tx_hash.to_0x_hex(), event.nullifier_hash.to_0x_hex(), event.recipient.lower(), str(event.fee))
                        existing = self.connection.execute('SELECT blk_num, tx_hash, nullifier_hash, recipient, fee FROM t_event_withdraw WHERE nullifier_hash = ? COLLATE NOCASE;', (row[2],)).fetchall()
                        if existing:
                            same = len(existing) == 1 and (existing[0][0], existing[0][1].lower(), existing[0][2].lower(), existing[0][3].lower(), existing[0][4]) == row
                            if not same:
                                raise ValueError('Conflicting withdrawal nullifier.')
                            continue
                        if event.blk_num <= checkpoint:
                            raise ValueError('Cannot add a new withdrawal before the synchronization cursor.')
                        self.connection.execute('INSERT INTO t_event_withdraw VALUES (?, ?, ?, ?, ?);', row)
                        added_withdrawals += 1
                    if unspent + added_deposits - added_withdrawals < 0:
                        raise ValueError('Withdrawals exceed persisted deposits.')
                    self.connection.execute('UPDATE t_info SET latest_blk_num = ?, latest_leaf_index = ?, unspent_count = ?;', (max(checkpoint, block_number), max(0, next_leaf - 1), unspent + added_deposits - added_withdrawals))
                    self.connection.commit()
                    succeed = True
                except Exception as error:
                    self.connection.rollback()
                    log.error(self.TAG, f'Synchronized batch rejected: {error}')

            return self.taskq.run_sync(Job('Add synchronized events', _)) and succeed

    def note_age(self, commitment: HexBytes) -> tuple[int, int] | None:
        sql_deposit: str = f'SELECT COUNT(*) FROM t_event_deposit WHERE leaf_index > (SELECT leaf_index FROM t_event_deposit WHERE commitment="{commitment.to_0x_hex()}");'
        sql_withdrawal: str = f'SELECT COUNT(*) FROM t_event_withdraw WHERE blk_num > (SELECT blk_num FROM t_event_deposit WHERE commitment="{commitment.to_0x_hex()}");'
        with self.mutex:
            result_deposit: list[tuple] | None = self._query(sql_deposit)
            if result_deposit is None:
                return None
            result_withdrawal: list[tuple] | None = self._query(sql_withdrawal)
            if result_withdrawal is None:
                return None
            return result_deposit[0][0], result_withdrawal[0][0]

    def _query(self, sql: str) -> list[Any] | None:
        if not self.opened:
            log.error(self.TAG, f'Database not opened')
            return None

        result: list[Any] | None = None
        def _() -> None:
            nonlocal result
            try:
                self.cursor.execute(sql)
                result = self.cursor.fetchall()
            except Exception as e:
                log.error(self.TAG, f'Query exception, sql: {sql}, error: {e}')
        self.taskq.run_sync(Job('Query', _))

        return result



def create(backend: Backend) -> Interface:
    if backend == Backend.SQLITE:
        return SQLite()
    else:
        raise NotImplementedError
