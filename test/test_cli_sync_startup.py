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
            assert not env.active, 'Resources closed while a database check was still running'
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
                                   wallet_conn=wallet_conn, reader=reader,
                                   init=Mock(side_effect=initialize),
                                   un_init=Mock(side_effect=lambda: close('un_init', identity)))
        with lock:
            env.instances.append(instance)
        return instance

    def synchronize(instances, keep):
        with lock:
            assert not env.active
            assert len([event for event in env.events if event[0] == 'checked']) == 4
            env.events.append(('sync',))
        return True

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


def test_sync_startup_checks_chains_in_parallel_and_waits_before_sync(startup: SimpleNamespace) -> None:
    env = startup
    barrier = Barrier(2)

    def initialize(instance):
        if instance.unit == env.units[0]:
            barrier.wait(timeout=5)
            env.sync.assert_not_called()
        return True

    env.on_init = initialize
    assert cli.sync_all_events(keep=True)
    instances, keep = env.sync.call_args.args
    assert keep
    assert [(instance.chain, instance.unit) for instance in instances] == [
        (chain, unit) for chain in env.chains for unit in env.units
    ]
    thread_ids = {event[2] for event in env.events if event[0] == 'init'}
    assert len(thread_ids) == 2
    for chain in env.chains:
        chain_instances = [instance for instance in instances if instance.chain == chain]
        first, second = chain_instances
        assert first.reader is second.reader
        assert first.data_conn is second.data_conn
        assert first.wallet_conn is second.wallet_conn
        assert first.data_conn is not first.wallet_conn
        assert first.reader.data_conn is first.data_conn
        sequence = [event[0] for event in env.events
                    if event[0] in ('init', 'checked') and event[1][0] == chain]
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


@pytest.mark.parametrize('outcome', [False, KeyboardInterrupt(), RuntimeError('check failed')])
def test_sync_startup_failure_settles_workers_before_cleanup(
    startup: SimpleNamespace, outcome: bool | BaseException,
) -> None:
    env = startup
    barrier = Barrier(2)
    failed = Event()

    def initialize(instance):
        if instance.unit == env.units[0]:
            barrier.wait(timeout=5)
            if instance.chain == ChainID.ETHEREUM:
                failed.set()
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
            assert failed.wait(timeout=5)
            # A sibling failure must not close this worker's resources mid-check.
            assert all(connection.stop.call_count == 0 for connection in env.connections)
            assert all(pool.un_init.call_count == 0 for pool in env.instances)
        return True

    env.on_init = initialize
    try:
        result = cli.sync_all_events(keep=False)
    except RuntimeError as error:
        assert isinstance(outcome, RuntimeError) and error is outcome
    else:
        assert result is False
    env.sync.assert_not_called()
    assert_closed(env)


def test_sync_startup_connection_failure_does_not_start_sync(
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
    env.sync.assert_not_called()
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
    assert any('Database checks in progress: 0/2 chains ready' in line for line in env.logs)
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
