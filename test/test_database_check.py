from __future__ import annotations

from bisect import bisect_right
from contextlib import closing
from hexbytes import HexBytes
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
import hashlib
import sqlite3

import pytest

from blockchain import check, database, rpc
from blockchain.sync import EventDeposit, EventWithdraw
from util.mytype import ChainID, Symbol, TornadoUnit
import config


CHAIN  : ChainID     = ChainID.SEPOLIA
SYMBOL : Symbol      = Symbol.ETH
UNIT   : TornadoUnit = TornadoUnit.UNIT_0_1
ADDRESS: str         = '0x' + 'ab' * 20
VALUE  : int         = 10 ** 17


def deposit(leaf: int, block: int) -> EventDeposit:
    return EventDeposit(block * 100, block, HexBytes((leaf + 1).to_bytes(32, 'big')),
                        HexBytes((leaf + 100).to_bytes(32, 'big')), leaf)


def deposit_row(event: EventDeposit) -> check.DepositRow:
    return (event.timestamp, event.blk_num, event.tx_hash.to_0x_hex(), event.commitment.to_0x_hex(), event.leaf_index)


def event_log(event: EventDeposit | EventWithdraw) -> dict:
    if isinstance(event, EventDeposit):
        topic = EventDeposit.event_hash()
        indexed = event.commitment
        data = event.leaf_index.to_bytes(32, 'big') + event.timestamp.to_bytes(32, 'big')
    else:
        topic = EventWithdraw.event_hash()
        indexed = HexBytes(bytes(32))
        data = bytes.fromhex(event.recipient[2:]).rjust(32, b'\0') + event.nullifier_hash + event.fee.to_bytes(32, 'big')
    return {'address': ADDRESS, 'topics': [topic, indexed], 'data': HexBytes(data),
            'blockNumber': event.blk_num, 'transactionHash': event.tx_hash, 'removed': False}


def contents(path: Path) -> tuple:
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return tuple(tuple(db.execute(f'SELECT * FROM {name} ORDER BY rowid')) for name in database.TABLE_STRUCTURE)


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path: Path = tmp_path / 'events.sqlite'
    metadata = SimpleNamespace(deployment={SYMBOL: {UNIT: (ADDRESS, 1)}}, decimals={SYMBOL: 18}, token_address={})
    monkeypatch.setattr(check.helper_func, 'load_metadata', lambda: {CHAIN: metadata})
    monkeypatch.setattr(check.helper_func, 'wait', lambda *args, **kwargs: None)
    monkeypatch.setitem(config.DATABASE_PATHS[CHAIN][SYMBOL], UNIT, str(path))
    monkeypatch.setitem(config.BLOCKCHAIN_LOG_EVENT_POLL_BLOCKS_PER_REQUEST, CHAIN, 3)
    deposits: list[EventDeposit] = [deposit(leaf, block) for leaf, block in enumerate((2, 4, 6, 8))]
    withdrawal: EventWithdraw = EventWithdraw(7, HexBytes('22' * 32), HexBytes('33' * 32), '0x' + '44' * 20, 0)
    data_conn = SimpleNamespace(transaction_receipt=Mock(), log_receipt=Mock(), remote_chain_id=Mock(return_value=CHAIN.value))
    wallet_conn = SimpleNamespace(get_contract=Mock(return_value=SimpleNamespace(address=ADDRESS)),
                                  remote_chain_id=Mock(return_value=CHAIN.value), balance=Mock(), block=Mock())
    count_calls: list[int] = []

    def contract_call(contract, method, *args, block_identifier='latest'):
        assert method == 'nextIndex'
        assert type(block_identifier) is int
        count_calls.append(block_identifier)
        return bisect_right([event.blk_num for event in deposits], block_identifier)

    def receipt(tx):
        events = [event_log(event) for event in deposits if event.tx_hash == tx]
        return {'logs': events, 'transactionHash': tx, 'status': 1,
                'blockNumber': events[0]['blockNumber'] if events else 10}

    def logs(address, first, last, topics):
        assert address == ADDRESS
        assert topics == [[EventDeposit.event_hash(), EventWithdraw.event_hash()]]
        return [event_log(event) for event in [*deposits, withdrawal] if first <= event.blk_num <= last]

    def balance(address, *, block):
        assert address == ADDRESS and type(block) is int
        count = bisect_right([event.blk_num for event in deposits], block)
        return VALUE * (count - int(withdrawal.blk_num <= block))

    def write(rows, withdrawals=(), *, cursor=10, unspent=None):
        with closing(sqlite3.connect(path)) as db:
            for name, structure in database.TABLE_STRUCTURE.items():
                columns = ', '.join(f'{column} {kind}' for column, kind in zip(structure['columns'], structure['types']))
                db.execute(f'CREATE TABLE IF NOT EXISTS {name} ({columns})')
                db.execute(f'DELETE FROM {name}')
            db.executemany('INSERT INTO t_event_deposit VALUES (?, ?, ?, ?, ?)', [deposit_row(event) for event in rows])
            db.executemany('INSERT INTO t_event_withdraw VALUES (?, ?, ?, ?, ?)', [
                (event.blk_num, event.tx_hash.to_0x_hex(), event.nullifier_hash.to_0x_hex(), event.recipient, str(event.fee))
                for event in withdrawals
            ])
            latest = max((event.leaf_index for event in rows), default=0)
            db.execute('INSERT INTO t_info VALUES (?, ?, ?)',
                       (cursor, latest, len(rows) - len(withdrawals) if unspent is None else unspent))
            db.commit()

    data_conn.transaction_receipt.side_effect = receipt
    data_conn.log_receipt.side_effect = logs
    wallet_conn.balance.side_effect = balance
    wallet_conn.block.side_effect = lambda number: {'number': number, 'hash': HexBytes(number.to_bytes(32, 'big'))}
    monkeypatch.setattr(check.rpc, 'contract_call', contract_call)
    error_log: Mock = Mock()
    monkeypatch.setattr(check.log, 'error', error_log)
    checker = check.DatabaseCheck(CHAIN, SYMBOL, UNIT, data_conn, wallet_conn)
    return SimpleNamespace(path=path, checker=checker, deposits=deposits, withdrawal=withdrawal,
                           data=data_conn, wallet=wallet_conn, write=write, count_calls=count_calls, errors=error_log)


