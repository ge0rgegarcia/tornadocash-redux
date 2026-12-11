from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock
import argparse
import pytest
import signal
import sys

from core import pool
from util.mytype import ChainID, Symbol, TornadoUnit
import cli


def test_db_fix_requires_no_database_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, 'argv', ['cli.py', '--db_fix'])
    option = cli.get_option()
    assert option is not None
    name, args = option
    assert name == 'db_fix'
    assert args.db_fix is True
    assert args.sync is None
    assert args.sync_all is False


@pytest.mark.parametrize('arguments', [
    ['--sync_all'],
    ['--sync', 'sepolia', 'eth', '0.1'],
    ['--note_detail', 'example'],
])
def test_db_fix_conflicts_with_other_actions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], arguments: list[str],
) -> None:
    monkeypatch.setattr(sys, 'argv', ['cli.py', '--db_fix', *arguments])
    assert cli.get_option() is None
    assert 'Only one option' in capsys.readouterr().out


def test_sync_all_option_still_selects_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, 'argv', ['cli.py', '--sync_all', '--keep'])
    name, args = cli.get_option()
    assert name == 'sync_all'
    assert args.keep is True
    assert args.db_fix is False


@pytest.fixture
def repair_environment(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    entries = [
        (ChainID.ETHEREUM, Symbol.ETH, TornadoUnit.UNIT_0_1),
        (ChainID.ETHEREUM, Symbol.ETH, TornadoUnit.UNIT_1),
        (ChainID.BSC, Symbol.BNB, TornadoUnit.UNIT_10),
    ]
    metadata = {
        ChainID.ETHEREUM: SimpleNamespace(deployment={Symbol.ETH: {
            TornadoUnit.UNIT_0_1: ('pool-a', 1), TornadoUnit.UNIT_1: ('pool-b', 1),
        }}),
        ChainID.BSC: SimpleNamespace(deployment={Symbol.BNB: {TornadoUnit.UNIT_10: ('pool-c', 1)}}),
    }
    monkeypatch.setattr(cli.helper_func, 'load_metadata', lambda: metadata)
    events: list[tuple] = []
    connections: list[Mock] = []
    instances: list[SimpleNamespace] = []
    outcomes: list[bool | BaseException] = [True, True, True]

    def connect(chain: ChainID, url: str) -> Mock:
        connection = Mock()
        connection.start.return_value = True
        connection.stop.side_effect = lambda: events.append(('stop', chain, url))
        connections.append(connection)
        return connection

    def verifier(chain, symbol, unit, data_conn, wallet_conn):
        index: int = len(instances)
        key = chain, symbol, unit
        events.append(('create', key))
        assert data_conn is connections[-2]
        assert wallet_conn is connections[-1]

        def repair(*, cancel=None) -> bool:
            events.append(('repair', key))
            result = outcomes[index]
            if isinstance(result, BaseException):
                raise result
            events.append(('complete', key))
            return result

        instance = SimpleNamespace(repair=Mock(side_effect=repair), check=Mock())
        instances.append(instance)
        return instance

    monkeypatch.setattr(cli.rpc, 'Connection', Mock(side_effect=connect))
    monkeypatch.setattr(cli.check, 'DatabaseCheck', Mock(side_effect=verifier))
    return SimpleNamespace(entries=entries, events=events, connections=connections,
                           instances=instances, outcomes=outcomes)


def test_db_fix_visits_each_database_serially_and_closes_connections(repair_environment) -> None:
    env = repair_environment
    assert cli.fix_databases()
    work = [event for event in env.events if event[0] != 'stop']
    assert work == [event for key in env.entries for event in (
        ('create', key), ('repair', key), ('complete', key),
    )]
    assert len(env.connections) == 4
    for connection in env.connections:
        connection.start.assert_called_once_with()
        connection.stop.assert_called_once_with()
    for instance in env.instances:
        instance.repair.assert_called_once()
        assert callable(instance.repair.call_args.kwargs['cancel'])
        # repair() handles the healthy-database skip; the CLI must not repeat its checks.
        instance.check.assert_not_called()


def test_db_fix_continues_after_a_failed_database_and_reports_failure(repair_environment) -> None:
    env = repair_environment
    env.outcomes[0] = False
    assert not cli.fix_databases()
    assert [event[1] for event in env.events if event[0] == 'repair'] == env.entries
    for connection in env.connections:
        connection.stop.assert_called_once_with()


def test_db_fix_interrupt_stops_before_next_database_and_closes_connections(repair_environment) -> None:
    env = repair_environment
    env.outcomes[0] = KeyboardInterrupt()
    assert not cli.fix_databases()
    assert [event[1] for event in env.events if event[0] == 'repair'] == env.entries[:1]
    assert len(env.connections) == 2
    for connection in env.connections:
        connection.stop.assert_called_once_with()


def test_db_fix_signal_requests_cancel_and_restores_handlers(repair_environment, monkeypatch: pytest.MonkeyPatch) -> None:
    env = repair_environment
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    original = cli.check.DatabaseCheck.side_effect

    def verifier(*args):
        result = original(*args)

        def repair(*, cancel):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            assert cancel()
            raise KeyboardInterrupt

        result.repair.side_effect = repair
        return result

    monkeypatch.setattr(cli.check.DatabaseCheck, 'side_effect', verifier)
    assert not cli.fix_databases()
    assert len(env.instances) == 1
    assert {sig: signal.getsignal(sig) for sig in previous} == previous
    assert all(connection.stop.call_count == 1 for connection in env.connections)


def test_db_fix_connection_failure_is_reported_and_other_chains_are_checked(
    repair_environment, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = repair_environment
    original = cli.rpc.Connection.side_effect

    def connect(chain, url):
        connection = original(chain, url)
        if chain == ChainID.ETHEREUM:
            connection.start.return_value = False
        return connection

    monkeypatch.setattr(cli.rpc.Connection, 'side_effect', connect)
    assert not cli.fix_databases()
    assert [event[1] for event in env.events if event[0] == 'repair'] == env.entries[2:]
    for connection in env.connections:
        connection.stop.assert_called_once_with()


def test_db_fix_action_exits_nonzero_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    repair = Mock(return_value=False)
    monkeypatch.setattr(cli, 'fix_databases', repair)
    with pytest.raises(SystemExit) as error:
        cli.handle_option('db_fix', argparse.Namespace(db_fix=True))
    assert error.value.code == 1
    repair.assert_called_once_with()


def test_db_fix_action_returns_after_success(monkeypatch: pytest.MonkeyPatch) -> None:
    repair = Mock(return_value=True)
    monkeypatch.setattr(cli, 'fix_databases', repair)
    cli.handle_option('db_fix', argparse.Namespace(db_fix=True))
    repair.assert_called_once_with()


@pytest.mark.parametrize(('damaged', 'reason'), [
    (True, 'Deposit indices are not continuous.'),
    (False, 'WALLET RPC could not verify nextIndex at the saved block.'),
])
def test_pool_reports_failed_check_before_opening_or_polling(monkeypatch: pytest.MonkeyPatch,
                                                            damaged: bool, reason: str) -> None:
    instance: pool.Tornado = object.__new__(pool.Tornado)
    instance.initialized = False
    instance.database_damaged = False
    instance.chain = ChainID.SEPOLIA
    instance.symbol = Symbol.ETH
    instance.unit = TornadoUnit.UNIT_0_1
    instance.tag = 'test'
    instance.data_external = True
    instance.wallet_external = True
    instance.data_conn = SimpleNamespace(started=Mock(return_value=True))
    instance.wallet_conn = SimpleNamespace(started=Mock(return_value=True))
    instance.db = SimpleNamespace(open=Mock())
    instance.poller = SimpleNamespace(add_handler=Mock(), start=Mock())
    instance._stop_connections = Mock()
    verifier = SimpleNamespace(check=Mock(return_value=False), damaged=damaged, error=reason)
    factory = Mock(return_value=verifier)
    monkeypatch.setattr(pool.check, 'DatabaseCheck', factory)

    assert not instance.init(sync_only=True)
    assert instance.database_damaged is damaged
    assert instance.initialization_error == reason
    factory.assert_called_once_with(instance.chain, instance.symbol, instance.unit,
                                    instance.data_conn, instance.wallet_conn)
    verifier.check.assert_called_once_with()
    instance.db.open.assert_not_called()
    instance.poller.add_handler.assert_not_called()
    instance.poller.start.assert_not_called()
    instance._stop_connections.assert_called_once_with()
