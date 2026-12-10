from __future__ import annotations

from hexbytes import HexBytes
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

from blockchain import rpc, sync
from core import pool
from util.mytype import ChainID, Key, Symbol, TornadoUnit
import config


CHAIN = ChainID.ETHEREUM
ACCOUNT = '0x' + '11' * 20
PROXY = '0x' + '22' * 20
TOKEN = '0x' + '33' * 20
HASH = HexBytes('0x' + '44' * 32)


class Provider:
    def __init__(self, role: str, *, active: bool = False) -> None:
        self.role = role
        self.active = active
        self.start = Mock(side_effect=self._start)
        self.started = Mock(side_effect=lambda: self.active)
        self.stop = Mock(side_effect=self._stop)
        self.get_contract = Mock(side_effect=lambda address, abi, **kwargs:
                                 SimpleNamespace(provider=self, address=address))
        self.nonce = Mock(return_value=7)
        self.gas_price = Mock(return_value=1)
        self.sign_transaction = Mock(return_value=SimpleNamespace(hash=HASH))
        self.send_transaction = Mock(return_value=HASH)

    def _start(self) -> bool:
        self.active = True
        return True

    def _stop(self) -> None:
        self.active = False


@pytest.fixture
def providers(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(pool.check, 'DatabaseCheck', Mock(return_value=SimpleNamespace(check=Mock(return_value=True))))
    metadata = SimpleNamespace(
        proxy_address=PROXY,
        deployment={symbol: {TornadoUnit.UNIT_1: (ACCOUNT, 1)} for symbol in (Symbol.ETH, Symbol.DAI)},
        token_address={Symbol.DAI: TOKEN}, decimals={Symbol.ETH: 18, Symbol.DAI: 18},
    )
    monkeypatch.setattr(pool.helper_func, 'load_metadata', lambda: {CHAIN: metadata})
    monkeypatch.setattr(config, 'RPC_URLS_DATA', {CHAIN: 'mock://data/ethereum'}, raising=False)
    monkeypatch.setattr(config, 'RPC_URLS_WALLET', {CHAIN: 'mock://wallet/ethereum'}, raising=False)
    database = SimpleNamespace(open=Mock(return_value=True), check_integrity=Mock(return_value=True), close=Mock())
    monkeypatch.setattr(pool.database, 'create', lambda _: database)
    monkeypatch.setattr(pool.zk.circuit, 'create', Mock())
    created = {}

    def rpc_conn(chain, url):
        assert chain == CHAIN
        assert url in (config.RPC_URLS_DATA[chain], config.RPC_URLS_WALLET[chain])
        role = 'data' if url == config.RPC_URLS_DATA[chain] else 'wallet'
        result = Provider(role)
        created[role] = result
        return result

    monkeypatch.setattr(pool.rpc, 'Connection', Mock(side_effect=rpc_conn))
    return SimpleNamespace(created=created, database=database)


@pytest.mark.parametrize('symbol', [Symbol.ETH, Symbol.DAI])
def test_default_pool_separates_event_provider_and_contract_provider(providers, symbol) -> None:
    tornado = pool.Tornado(CHAIN, symbol, TornadoUnit.UNIT_1)
    data_conn, wallet_conn = providers.created['data'], providers.created['wallet']
    try:
        assert tornado.data_conn is data_conn
        assert tornado.wallet_conn is wallet_conn
        assert tornado.poller.data_conn is data_conn
        assert tornado.poller.reader.data_conn is data_conn
        assert tornado.proxy_contract.provider is wallet_conn
        assert tornado.deployment_contract.provider is wallet_conn
        if symbol == Symbol.DAI:
            assert tornado.token_contract.provider is wallet_conn
        data_conn.get_contract.assert_not_called()
        assert wallet_conn.get_contract.call_count == (3 if symbol == Symbol.DAI else 2)
        assert tornado.init(sync_only=True)
    finally:
        tornado.un_init()
    for rpc_conn in (data_conn, wallet_conn):
        rpc_conn.start.assert_called()
        rpc_conn.stop.assert_called_once()


@pytest.mark.parametrize('external_role', ['data', 'wallet'])
def test_pool_preserves_external_provider_and_stops_its_other_provider(providers, external_role) -> None:
    external = Provider(external_role, active=True)
    kwargs = {'data_conn' if external_role == 'data' else 'wallet_conn': external}
    tornado = pool.Tornado(CHAIN, Symbol.ETH, TornadoUnit.UNIT_1, **kwargs)
    owned_role = 'wallet' if external_role == 'data' else 'data'
    assert set(providers.created) == {owned_role}
    owned = providers.created[owned_role]
    try:
        assert tornado.wallet_conn is (external if external_role == 'wallet' else owned)
        assert tornado.data_conn is (external if external_role == 'data' else owned)
        assert tornado.init(sync_only=True)
    finally:
        tornado.un_init()
    owned.stop.assert_called_once()
    external.start.assert_not_called()
    external.stop.assert_not_called()
    assert external.active


def test_shared_reader_supplies_data_without_becoming_the_wallet_provider(providers) -> None:
    data_conn = Provider('data', active=True)
    reader = sync.ChainReader(data_conn, expected_chain_id=CHAIN.value)
    tornado = pool.Tornado(CHAIN, Symbol.ETH, TornadoUnit.UNIT_1, reader=reader)
    wallet_conn = providers.created['wallet']
    try:
        assert set(providers.created) == {'wallet'}
        assert tornado.data_conn is data_conn
        assert tornado.wallet_conn is wallet_conn
        assert tornado.poller.reader is reader
        assert tornado.init(sync_only=True)
    finally:
        tornado.un_init()
    data_conn.stop.assert_not_called()
    wallet_conn.stop.assert_called_once()


def test_reader_cannot_silently_override_an_explicit_data_provider(providers) -> None:
    wallet_conn, data_conn, other_data = (Provider(role, active=True) for role in ('wallet', 'data', 'other-data'))
    with pytest.raises(ValueError, match='reader.*data RPC'):
        pool.Tornado(CHAIN, Symbol.ETH, TornadoUnit.UNIT_1, wallet_conn,
                     data_conn=data_conn, reader=sync.ChainReader(other_data))
    assert not providers.created
    for rpc_conn in (wallet_conn, data_conn, other_data):
        rpc_conn.stop.assert_not_called()


@pytest.mark.parametrize('stopped_role', ['data', 'wallet'])
def test_initialization_requires_both_external_providers(providers, stopped_role) -> None:
    data_conn = Provider('data', active=stopped_role != 'data')
    wallet_conn = Provider('wallet', active=stopped_role != 'wallet')
    tornado = pool.Tornado(CHAIN, Symbol.ETH, TornadoUnit.UNIT_1, wallet_conn, data_conn=data_conn)
    assert not tornado.init(sync_only=True)
    providers.database.open.assert_not_called()
    data_conn.start.assert_not_called()
    wallet_conn.start.assert_not_called()
    tornado.un_init()
    data_conn.stop.assert_not_called()
    wallet_conn.stop.assert_not_called()


@pytest.mark.parametrize('failure', ['integrity', 'register', 'shutdown'])
def test_pool_failure_releases_sqlite_worker_and_wal_files(providers, monkeypatch, tmp_path, failure) -> None:
    path = tmp_path / 'pool.sqlite'
    unit = TornadoUnit.UNIT_1
    monkeypatch.setitem(config.DATABASE_PATHS[CHAIN][Symbol.ETH], unit, str(path))
    tornado = pool.Tornado(CHAIN, Symbol.ETH, unit)
    tornado.db = pool.database.SQLite()

    def fail(*args, **kwargs):
        assert Path(f'{path}-wal').exists()
        assert Path(f'{path}-shm').exists()
        raise RuntimeError('simulated failure')

    try:
        if failure == 'shutdown':
            assert tornado.init(sync_only=True)
            monkeypatch.setattr(tornado.poller, 'remove_all_handlers', fail)
            with pytest.raises(RuntimeError, match='simulated failure'):
                tornado.un_init()
        else:
            target, method = ((tornado.db, 'check_integrity') if failure == 'integrity'
                              else (tornado.poller, 'add_handler'))
            monkeypatch.setattr(target, method, fail)
            with pytest.raises(RuntimeError, match='simulated failure'):
                tornado.init(sync_only=True)
        assert tornado.db.taskq.worker is None
        assert path.is_file()
        assert not Path(f'{path}-wal').exists()
        assert not Path(f'{path}-shm').exists()
    finally:
        tornado.un_init()


def test_contract_queries_and_unsigned_builds_use_wallet_provider(providers, monkeypatch) -> None:
    tornado = pool.Tornado(CHAIN, Symbol.DAI, TornadoUnit.UNIT_1)
    wallet_conn, data_conn = tornado.wallet_conn, tornado.data_conn
    builds, queries = [], []

    def build(contract, method, transaction, *args):
        builds.append((contract.provider, method))
        return {**transaction, 'to': contract.address, 'data': '0x01'}

    def query(contract, method, *args):
        queries.append((contract.provider, method))
        return True

    monkeypatch.setattr(pool.rpc, 'contract_build_tx', build)
    monkeypatch.setattr(pool.rpc, 'contract_call', query)
    try:
        assert tornado.init(sync_only=True)
        assert tornado.note_deposited(HASH)
        assert tornado.note_withdrawn(HASH)
        assert tornado.approve_tx(ACCOUNT)['nonce'] == 7
        assert tornado.deposit_tx(HASH, ACCOUNT)['nonce'] == 7
        assert tornado.withdraw_tx(SimpleNamespace(nullifier_hash=HASH), ACCOUNT, ACCOUNT,
                                   SimpleNamespace(root=HASH), {'solidity': {'proof': '0x01'}})['nonce'] == 7
        assert queries == [(wallet_conn, 'commitments'), (wallet_conn, 'nullifierHashes')]
        assert builds == [(wallet_conn, 'approve'), (wallet_conn, 'deposit'), (wallet_conn, 'withdraw')]
        assert wallet_conn.nonce.call_count == 3
        data_conn.nonce.assert_not_called()
        data_conn.get_contract.assert_not_called()
    finally:
        tornado.un_init()


def test_direct_send_signs_and_submits_only_on_wallet_provider(providers, monkeypatch) -> None:
    tornado = pool.Tornado(CHAIN, Symbol.ETH, TornadoUnit.UNIT_1)
    wallet_conn, data_conn = tornado.wallet_conn, tornado.data_conn
    key = object.__new__(Key)
    monkeypatch.setattr(Key, 'eth_address', lambda _: ACCOUNT)
    monkeypatch.setattr(pool.rpc, 'contract_build_tx', lambda contract, method, transaction, *args:
                        {**transaction, 'to': contract.address, 'data': '0x01'})
    try:
        assert tornado.init(sync_only=True)
        assert tornado.deposit(HASH, key) == HASH
        wallet_conn.nonce.assert_called_once_with(ACCOUNT)
        wallet_conn.sign_transaction.assert_called_once()
        wallet_conn.send_transaction.assert_called_once_with(wallet_conn.sign_transaction.return_value)
        data_conn.nonce.assert_not_called()
        data_conn.sign_transaction.assert_not_called()
        data_conn.send_transaction.assert_not_called()
    finally:
        tornado.un_init()


def test_standalone_event_poller_defaults_to_data_provider(providers) -> None:
    poller = sync.PoolPoller(CHAIN)
    assert set(providers.created) == {'data'}
    assert poller.data_conn is providers.created['data']


def test_uninitialized_pool_releases_owned_connections_and_can_restart(providers) -> None:
    tornado = pool.Tornado(CHAIN, Symbol.ETH, TornadoUnit.UNIT_1)
    data_conn, wallet_conn = tornado.data_conn, tornado.wallet_conn
    tornado.un_init()
    providers.database.close.assert_not_called()
    assert not data_conn.active and not wallet_conn.active
    assert tornado.init(sync_only=True)
    assert data_conn.active and wallet_conn.active
    tornado.un_init()
    assert data_conn.stop.call_count == wallet_conn.stop.call_count == 2


@pytest.mark.parametrize(('external_role', 'failure_stage'), [
    (None, 'data_start'), (None, 'wallet_start'), (None, 'contract'),
    ('data', 'wallet_start'), ('wallet', 'data_start'),
    ('data', 'contract'), ('wallet', 'contract'),
])
def test_constructor_failure_immediately_releases_only_owned_providers(providers, monkeypatch,
                                                                      external_role, failure_stage) -> None:
    factory = pool.rpc.Connection.side_effect
    external = Provider(external_role, active=True) if external_role else None

    def rpc_conn(chain, url):
        result = factory(chain, url)
        if failure_stage == result.role + '_start':
            result.start.side_effect = lambda: False
        if failure_stage == 'contract' and result.role == 'wallet':
            result.get_contract.return_value = rpc.Error(rpc.ErrorCode.RPC_INVALID_RESPONSE, ())
            result.get_contract.side_effect = None
        return result

    if failure_stage == 'contract' and external_role == 'wallet':
        external.get_contract.return_value = rpc.Error(rpc.ErrorCode.RPC_INVALID_RESPONSE, ())
        external.get_contract.side_effect = None
    monkeypatch.setattr(pool.rpc, 'Connection', rpc_conn)
    kwargs = ({'data_conn' if external_role == 'data' else 'wallet_conn': external}
              if external_role else {})
    with pytest.raises(RuntimeError) as failure:
        pool.Tornado(CHAIN, Symbol.ETH, TornadoUnit.UNIT_1, **kwargs)
    # Keep the traceback alive: cleanup must not depend on object finalization.
    assert failure.value
    for role, current in providers.created.items():
        assert not current.active
        if failure_stage == 'contract' or (role == 'data' and failure_stage == 'wallet_start'):
            current.stop.assert_called_once()
    if external is not None:
        external.start.assert_not_called()
        external.stop.assert_not_called()
        assert external.active


def test_missing_abi_never_starts_or_stops_external_providers(providers, monkeypatch, tmp_path) -> None:
    data_conn, wallet_conn = Provider('data', active=True), Provider('wallet', active=True)
    monkeypatch.setattr(config, 'TORNADO_PROXY_ABI_PATH', str(tmp_path / 'missing-proxy-abi.json'))
    with pytest.raises(FileNotFoundError) as failure:
        pool.Tornado(CHAIN, Symbol.ETH, TornadoUnit.UNIT_1, wallet_conn, data_conn=data_conn)
    assert failure.value
    assert not providers.created
    for current in (data_conn, wallet_conn):
        current.start.assert_not_called()
        current.stop.assert_not_called()