def test_last_commitment_can_be_correct_while_an_internal_deposit_is_missing(environment) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])

    result = env.checker.inspect()

    assert result.actual_last.leaf_index == result.last[4] == 3
    assert result.damaged
    assert any('continuous' in reason for reason in result.reasons)
    assert result.deposits == 3 and result.next_index == 4
    assert not env.checker.check()
    assert any('Database corruption detected' in call.args[1] for call in env.errors.call_args_list)


def test_wrong_last_leaf_uses_its_actual_chain_index_and_reports_corruption(environment) -> None:
    env = environment
    actual: EventDeposit = env.deposits[-1]
    wrong: EventDeposit = EventDeposit(actual.timestamp, actual.blk_num, actual.tx_hash, actual.commitment, 99)
    env.write([*env.deposits[:-1], wrong], [env.withdrawal])

    result = env.checker.inspect()

    assert result.actual_last.leaf_index == 3 and result.last[4] == 99
    assert any('leafIndex is 3 on chain, but 99' in reason for reason in result.reasons)
    assert not env.checker.check()
    assert any('leafIndex is 3 on chain, but 99' in call.args[1] for call in env.errors.call_args_list)


@pytest.mark.parametrize('batch', [False, True])
def test_corrupted_last_commitment_is_replayed_without_guessing_another_deposit(environment, batch: bool) -> None:
    env = environment
    actual: EventDeposit = env.deposits[-1]
    if batch:
        other: EventDeposit = env.deposits[-2]
        other.blk_num = actual.blk_num
        other.timestamp = actual.timestamp
        other.tx_hash = actual.tx_hash
    corrupt: EventDeposit = EventDeposit(actual.timestamp, actual.blk_num, actual.tx_hash,
                                         HexBytes('0f' * 32), actual.leaf_index)
    env.write([*env.deposits[:-1], corrupt], [env.withdrawal])

    result = env.checker.inspect()

    assert result.damaged and result.actual_last is None
    assert any('does not match its saved deposit transaction' in reason for reason in result.reasons)
    assert not env.checker.check()
    assert any('Database corruption detected' in call.args[1] for call in env.errors.call_args_list)
    assert env.checker.locate(result) == env.checker.deployment
    assert env.checker.repair()
    assert env.data.log_receipt.call_args_list[0].args[1] == env.checker.deployment
    fixed = env.checker.inspect(balances=True)
    assert not fixed.damaged
    assert fixed.last[3] == actual.commitment.to_0x_hex()
    assert fixed.actual_last.leaf_index == actual.leaf_index


