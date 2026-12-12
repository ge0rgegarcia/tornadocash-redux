from __future__ import annotations

from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
import signal

from util.mytype import ChainID, Symbol, TornadoUnit
import cli


@pytest.fixture
def startup(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    chains = (ChainID.ETHEREUM, ChainID.BSC)
    units = (TornadoUnit.UNIT_0_1, TornadoUnit.UNIT_1)
    symbols = {ChainID.ETHEREUM: Symbol.ETH, ChainID.BSC: Symbol.BNB}
    metadata = {
        chain: SimpleNamespace(deployment={symbols[chain]: {unit: None for unit in units}})
        for chain in chains
    }
    lock = Lock()
    env = SimpleNamespace(chains=chains, units=units, symbols=symbols, metadata=metadata,
                          events=[], logs=[], instances=[], connections=[], active=set(),
                          on_init=lambda instance: True)

    def log(_tag, message, *args, **kwargs):
        with lock:
            env.logs.append(str(message))
            env.events.append(('log', str(message)))

    def close(kind, identity):
        with lock:
            assert not any(item[0] == identity[0] for item in env.active), 'Closed a resource still in use by this chain'
            env.events.append((kind, identity))

    def connect(chain, url):
        def start():
            with lock:
                assert env.logs and 'parallel' in env.logs[0]
                env.events.append(('connect', chain, url))
            return True

        connection = SimpleNamespace(chain=chain, url=url, start=Mock(side_effect=start),
                                     stop=Mock(side_effect=lambda: close('stop', (chain, url))))
        with lock:
            env.connections.append(connection)
        return connection

    def tornado(chain, symbol, unit, wallet_conn, *, data_conn, reader):
        identity = chain, symbol, unit

        def initialize(*, sync_only):
            assert sync_only
            with lock:
                assert not any(key[0] == chain for key in env.active)
                env.active.add(identity)
                env.events.append(('init', identity, get_ident()))
                assert any('checking database' in line.lower()
                           and cli.chain_to_string(chain) in line.lower() for line in env.logs)
            try:
                return env.on_init(instance)
            finally:
                with lock:
                    env.active.remove(identity)
                    env.events.append(('checked', identity))

        instance = SimpleNamespace(chain=chain, symbol=symbol, unit=unit, data_conn=data_conn,
                                   wallet_conn=wallet_conn, reader=reader, initialization_error='RPC verification unavailable',
                                   init=Mock(side_effect=initialize),
                                   un_init=Mock(side_effect=lambda: close('un_init', identity)))
        with lock:
            env.instances.append(instance)
        return instance

    def synchronize(instances, keep, cancel):
        chain = instances[0].chain
        with lock:
            assert not any(item[0] == chain for item in env.active)
            assert [item.unit for item in instances] == list(units)
            env.events.append(('sync', chain))
        return not cancel()

    env.sync = Mock(side_effect=synchronize)
    monkeypatch.setattr(cli.helper_func, 'load_metadata', lambda: metadata)
    monkeypatch.setattr(cli.config, 'RPC_URLS_DATA', {chain: f'mock://data/{chain.name}' for chain in chains})
    monkeypatch.setattr(cli.config, 'RPC_URLS_WALLET', {chain: f'mock://wallet/{chain.name}' for chain in chains})
    monkeypatch.setattr(cli.rpc, 'Connection', connect)
    monkeypatch.setattr(cli, 'Tornado', tornado)
    monkeypatch.setattr(cli, '_sync_pools', env.sync)
    for level in ('info', 'warn', 'error'):
        monkeypatch.setattr(cli.log, level, log)
    return env


def assert_closed(env: SimpleNamespace) -> None:
    assert not env.active
    for instance in env.instances:
        instance.init.assert_called_once_with(sync_only=True)
        instance.un_init.assert_called_once_with()
    for connection in env.connections:
        connection.stop.assert_called_once_with()


def test_sync_startup_checks_chains_in_parallel_and_starts_each_ready_chain(startup: SimpleNamespace) -> None:
    env = startup
    barrier = Barrier(2)
    eth_synced = Event()
    original_sync = env.sync.side_effect

    def initialize(instance):
        if instance.unit == env.units[0]:
            barrier.wait(timeout=5)
            if instance.chain == ChainID.BSC:
                assert eth_synced.wait(timeout=5)
        return True

    def synchronize(instances, keep, cancel):
        result = original_sync(instances, keep, cancel)
        if instances[0].chain == ChainID.ETHEREUM:
            eth_synced.set()
        return result

    env.sync.side_effect = synchronize
    env.on_init = initialize
    assert cli.sync_all_events(keep=False)
    assert env.sync.call_count == 2
    assert [call.args[0][0].chain for call in env.sync.call_args_list] == list(env.chains)
    assert len({event[2] for event in env.events if event[0] == 'init'}) == 2
    for call in env.sync.call_args_list:
        (first, second), keep, _ = call.args
        assert not keep
        assert first.chain == second.chain
        assert first.reader is second.reader
        assert first.data_conn is second.data_conn
        assert first.wallet_conn is second.wallet_conn
        assert first.data_conn is not first.wallet_conn
        assert first.reader.data_conn is first.data_conn
        sequence = [event[0] for event in env.events
                    if event[0] in ('init', 'checked') and event[1][0] == first.chain]
        assert sequence == ['init', 'checked', 'init', 'checked']
    assert_closed(env)


def test_sync_startup_logs_before_checks_and_reports_completion(startup: SimpleNamespace) -> None:
    env = startup
    assert cli.sync_all_events(keep=False)
    assert '4 databases' in env.logs[0] and '2 chains' in env.logs[0]
    checking = [line for line in env.logs if 'checking database' in line.lower()]
    assert len(checking) == 4
    for chain in env.chains:
        lines = [line for line in checking if cli.chain_to_string(chain) in line.lower()]
        assert len(lines) == 2
        assert '(1/2)' in lines[0] and '(2/2)' in lines[1]
    assert len([line for line in env.logs if '2 databases ready' in line]) == 2
    final_log = next(index for index, event in enumerate(env.events)
                     if event[0] == 'log' and 'starting synchronization' in event[1])
    sync = next(index for index, event in enumerate(env.events) if event[0] == 'sync')
    assert final_log < sync
    assert_closed(env)


@pytest.mark.parametrize('outcome', [False, RuntimeError('check failed')])
def test_sync_startup_failure_only_stops_affected_chain(startup: SimpleNamespace, outcome) -> None:
    env = startup

    def initialize(instance):
        if instance.chain == ChainID.ETHEREUM and instance.unit == env.units[-1]:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return True

    env.on_init = initialize
    assert cli.sync_all_events(keep=False) is False
    env.sync.assert_called_once()
    assert [pool.chain for pool in env.sync.call_args.args[0]] == [ChainID.BSC] * 2
    assert 'Chains synchronized: bsc; incomplete: ethereum' in env.logs
    assert_closed(env)


@pytest.mark.parametrize('keep', [False, True])
def test_sync_all_rpc_failure_does_not_cancel_healthy_chain_until_signal(startup: SimpleNamespace,
                                                                        keep: bool) -> None:
    env = startup
    bsc_failed = Event()
    original_log = cli.log.warn

    def log_warn(tag, message):
        original_log(tag, message)
        if 'bsc synchronization incomplete' in message:
            bsc_failed.set()

    def synchronize(instances, mode, cancel):
        assert instances[0].chain == ChainID.ETHEREUM
        assert mode is keep
        assert bsc_failed.wait(timeout=5)
        assert not cancel()
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        assert cancel()
        return False

    env.on_init = lambda instance: instance.chain != ChainID.BSC
    env.sync.side_effect = synchronize
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli.log, 'warn', log_warn)
        assert cli.sync_all_events(keep=keep) is False
    env.sync.assert_called_once()
    assert_closed(env)


