from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from pathlib import Path
from time import sleep
from typing import Any
from web3.contract import Contract
import os
import sqlite3
import tempfile

from . import database, rpc
from .sync import EventDeposit, EventWithdraw
from util import helper_func, log
from util.mytype import ChainID, chain_to_string, Metadata, Symbol, TornadoUnit
import config


DepositRow = tuple[int, int, str, str, int]


class VerificationError(RuntimeError):
    """The RPC did not provide enough information to verify a database."""


class CorruptionError(VerificationError):
    """A database is confirmed damaged and must not be used for synchronization."""


class DepositMismatch(CorruptionError):
    """A valid transaction receipt contradicts the saved commitment."""


@dataclass
class CheckResult:
    block       : int
    deposits    : int
    withdrawals : int
    last        : DepositRow | None
    reasons     : list[str] = field(default_factory=list)
    next_index  : int | None = None
    actual_last : EventDeposit | None = None
    balance_bad : bool = False

    @property
    def damaged(self) -> bool:
        return bool(self.reasons)


class DatabaseCheck:
    """Verify saved history and repair a candidate before writing it back."""

    def __init__(self, chain: ChainID, symbol: Symbol, unit: TornadoUnit,
                 data_conn: rpc.Interface, wallet_conn: rpc.Interface) -> None:
        self.chain      : ChainID       = chain
        self.symbol     : Symbol        = symbol
        self.unit       : TornadoUnit   = unit
        self.data_conn  : rpc.Interface = data_conn
        self.wallet_conn: rpc.Interface = wallet_conn
        self.meta       : Metadata      = helper_func.load_metadata()[chain]
        self.address    : ChecksumAddress = self.meta.deployment[symbol][unit][0]
        self.deployment : int           = self.meta.deployment[symbol][unit][1]
        self.path       : Path          = Path(config.DATABASE_PATHS[chain][symbol][unit]).resolve()
        self.tag        : str           = f'Database@{chain_to_string(chain)}-{symbol.value}-{unit.value}'
        self.damaged    : bool          = False
        self.error      : str | None    = None
        self.cancel     : Callable[[], bool] | None = None
        self.contract: Contract | rpc.Error = wallet_conn.get_contract(self.address, Path(config.TORNADO_ABI_PATH).read_text())
        if rpc.is_error(self.contract):
            raise VerificationError(f'WALLET RPC could not prepare the pool contract: {self.contract}')

    def check_cancelled(self) -> None:
        if self.cancel is not None and self.cancel():
            raise KeyboardInterrupt

    def rpc_read(self, operation: str, request: Callable[[], Any]) -> Any:
        """Repeat only a transient verification read, with the same request parameters."""
        self.check_cancelled()
        result = request()
        self.check_cancelled()
        if result is None or (isinstance(result, rpc.Error) and result.code in (
            rpc.ErrorCode.TX_HASH_NOT_FOUND, rpc.ErrorCode.CONNECTION_ABORTED,
            rpc.ErrorCode.GATEWAY_TIMEOUT, rpc.ErrorCode.RPC_CALL_RATE_LIMIT,
        )):
            log.warn(self.tag, f'{operation}: {result or "empty response"}; retrying once')
            sleep(config.RPC_RETRY_INTERVAL_SEC)
            self.check_cancelled()
            result = request()
            self.check_cancelled()
        if result is None or isinstance(result, rpc.Error):
            raise VerificationError(f'{operation}: {result or "empty response"}')
        return result

    def read(self, path: Path | None = None, *, full: bool = False) -> CheckResult:
        path = self.path if path is None else path
        with database.read_connection(path) as db:
            db.execute('BEGIN')
            full = full or not database.indexed(db)
            if full and db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise CorruptionError('SQLite physical integrity check failed')
            state = db.execute('SELECT latest_blk_num, latest_leaf_index, unspent_count FROM t_info').fetchall()
            if len(state) != 1:
                raise CorruptionError('Expected exactly one database checkpoint')
            block, last_index, unspent = state[0]
            if any(type(value) is not int for value in state[0]) or block < 0:
                raise CorruptionError('Invalid database checkpoint values')
            if full:
                count, unique_leaf, unique_commitment, first, last = db.execute(
                    'SELECT COUNT(*), COUNT(DISTINCT leaf_index), COUNT(DISTINCT commitment COLLATE NOCASE), '
                    'MIN(leaf_index), MAX(leaf_index) FROM t_event_deposit'
                ).fetchone()
                withdrawals, unique_nullifier = db.execute(
                    'SELECT COUNT(*), COUNT(DISTINCT nullifier_hash COLLATE NOCASE) FROM t_event_withdraw'
                ).fetchone()
            else:
                count = db.execute('SELECT COUNT(*) FROM t_event_deposit').fetchone()[0]
                withdrawals = db.execute('SELECT COUNT(*) FROM t_event_withdraw').fetchone()[0]
                bounds = db.execute('SELECT (SELECT leaf_index FROM t_event_deposit ORDER BY leaf_index LIMIT 1), '
                                    '(SELECT leaf_index FROM t_event_deposit ORDER BY leaf_index DESC LIMIT 1)').fetchone()
                first, last = bounds
                # These uniqueness constraints are enforced by the verified indexes.
                unique_leaf = unique_commitment = count
                unique_nullifier = withdrawals
            row = db.execute('SELECT timestamp, blk_num, tx_hash, commitment, leaf_index '
                             'FROM t_event_deposit ORDER BY blk_num DESC, leaf_index DESC LIMIT 1').fetchone()
            result = CheckResult(block, count, withdrawals, row)
            if count and (first != 0 or last + 1 != count or unique_leaf != count):
                result.reasons.append('deposit leaf indices are not unique and continuous from zero')
            if unique_commitment != count or unique_nullifier != withdrawals:
                result.reasons.append('duplicate commitments or withdrawal nullifiers')
            if ((count and last_index != last) or (not count and last_index not in (-1, 0))
                    or unspent != count - withdrawals or unspent < 0):
                result.reasons.append('saved counters differ from the event records')
            latest_event = db.execute('SELECT MAX((SELECT MAX(blk_num) FROM t_event_deposit), '
                                      '(SELECT MAX(blk_num) FROM t_event_withdraw))').fetchone()[0]
            if latest_event is None:
                latest_event = db.execute('SELECT COALESCE((SELECT MAX(blk_num) FROM t_event_deposit), '
                                          '(SELECT MAX(blk_num) FROM t_event_withdraw))').fetchone()[0]
            if latest_event is not None and latest_event > block:
                result.reasons.append('events extend beyond the saved block checkpoint')
            disorder = db.execute('SELECT 1 FROM (SELECT blk_num, LAG(blk_num) OVER '
                                  '(ORDER BY leaf_index) AS previous FROM t_event_deposit) '
                                  'WHERE blk_num < previous LIMIT 1').fetchone() if full else None
            if disorder is not None:
                result.reasons.append('deposit block order disagrees with leaf order')
            return result

    def chain_count(self, block: int) -> int:
        self.check_cancelled()
        if block < self.deployment:
            return 0
        operation = f'WALLET RPC eth_call nextIndex at block {block}'
        count = self.rpc_read(operation, lambda: rpc.contract_call(self.contract, 'nextIndex', block_identifier=block))
        if type(count) is not int or not 0 <= count <= 2 ** config.MERKLE_TREE_HEIGHT:
            raise VerificationError(f'{operation}: invalid deposit count')
        return count

    def chain_deposit(self, row: DepositRow) -> EventDeposit:
        tx_hash = HexBytes(row[2])
        operation = f'DATA RPC eth_getTransactionReceipt for {tx_hash.to_0x_hex()}'
        receipt = self.rpc_read(operation, lambda: self.data_conn.transaction_receipt(tx_hash))
        if (not isinstance(receipt, Mapping) or receipt.get('status') != 1
                or HexBytes(receipt.get('transactionHash', b'')) != tx_hash
                or type(receipt.get('blockNumber')) is not int or not isinstance(receipt.get('logs'), (list, tuple))):
            raise VerificationError(f'{operation}: invalid receipt')
        pool_deposits = [event for event in receipt['logs']
                         if str(event.get('address', '')).lower() == self.address.lower()
                         and len(event.get('topics', [])) == 2
                         and HexBytes(event['topics'][0]) == EventDeposit.event_hash()]
        if any(event.get('removed', False) or event.get('blockNumber') != receipt['blockNumber']
               or HexBytes(event.get('transactionHash', b'')) != tx_hash for event in pool_deposits):
            raise VerificationError(f'{operation}: deposit log does not belong to the receipt')
        matches = [event for event in pool_deposits if HexBytes(event['topics'][1]) == HexBytes(row[3])]
        if not matches and pool_deposits:
            raise DepositMismatch(f'Commitment {row[3]} does not match its saved deposit transaction')
        if len(matches) != 1:
            raise VerificationError(f'{operation}: receipt does not identify exactly one deposit for commitment {row[3]}')
        event = matches[0]
        data = HexBytes(event['data'])
        if len(data) != 64:
            raise VerificationError(f'{operation}: malformed deposit receipt')
        return EventDeposit(int.from_bytes(data[32:], 'big'), event['blockNumber'],
                            HexBytes(event['transactionHash']), HexBytes(event['topics'][1]),
                            int.from_bytes(data[:32], 'big'))

    def balance(self, block: int) -> int:
        self.check_cancelled()
        if block < self.deployment:
            return 0
        token = self.meta.token_address.get(self.symbol)
        if token is None:
            value = self.wallet_conn.balance(self.address, block=block)
        else:
            contract = self.wallet_conn.get_contract(token, Path(config.ERC20_ABI_PATH).read_text())
            self.check_cancelled()
            if rpc.is_error(contract):
                raise VerificationError(f'Could not prepare the token contract: {contract}')
            value = rpc.contract_call(contract, 'balanceOf', self.address, block_identifier=block)
        self.check_cancelled()
        if type(value) is not int or value < 0:
            raise VerificationError(f'Could not read pool balance at block {block}: {value}')
        return value

    def inspect(self, *, path: Path | None = None, balances: bool = False) -> CheckResult:
        def report_damage(reasons: list[str]) -> None:
            self.damaged = True
            self.error = '; '.join(reasons)
            log.error(self.tag, f'Database corruption detected: {self.error}')

        self.check_cancelled()
        result = self.read(path, full=balances)
        self.check_cancelled()
        if result.damaged:
            report_damage(result.reasons)
        for name, connection in (('DATA', self.data_conn), ('WALLET', self.wallet_conn)):
            identity = self.rpc_read(f'{name} RPC eth_chainId', connection.remote_chain_id)
            if identity != self.chain.value:
                actual = identity if type(identity) is int else 'an invalid chain ID'
                raise VerificationError(f'{name} RPC eth_chainId: expected chain {self.chain.value}, received {actual}')
        local_reasons = len(result.reasons)
        if result.last is not None:
            try:
                result.actual_last = self.chain_deposit(result.last)
            except DepositMismatch as error:
                result.reasons.append(str(error))
            if result.actual_last is not None and result.actual_last.leaf_index != result.last[4]:
                result.reasons.append(f'last commitment leafIndex is {result.actual_last.leaf_index} on chain, '
                                      f'but {result.last[4]} in the database')
            if result.actual_last is not None and (result.actual_last.blk_num != result.last[1]
                                                   or result.actual_last.timestamp != result.last[0]):
                result.reasons.append('last deposit block or timestamp differs from its chain receipt')
            if result.actual_last is not None and result.actual_last.blk_num > result.block:
                result.block = result.actual_last.blk_num
        if len(result.reasons) > local_reasons:
            report_damage(result.reasons)
        result.next_index = self.chain_count(result.block)
        if result.deposits != result.next_index:
            result.reasons.append(f'{result.deposits} stored deposits, but nextIndex is {result.next_index} '
                                  f'at saved block {result.block}')
            report_damage(result.reasons)
        if balances:
            denomination = helper_func.unit_to_wei(self.unit, self.meta.decimals[self.symbol])
            difference = self.balance(result.block) - denomination * (result.deposits - result.withdrawals)
            # Existing dust may be transferred independently of deposit/withdrawal events.
            if difference < 0 or difference >= denomination:
                result.balance_bad = True
                result.reasons.append('pool balance is inconsistent with the stored event totals')
        self.damaged = result.damaged
        return result

    def locate(self, result: CheckResult) -> int:
        self.check_cancelled()
        if result.next_index is None:
            raise VerificationError('The saved block could not be verified')
        if result.deposits >= result.next_index:
            log.warn(self.tag, 'This error has no monotonic missing-deposit boundary; '
                              f'replay must start at deployment block {self.deployment}')
            return self.deployment
        with database.read_connection(self.path) as db:
            rows = db.execute('SELECT blk_num, leaf_index FROM t_event_deposit ORDER BY blk_num, leaf_index').fetchall()
        self.check_cancelled()
        indices = [row[1] for row in rows]
        if (any(type(index) is not int or not 0 <= index < result.next_index for index in indices)
                or any(first >= second for first, second in zip(indices, indices[1:]))):
            log.warn(self.tag, 'Duplicate or reordered deposit indices prevent precise binary localization; '
                              f'replay must start at deployment block {self.deployment}')
            return self.deployment
        blocks: list[int] = [row[0] for row in rows]
        left : int = self.deployment - 1
        right: int = result.block
        while right - left > 1:
            middle = (left + right) // 2
            actual = self.chain_count(middle)
            saved = bisect_right(blocks, middle)
            if saved > actual:
                raise VerificationError('Local history is not a subset of chain history; binary search aborted')
            if saved == actual:
                left = middle
            else:
                right = middle
        log.error(self.tag, f'Database corruption detected: first missing-deposit block {right}; '
                           f'last matching block {left}')
        return right

    def replay_start(self, start: int) -> int:
        """Find a matching earlier prefix without assuming balances are monotonic."""
        self.check_cancelled()
        if start <= self.deployment:
            return self.deployment
        step: int = config.BLOCKCHAIN_LOG_EVENT_POLL_BLOCKS_PER_REQUEST[self.chain]
        if type(step) is not int or step <= 0:
            raise VerificationError('The repair block range must be a positive integer')
        with database.read_connection(self.path) as db:
            db.execute('BEGIN')
            deposits = db.execute('SELECT blk_num, leaf_index FROM t_event_deposit '
                                  'ORDER BY blk_num, leaf_index').fetchall()
            withdrawals = db.execute('SELECT blk_num FROM t_event_withdraw ORDER BY blk_num').fetchall()
        self.check_cancelled()
        if (any(type(block) is not int or block < self.deployment or type(index) is not int or index < 0
                for block, index in deposits)
                or any(first[1] >= second[1] for first, second in zip(deposits, deposits[1:]))
                or any(type(row[0]) is not int or row[0] < self.deployment for row in withdrawals)):
            raise VerificationError('Invalid local event order prevents verification of a replay prefix')
        deposit_blocks   : list[int] = [row[0] for row in deposits]
        withdrawal_blocks: list[int] = [row[0] for row in withdrawals]
        denomination     : int       = helper_func.unit_to_wei(self.unit, self.meta.decimals[self.symbol])
        boundary         : int       = start - 1
        offset           : int       = 0
        while True:
            self.check_cancelled()
            probe: int = max(self.deployment - 1, boundary - offset)
            saved_deposits   : int = bisect_right(deposit_blocks, probe)
            saved_withdrawals: int = bisect_right(withdrawal_blocks, probe)
            if saved_withdrawals > saved_deposits:
                log.warn(self.tag, 'The local prefix has more withdrawals than deposits; '
                                   f'replay must start at deployment block {self.deployment}')
                return self.deployment
            actual_deposits: int = self.chain_count(probe)
            if actual_deposits < saved_deposits:
                raise VerificationError('Local prefix contains more deposits than chain history')
            if (actual_deposits == saved_deposits
                    and self.balance(probe) == denomination * (saved_deposits - saved_withdrawals)):
                if probe != boundary:
                    log.info(self.tag, f'Matching replay checkpoint {probe}; replay begins at block {probe + 1}')
                return probe + 1
            if probe == self.deployment - 1:
                raise VerificationError('Could not verify the deployment prefix')
            offset = step if offset == 0 else offset * 2

    def check(self) -> bool:
        self.damaged = False
        self.error = None
        if not self.path.exists():
            return True
        try:
            result = self.inspect()
            if not result.damaged:
                return True
            self.error = '; '.join(result.reasons)
            try:
                self.locate(result)
            except VerificationError as error:
                log.error(self.tag, f'Could not locate the damage: {error}')
        except CorruptionError as error:
            self.damaged = True
            self.error = str(error)
        except VerificationError as error:
            rpc_failure = f'RPC verification unavailable: {error}'
            self.error = f'{self.error}. {rpc_failure}' if self.damaged else rpc_failure
        except (sqlite3.Error, ValueError) as error:
            self.error = f'Database verification failed: {error}'
        if self.damaged:
            self.error = f'Database corruption detected: {self.error}. Run cli.py --db_fix.'
        log.error(self.tag, self.error)
        return False

    def events(self, start: int, end: int) -> tuple[list[EventDeposit], list[EventWithdraw]]:
        self.check_cancelled()
        records = self.data_conn.log_receipt(self.address, start, end,
                                            [[EventDeposit.event_hash(), EventWithdraw.event_hash()]])
        self.check_cancelled()
        if not isinstance(records, list):
            raise VerificationError(f'Could not read events from {start} to {end}: {records}')
        deposits  : list[EventDeposit] = []
        withdrawals: list[EventWithdraw] = []
        for event in records:
            topics = [HexBytes(topic) for topic in event.get('topics', [])]
            data = HexBytes(event.get('data', b''))
            if (str(event.get('address', '')).lower() != self.address.lower()
                    or type(event.get('blockNumber')) is not int or not start <= event['blockNumber'] <= end
                    or event.get('removed', False) or len(topics) != 2
                    or any(len(topic) != 32 for topic in topics) or len(HexBytes(event['transactionHash'])) != 32):
                raise VerificationError('RPC returned an event outside the requested repair range')
            if topics[0] == EventDeposit.event_hash() and len(data) == 64:
                deposits.append(EventDeposit(int.from_bytes(data[32:], 'big'), event['blockNumber'],
                                             HexBytes(event['transactionHash']), topics[1], int.from_bytes(data[:32], 'big')))
            elif topics[0] == EventWithdraw.event_hash() and len(data) == 96:
                withdrawals.append(EventWithdraw(event['blockNumber'], HexBytes(event['transactionHash']), data[32:64],
                                                  '0x' + data[12:32].hex(), int.from_bytes(data[64:], 'big')))
            else:
                raise VerificationError('RPC returned an invalid repair event')
        deposits.sort(key=lambda event: event.leaf_index)
        return deposits, withdrawals

    def repair(self, *, cancel: Callable[[], bool] | None = None) -> bool:
        self.cancel = cancel
        resources = ExitStack()
        try:
            self.check_cancelled()
            if not self.path.exists():
                log.info(self.tag, 'Database does not exist; skipped')
                return True
            source_guard = resources.enter_context(database.read_connection(self.path))
            source_version = source_guard.execute('PRAGMA data_version').fetchone()[0]
            source_identity = self.path.stat()
            result = self.inspect(balances=True)
            if not result.damaged:
                log.info(self.tag, 'Database check passed; no repair needed')
                return True
            log.error(self.tag, f'Database corruption detected: {"; ".join(result.reasons)}')
            counters_only = result.reasons == ['saved counters differ from the event records']
            if counters_only:
                start = result.block + 1
            else:
                # Include earlier withdrawal omissions by finding a matching prefix.
                start = self.replay_start(self.locate(result))
            self.check_cancelled()
            header = self.wallet_conn.block(result.block)
            self.check_cancelled()
            if rpc.is_error(header) or not header or 'hash' not in header:
                raise VerificationError('Could not anchor the repair target block')
            if (source_guard.execute('PRAGMA data_version').fetchone()[0] != source_version
                    or (self.path.stat().st_dev, self.path.stat().st_ino)
                    != (source_identity.st_dev, source_identity.st_ino)):
                raise VerificationError('Database changed during inspection; refusing to build a stale repair')
            target_hash = header['hash']
            action = 'correcting saved counters without replay' if counters_only else f'replay begins at block {start}'
            log.info(self.tag, f'Repair target: saved block {result.block}, {result.next_index} deposits; {action}')
            with database.read_connection(self.path) as observer:
                version = observer.execute('PRAGMA data_version').fetchone()[0]
                with tempfile.TemporaryDirectory(prefix='redux-db-fix-') as directory:
                    candidate = Path(directory) / self.path.name
                    with closing(sqlite3.connect(candidate)) as copy:
                        observer.backup(copy)
                        if observer.execute('PRAGMA data_version').fetchone()[0] != version:
                            raise VerificationError('Database changed while creating the repair copy')
                        copy.execute('DELETE FROM t_event_deposit WHERE blk_num >= ?', (start,))
                        copy.execute('DELETE FROM t_event_withdraw WHERE blk_num >= ?', (start,))
                        count, last = copy.execute('SELECT COUNT(*), COALESCE(MAX(leaf_index), 0) FROM t_event_deposit').fetchone()
                        withdrawals = copy.execute('SELECT COUNT(*) FROM t_event_withdraw').fetchone()[0]
                        copy.execute('UPDATE t_info SET latest_blk_num=?, latest_leaf_index=?, unspent_count=?',
                                     (start - 1, last, count - withdrawals))
                        copy.commit()
                    self.check_cancelled()
                    stage = database.SQLite()
                    try:
                        if not counters_only and not stage.open(self.chain, self.symbol, self.unit, path=str(candidate)):
                            raise VerificationError('Could not open the candidate database')
                        step = config.BLOCKCHAIN_LOG_EVENT_POLL_BLOCKS_PER_REQUEST[self.chain]
                        for first in range(start, result.block + 1, step):
                            self.check_cancelled()
                            last = min(first + step - 1, result.block)
                            deposits, withdrawals = self.events(first, last)
                            if not stage.add_synchronized(last, deposits, withdrawals):
                                raise VerificationError(f'Candidate rejected events in blocks {first}–{last}')
                            if deposits:
                                latest_leaf = stage.get_latest_leaf_index()
                                if type(latest_leaf) is not int or latest_leaf < 0:
                                    raise VerificationError('Could not read the candidate deposit progress')
                                count = latest_leaf + 1
                            progress = 100.0 if result.next_index == 0 else min(100.0, count * 100 / result.next_index)
                            log.info(self.tag, f'Repair {count}/{result.next_index} deposits ({progress:.2f}%), '
                                              f'block {last}/{result.block}')
                            if last < result.block:
                                helper_func.wait(config.RPC_RETRY_INTERVAL_SEC)
                    finally:
                        if stage.opened:
                            stage.close()
                    checked = self.inspect(path=candidate, balances=True)
                    if checked.damaged:
                        raise VerificationError(f'Candidate remains inconsistent: {"; ".join(checked.reasons)}')
                    if (checked.block != result.block or checked.next_index != result.next_index
                            or checked.deposits != result.next_index):
                        raise VerificationError('The fixed repair target changed; candidate was not applied')
                    self.check_cancelled()
                    header = self.wallet_conn.block(result.block)
                    self.check_cancelled()
                    if rpc.is_error(header) or not header or header.get('hash') != target_hash:
                        raise VerificationError('Repair target block changed; candidate was not applied')
                    self.apply(candidate, source_guard, source_version,
                               (source_identity.st_dev, source_identity.st_ino), start=start)
            if counters_only:
                log.info(self.tag, 'Saved counters repaired; event records preserved')
            else:
                log.info(self.tag, f'Database repaired and verified through block {result.block}')
            return True
        except (VerificationError, sqlite3.Error, ValueError, OSError) as error:
            log.error(self.tag, f'Database repair failed; original history was not replaced: {error}')
            return False
        finally:
            resources.close()
            self.cancel = None

    def apply(self, candidate: Path, observer: sqlite3.Connection, version: int,
              identity: tuple[int, int], *, start: int | None = None) -> None:
        self.check_cancelled()
        backup_dir = self.path.parent / '.db_fix_backups'
        backup_dir.mkdir(exist_ok=True)
        descriptor, backup_name = tempfile.mkstemp(prefix=self.path.stem + '-', suffix='.sqlite', dir=backup_dir)
        os.close(descriptor)
        with closing(sqlite3.connect(str(self.path), timeout=0, isolation_level=None)) as original:
            original.execute('PRAGMA synchronous=FULL')
            original.execute('ATTACH DATABASE ? AS repaired', (str(candidate),))
            try:
                original.execute('BEGIN IMMEDIATE')
                current = self.path.stat()
                if ((current.st_dev, current.st_ino) != identity
                        or observer.execute('PRAGMA data_version').fetchone()[0] != version):
                    raise VerificationError('Database changed during repair; refusing to overwrite newer history')
                with closing(sqlite3.connect(backup_name)) as backup:
                    observer.backup(backup)
                for name in database.TABLE_STRUCTURE:
                    self.check_cancelled()
                    if name != 't_info' and start is not None:
                        original.execute(f'DELETE FROM {name} WHERE blk_num >= ?', (start,))
                        original.execute(f'INSERT INTO {name} SELECT * FROM repaired.{name} WHERE blk_num >= ?', (start,))
                    else:
                        original.execute(f'DELETE FROM {name}')
                        original.execute(f'INSERT INTO {name} SELECT * FROM repaired.{name}')
                self.check_cancelled()
                original.commit()
            except BaseException:
                original.rollback()
                raise
        log.info(self.tag, f'Original database backup: {backup_name}')