@pytest.mark.parametrize('evidence', ['empty', 'wrong_transaction', 'failed_transaction', 'incomplete'])
def test_unverified_receipt_does_not_establish_commitment_corruption_or_replace_history(environment, evidence: str) -> None:
    env = environment
    actual: EventDeposit = env.deposits[-1]
    corrupt: EventDeposit = EventDeposit(actual.timestamp, actual.blk_num, actual.tx_hash,
                                         HexBytes('0f' * 32), actual.leaf_index)
    env.write([*env.deposits[:-1], corrupt], [env.withdrawal])
    receipt = env.data.transaction_receipt.side_effect(actual.tx_hash)
    if evidence == 'empty':
        receipt['logs'] = []
    elif evidence == 'wrong_transaction':
        receipt['transactionHash'] = HexBytes('77' * 32)
    elif evidence == 'failed_transaction':
        receipt['status'] = 0
    else:
        del receipt['blockNumber']
    env.data.transaction_receipt.side_effect = None
    env.data.transaction_receipt.return_value = receipt
    before = contents(env.path)

    assert not env.checker.check()
    assert not env.checker.repair()
    assert contents(env.path) == before
    messages = [call.args[1] for call in env.errors.call_args_list]
    assert any('RPC verification unavailable' in message for message in messages)
    assert not any('Database corruption detected' in message for message in messages)


def test_trailing_missing_deposits_are_detected_even_when_local_indices_are_continuous(environment) -> None:
    env = environment
    env.write(env.deposits[:2])

    result = env.checker.inspect()

    assert result.actual_last.leaf_index == 1
    assert result.damaged and result.next_index == 4
    assert not any('continuous' in reason for reason in result.reasons)
    assert env.checker.locate(result) == 6