def test_sync_startup_connection_failure_does_not_start_affected_chain(
    startup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = startup
    create = cli.rpc.Connection

    def connect(chain, url):
        connection = create(chain, url)
        if chain == ChainID.ETHEREUM and '/data/' in url:
            connection.start.return_value = False
            connection.start.side_effect = None
        return connection

    monkeypatch.setattr(cli.rpc, 'Connection', connect)
    assert cli.sync_all_events(keep=False) is False
    env.sync.assert_called_once()
    assert all(item.chain == ChainID.BSC for item in env.sync.call_args.args[0])
    assert_closed(env)


def test_sync_startup_reports_progress_while_checks_are_waiting(
    startup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = startup
    proceed = Event()
    original_wait = cli.wait
    waits = []

    def initialize(instance):
        assert proceed.wait(timeout=5)
        return True

    def wait(futures, *, timeout, return_when):
        waits.append(timeout)
        if len(waits) == 1:
            return set(), set(futures)
        proceed.set()
        return original_wait(futures, timeout=timeout, return_when=return_when)

    env.on_init = initialize
    monkeypatch.setattr(cli, 'wait', wait)
    assert cli.sync_all_events(keep=False)
    assert waits[0] == 5
    assert any('Database checks in progress: bsc, ethereum' in line for line in env.logs)
    assert_closed(env)


def test_sync_startup_signal_stops_before_next_pool_and_restores_handlers(startup: SimpleNamespace) -> None:
    env = startup
    barrier = Barrier(2)
    signalled = Event()
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def initialize(instance):
        barrier.wait(timeout=5)
        if instance.chain == ChainID.ETHEREUM:
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            signalled.set()
        else:
            assert signalled.wait(timeout=5)
        return True

    env.on_init = initialize
    assert cli.sync_all_events(keep=False) is False
    env.sync.assert_not_called()
    assert len(env.instances) == 2
    assert {sig: signal.getsignal(sig) for sig in previous} == previous
    assert_closed(env)