@pytest.mark.parametrize('failure', ['receipt', 'archive'])
def test_missing_chain_evidence_blocks_initialization_without_claiming_corruption_or_health(
    environment, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    env = environment
    env.write(env.deposits, [env.withdrawal])
    if failure == 'receipt':
        env.data.transaction_receipt.side_effect = None
        env.data.transaction_receipt.return_value = rpc.Error(rpc.ErrorCode.RPC_AUTH_FAILED, ())
    else:
        monkeypatch.setattr(check.rpc, 'contract_call', lambda *args, **kwargs: rpc.Error(rpc.ErrorCode.RPC_AUTH_FAILED, ()))

    assert not env.checker.check()
    messages = [call.args[1] for call in env.errors.call_args_list]
    assert any('RPC verification unavailable' in message for message in messages)
    assert not any('Database corruption detected' in message for message in messages)
    assert not Path(f'{env.path}-wal').exists()
    assert not Path(f'{env.path}-shm').exists()
    assert not env.checker.repair()
    assert not Path(f'{env.path}-wal').exists()
    assert not Path(f'{env.path}-shm').exists()


@pytest.mark.parametrize('first', [None, rpc.Error(rpc.ErrorCode.TX_HASH_NOT_FOUND, ())])
def test_retry_reads_only_the_missing_receipt(environment, monkeypatch, first) -> None:
    env = environment
    env.write(env.deposits, [env.withdrawal])
    tx_hash = env.deposits[-1].tx_hash
    receipt = env.data.transaction_receipt.side_effect(tx_hash)
    env.data.transaction_receipt.side_effect = [first, receipt]
    wait = Mock()
    monkeypatch.setattr(check, 'sleep', wait)

    assert env.checker.check()
    assert env.checker.error is None and not env.checker.damaged
    assert [call.args for call in env.data.transaction_receipt.call_args_list] == [(tx_hash,), (tx_hash,)]
    assert env.count_calls == [10]
    wait.assert_called_once_with(0.5)


@pytest.mark.parametrize(('code', 'attempts'), [
    (rpc.ErrorCode.GATEWAY_TIMEOUT, 2), (rpc.ErrorCode.RPC_AUTH_FAILED, 1),
    (rpc.ErrorCode.UNKNOWN, 1),
])
def test_unavailable_historical_read_reports_role_and_block_without_repair(environment, monkeypatch, code, attempts) -> None:
    env = environment
    env.write(env.deposits, [env.withdrawal])
    before = contents(env.path)
    wait = Mock()
    monkeypatch.setattr(check, 'sleep', wait)
    read = Mock(return_value=rpc.Error(code, (), 'http://example.invalid/secret-token'))
    monkeypatch.setattr(check.rpc, 'contract_call', read)

    assert not env.checker.check()
    assert not env.checker.damaged
    assert env.checker.error == f'RPC verification unavailable: WALLET RPC eth_call nextIndex at block 10: {code.value}'
    assert contents(env.path) == before
    assert env.data.transaction_receipt.call_count == 1
    assert [call.kwargs['block_identifier'] for call in read.call_args_list] == [10] * attempts
    assert wait.call_count == attempts - 1
    read.return_value = len(env.deposits)
    assert env.checker.check() and env.checker.error is None


def test_local_damage_stays_confirmed_when_rpc_verification_is_unavailable(environment) -> None:
    env = environment
    env.write(env.deposits[1:])
    env.data.remote_chain_id.return_value = rpc.Error(rpc.ErrorCode.RPC_AUTH_FAILED, ())

    assert not env.checker.check()
    assert env.checker.damaged
    assert env.checker.error.startswith('Database corruption detected: deposit leaf indices are not unique and continuous')
    assert '--db_fix' in env.checker.error
    assert 'DATA RPC eth_chainId' in env.checker.error


@pytest.mark.parametrize('field', ['transactionHash', 'blockNumber', 'removed'])
def test_inconsistent_receipt_cannot_establish_database_damage(environment, field) -> None:
    env = environment
    env.write(env.deposits)
    receipt = env.data.transaction_receipt.side_effect(env.deposits[-1].tx_hash)
    receipt['logs'][0][field] = {'transactionHash': HexBytes('ff' * 32), 'blockNumber': 999, 'removed': True}[field]
    env.data.transaction_receipt.side_effect = None
    env.data.transaction_receipt.return_value = receipt

    assert not env.checker.check()
    assert not env.checker.damaged
    assert env.checker.error.startswith('RPC verification unavailable: DATA RPC eth_getTransactionReceipt')
    assert '--db_fix' not in env.checker.error


def test_binary_search_queries_fixed_midpoint_heights_and_finds_first_missing_block(environment) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])
    result = env.checker.inspect()
    env.count_calls.clear()

    assert env.checker.locate(result) == 4
    assert env.count_calls == [5, 2, 3, 4]
    assert all(1 <= height <= result.block for height in env.count_calls)


@pytest.fixture
def earlier_withdrawal_gap(environment, monkeypatch: pytest.MonkeyPatch):
    env = environment
    for event, block in zip(env.deposits, (10, 20, 40, 50)):
        event.blk_num, event.timestamp = block, block * 100
    env.withdrawal.blk_num = 25
    env.write([env.deposits[index] for index in (0, 1, 3)], cursor=60)
    monkeypatch.setitem(config.BLOCKCHAIN_LOG_EVENT_POLL_BLOCKS_PER_REQUEST, CHAIN, 5)
    return env


def test_replay_start_walks_back_exponentially_without_recounting_sql_prefixes(
    earlier_withdrawal_gap, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = earlier_withdrawal_gap
    connect = sqlite3.connect
    statements: list[str] = []
    messages: list[str] = []

    def traced_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(check.sqlite3, 'connect', traced_connect)
    monkeypatch.setattr(check.log, 'info', lambda tag, message: messages.append(message))

    assert env.checker.replay_start(40) == 20

    assert env.count_calls == [39, 34, 29, 19]
    assert [call.kwargs['block'] for call in env.wallet.balance.call_args_list] == [39, 34, 29, 19]
    queries = [sql.upper() for sql in statements if sql.lstrip().upper().startswith('SELECT')]
    assert len(queries) == 2 and all('COUNT(' not in sql for sql in queries)
    assert any(sql.strip().upper() == 'BEGIN' for sql in statements)
    assert any('Matching replay checkpoint 19' in message for message in messages)


def test_repair_includes_withdrawals_missing_before_the_first_missing_deposit(earlier_withdrawal_gap) -> None:
    env = earlier_withdrawal_gap
    result = env.checker.inspect(balances=True)
    assert result.deposits == 3 and result.next_index == 4
    # The missed deposit and withdrawal cancel in the end balance, but not in the prefix.
    assert not result.balance_bad
    assert env.checker.locate(result) == 40

    assert env.checker.repair()

    fixed = env.checker.inspect(balances=True)
    assert not fixed.damaged
    assert (fixed.block, fixed.deposits, fixed.withdrawals) == (60, 4, 1)
    assert env.data.log_receipt.call_args_list[0].args[1] == 20
    with closing(sqlite3.connect(env.path)) as db:
        assert db.execute('SELECT blk_num FROM t_event_withdraw').fetchone()[0] == 25
        assert db.execute('SELECT * FROM t_event_deposit WHERE leaf_index=0').fetchone() == deposit_row(env.deposits[0])


def test_replay_prefix_rpc_failure_stops_without_applying_or_searching_earlier(
    earlier_withdrawal_gap, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = earlier_withdrawal_gap
    before = contents(env.path)
    original = env.checker.chain_count
    probes: list[int] = []

    def count(block: int) -> int:
        probes.append(block)
        if block == 39:
            raise check.VerificationError('Historical state is unavailable')
        return original(block)

    monkeypatch.setattr(env.checker, 'chain_count', count)
    monkeypatch.setattr(env.checker, 'locate', Mock(return_value=40))
    apply = Mock(wraps=env.checker.apply)
    monkeypatch.setattr(env.checker, 'apply', apply)

    assert not env.checker.repair()

    assert probes == [60, 39]
    assert contents(env.path) == before
    apply.assert_not_called()
    env.data.log_receipt.assert_not_called()


def test_replay_prefix_rejects_more_local_deposits_than_chain(earlier_withdrawal_gap, monkeypatch) -> None:
    env = earlier_withdrawal_gap
    count = Mock(return_value=0)
    monkeypatch.setattr(env.checker, 'chain_count', count)

    with pytest.raises(check.VerificationError, match='more deposits than chain'):
        env.checker.replay_start(40)

    count.assert_called_once_with(39)
    env.wallet.balance.assert_not_called()


def test_replay_prefix_rejects_reordered_local_leaf_indices(earlier_withdrawal_gap) -> None:
    env = earlier_withdrawal_gap
    with closing(sqlite3.connect(env.path)) as db:
        db.execute('UPDATE t_event_deposit SET leaf_index=9 WHERE leaf_index=1')
        db.commit()

    with pytest.raises(check.VerificationError, match='Invalid local event order'):
        env.checker.replay_start(40)

    assert env.count_calls == []
    env.wallet.balance.assert_not_called()


def test_replay_prefix_cancel_after_rpc_does_not_probe_again(earlier_withdrawal_gap) -> None:
    env = earlier_withdrawal_gap
    original = env.wallet.balance.side_effect
    cancelled = False

    def balance(*args, **kwargs):
        nonlocal cancelled
        result = original(*args, **kwargs)
        cancelled = True
        return result

    env.wallet.balance.side_effect = balance
    env.checker.cancel = lambda: cancelled

    with pytest.raises(KeyboardInterrupt):
        env.checker.replay_start(40)

    assert env.count_calls == [39]
    assert env.wallet.balance.call_count == 1


@pytest.mark.parametrize('kind', ['duplicate', 'reordered'])
def test_unreliable_leaf_order_requires_replay_from_deployment(environment, kind: str) -> None:
    env = environment
    first, second, third = env.deposits[:3]
    if kind == 'duplicate':
        second = EventDeposit(second.timestamp, second.blk_num, second.tx_hash, second.commitment, 0)
    else:
        second = EventDeposit(second.timestamp, 6, second.tx_hash, second.commitment, second.leaf_index)
        third = EventDeposit(third.timestamp, 4, third.tx_hash, third.commitment, third.leaf_index)
    env.write([first, second, third])
    result = env.checker.inspect()
    env.count_calls.clear()

    assert env.checker.locate(result) == env.checker.deployment
    assert env.count_calls == []
    assert env.checker.repair()
    assert env.data.log_receipt.call_args_list[0].args[1] == env.checker.deployment
    assert not env.checker.inspect(balances=True).damaged


def test_indexed_normal_read_avoids_full_audit_queries(environment, monkeypatch: pytest.MonkeyPatch) -> None:
    env = environment
    env.write(env.deposits, [env.withdrawal])
    store: database.SQLite = database.SQLite()
    try:
        assert store.open(CHAIN, SYMBOL, UNIT, path=str(env.path))
    finally:
        if store.opened:
            store.close()
    with closing(sqlite3.connect(env.path)) as db:
        assert database.indexed(db)
    connect = sqlite3.connect
    statements: list[str] = []

    def traced_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(check.sqlite3, 'connect', traced_connect)

    assert not env.checker.read().damaged

    queries = '\n'.join(statements).upper()
    assert 'DISTINCT' not in queries and 'LAG(' not in queries
    assert 'INTEGRITY_CHECK' not in queries and 'QUICK_CHECK' not in queries
    assert 'SELECT COUNT(*) FROM T_EVENT_DEPOSIT' in queries


def test_explicit_full_audit_still_detects_old_block_order_errors(environment) -> None:
    env = environment
    first, second, third, last = env.deposits
    second = EventDeposit(second.timestamp, 6, second.tx_hash, second.commitment, second.leaf_index)
    third = EventDeposit(third.timestamp, 4, third.tx_hash, third.commitment, third.leaf_index)
    env.write([first, second, third, last], [env.withdrawal])
    store: database.SQLite = database.SQLite()
    try:
        assert store.open(CHAIN, SYMBOL, UNIT, path=str(env.path))
    finally:
        if store.opened:
            store.close()

    result = env.checker.read(full=True)

    assert result.damaged
    assert any('block order disagrees' in reason for reason in result.reasons)


@pytest.mark.parametrize('journal', ['DELETE', 'WAL'])
def test_repair_replays_both_deposits_and_withdrawals_and_preserves_a_backup(environment, journal: str) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])
    with closing(sqlite3.connect(env.path)) as keeper:
        assert keeper.execute(f'PRAGMA journal_mode={journal}').fetchone()[0].upper() == journal
        keeper.execute('UPDATE t_info SET latest_blk_num=10')
        keeper.commit()
        before = contents(env.path)
        assert env.checker.repair()

    result = env.checker.inspect(balances=True)
    assert not result.damaged
    assert (result.block, result.deposits, result.withdrawals) == (10, 4, 1)
    assert [(call.args[1], call.args[2]) for call in env.data.log_receipt.call_args_list] == [(4, 6), (7, 9), (10, 10)]
    with closing(sqlite3.connect(env.path)) as db:
        assert db.execute('SELECT unspent_count FROM t_info').fetchone()[0] == 3
        assert db.execute('SELECT nullifier_hash FROM t_event_withdraw').fetchone()[0] == env.withdrawal.nullifier_hash.to_0x_hex()
    backups = list((env.path.parent / '.db_fix_backups').glob('*.sqlite'))
    assert len(backups) == 1 and contents(backups[0]) == before


def test_suffix_repair_never_deletes_updates_or_reinserts_the_verified_prefix(environment) -> None:
    env = environment
    env.withdrawal.blk_num = 3
    env.write([env.deposits[index] for index in (0, 2, 3)], [env.withdrawal])
    start = 4
    with closing(sqlite3.connect(env.path)) as db:
        prefix = tuple(tuple(db.execute(f'SELECT * FROM {table} WHERE blk_num < ?', (start,)))
                       for table in ('t_event_deposit', 't_event_withdraw'))
        for table in ('t_event_deposit', 't_event_withdraw'):
            for operation, reference in (('DELETE', 'OLD'), ('UPDATE', 'OLD'), ('INSERT', 'NEW')):
                db.execute(f'CREATE TRIGGER guard_{table}_{operation} BEFORE {operation} ON {table} '
                           f'WHEN {reference}.blk_num < {start} BEGIN '
                           "SELECT RAISE(ABORT, 'verified prefix was touched'); END")
        db.commit()

    assert env.checker.repair()

    with closing(sqlite3.connect(env.path)) as db:
        after = tuple(tuple(db.execute(f'SELECT * FROM {table} WHERE blk_num < ?', (start,)))
                      for table in ('t_event_deposit', 't_event_withdraw'))
    assert after == prefix
    assert not env.checker.inspect(balances=True).damaged
    assert env.data.log_receipt.call_args_list[0].args[1] == start


def test_empty_log_response_does_not_replace_the_original_database(environment) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])
    before = hashlib.sha256(env.path.read_bytes()).digest()
    env.data.log_receipt.side_effect = None
    env.data.log_receipt.return_value = []

    assert not env.checker.repair()
    assert hashlib.sha256(env.path.read_bytes()).digest() == before


def test_pure_withdrawal_omission_is_replayed_even_when_all_deposits_are_present(environment) -> None:
    env = environment
    env.write(env.deposits)

    assert env.checker.repair()

    result = env.checker.inspect(balances=True)
    assert not result.damaged and result.withdrawals == 1
    assert env.data.log_receipt.call_args_list[0].args[1] == env.checker.deployment


@pytest.mark.parametrize('field', ['unspent_count', 'latest_leaf_index'])
def test_counter_only_repair_preserves_events_without_binary_search_or_replay(
    environment, monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    env = environment
    env.write(env.deposits, [env.withdrawal])
    with closing(sqlite3.connect(env.path)) as db:
        db.execute(f'UPDATE t_info SET {field} = 99')
        for table in ('t_event_deposit', 't_event_withdraw'):
            for operation in ('DELETE', 'UPDATE', 'INSERT'):
                db.execute(f'CREATE TRIGGER preserve_{table}_{operation} BEFORE {operation} ON {table} '
                           "BEGIN SELECT RAISE(ABORT, 'event records must be preserved'); END")
        db.commit()
    before = contents(env.path)
    locate = Mock(wraps=env.checker.locate)
    messages: list[str] = []
    monkeypatch.setattr(env.checker, 'locate', locate)
    monkeypatch.setattr(check.log, 'info', lambda tag, message: messages.append(message))
    monkeypatch.setattr(database.SQLite, 'open', Mock(side_effect=AssertionError('No replay stage is needed')))

    assert env.checker.repair()

    assert contents(env.path)[:2] == before[:2]
    assert contents(env.path)[2] == ((10, 3, 3),)
    locate.assert_not_called()
    env.data.log_receipt.assert_not_called()
    assert env.count_calls == [10, 10]
    assert [call.kwargs['block'] for call in env.wallet.balance.call_args_list] == [10, 10]
    assert any('Saved counters repaired; event records preserved' in message for message in messages)
    backup = next((env.path.parent / '.db_fix_backups').glob('*.sqlite'))
    assert contents(backup) == before


def test_counter_error_combined_with_a_missing_deposit_still_replays_history(environment) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)], [env.withdrawal], unspent=99)

    assert env.checker.repair()

    assert env.data.log_receipt.called
    assert not env.checker.inspect(balances=True).damaged
    assert contents(env.path)[2] == ((10, 3, 3),)


@pytest.mark.parametrize('damage', ['missing_deposit', 'missing_withdrawal'])
def test_repair_progress_uses_saved_leaf_without_recounting_each_batch(
    environment, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    env = environment
    if damage == 'missing_deposit':
        env.write([env.deposits[index] for index in (0, 2, 3)], [env.withdrawal])
    else:
        env.write(env.deposits)
    monkeypatch.setitem(config.BLOCKCHAIN_LOG_EVENT_POLL_BLOCKS_PER_REQUEST, CHAIN, 1)
    monkeypatch.setattr(database.SQLite, 'get_event_counts', Mock(side_effect=AssertionError('No per-batch COUNT')))
    original_logs = env.data.log_receipt.side_effect

    def repeated_logs(*args):
        records = original_logs(*args)
        deposits = [event for event in records if event['topics'][0] == EventDeposit.event_hash()]
        return records + deposits

    env.data.log_receipt.side_effect = repeated_logs
    messages: list[str] = []
    monkeypatch.setattr(check.log, 'info', lambda tag, message: messages.append(message))

    assert env.checker.repair()

    progress = [message for message in messages if message.startswith('Repair ')]
    assert any('Repair 4/4 deposits (100.00%)' in message for message in progress)
    assert not any('Repair 5/' in message for message in progress)
    if damage == 'missing_withdrawal':
        assert any('Repair 0/4 deposits (0.00%), block 1/10' in message for message in progress)


@pytest.mark.parametrize('boundary', ['entry', 'receipt', 'replay'])
def test_cooperative_cancellation_preserves_original_database(environment, boundary: str) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])
    before = contents(env.path)
    stopped = Event()
    if boundary == 'entry':
        stopped.set()
    else:
        call = env.data.transaction_receipt if boundary == 'receipt' else env.data.log_receipt
        original = call.side_effect

        def stop_after_rpc(*args):
            result = original(*args)
            stopped.set()
            return result

        call.side_effect = stop_after_rpc

    with pytest.raises(KeyboardInterrupt):
        env.checker.repair(cancel=stopped.is_set)

    assert contents(env.path) == before
    assert env.checker.cancel is None
    assert not list((env.path.parent / '.db_fix_backups').glob('*.sqlite'))


def test_repair_refuses_history_changed_during_initial_rpc_checks(environment) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])
    original_header = env.wallet.block.side_effect
    changed = False

    def concurrent_header(number):
        nonlocal changed
        if not changed:
            with closing(sqlite3.connect(env.path)) as db:
                db.execute('UPDATE t_info SET latest_blk_num=11')
                db.commit()
            changed = True
        return original_header(number)

    env.wallet.block.side_effect = concurrent_header

    assert not env.checker.repair()
    with closing(sqlite3.connect(env.path)) as db:
        assert db.execute('SELECT latest_blk_num FROM t_info').fetchone()[0] == 11


def test_repair_refuses_to_overwrite_concurrently_updated_history(environment) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])
    original_logs = env.data.log_receipt.side_effect
    changed = False

    def concurrent_logs(*args):
        nonlocal changed
        if not changed:
            with closing(sqlite3.connect(env.path)) as db:
                db.execute('UPDATE t_info SET latest_blk_num=11')
                db.commit()
            changed = True
        return original_logs(*args)

    env.data.log_receipt.side_effect = concurrent_logs

    assert not env.checker.repair()
    with closing(sqlite3.connect(env.path)) as db:
        assert db.execute('SELECT latest_blk_num FROM t_info').fetchone()[0] == 11
        assert db.execute('SELECT COUNT(*) FROM t_event_deposit').fetchone()[0] == 3


def test_changed_target_block_rejects_the_repair_candidate(environment) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])
    before = contents(env.path)
    env.wallet.block.side_effect = [{'hash': HexBytes('11' * 32)}, {'hash': HexBytes('22' * 32)}]

    assert not env.checker.repair()
    assert contents(env.path) == before


def test_provider_lowering_deposit_target_during_replay_does_not_replace_original_history(environment) -> None:
    env = environment
    env.write(env.deposits[:2])
    before = contents(env.path)
    original_logs = env.data.log_receipt.side_effect
    changed = False

    def changing_logs(*args):
        nonlocal changed
        if not changed:
            env.deposits.pop()
            changed = True
        return original_logs(*args)

    env.data.log_receipt.side_effect = changing_logs

    assert not env.checker.repair()
    assert changed and len(env.deposits) == 3
    assert contents(env.path) == before
    # The provider's changed responses are self-consistent, but no longer satisfy
    # the four-deposit target captured before repair began.
    assert any('target' in call.args[1].lower() for call in env.errors.call_args_list)


@pytest.mark.parametrize('journal', ['DELETE', 'WAL'])
@pytest.mark.parametrize('failure', [sqlite3.DatabaseError, KeyboardInterrupt])
def test_failed_apply_rolls_back_all_original_tables(
    environment, monkeypatch: pytest.MonkeyPatch, journal: str, failure,
) -> None:
    env = environment
    env.write([env.deposits[index] for index in (0, 2, 3)])
    connect = sqlite3.connect

    class FailedApply(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.startswith('INSERT INTO t_event_withdraw SELECT'):
                raise failure('Injected failure after replacing deposits')
            return super().execute(sql, parameters)

    def failing_connect(path, *args, **kwargs):
        if str(path) == str(env.path) and kwargs.get('timeout') == 0:
            kwargs['factory'] = FailedApply
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(check.sqlite3, 'connect', failing_connect)

    with closing(connect(env.path)) as keeper:
        assert keeper.execute(f'PRAGMA journal_mode={journal}').fetchone()[0].upper() == journal
        keeper.execute('UPDATE t_info SET latest_blk_num=10')
        keeper.commit()
        before = contents(env.path)
        if failure is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                env.checker.repair()
        else:
            assert not env.checker.repair()
        assert contents(env.path) == before
