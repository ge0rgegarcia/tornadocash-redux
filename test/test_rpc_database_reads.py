from concurrent.futures import ThreadPoolExecutor
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from requests.exceptions import Timeout
from unittest.mock import Mock
from web3.types import BlockData
import pytest

from blockchain import rpc
from util.mytype import ChainID


ADDRESS: ChecksumAddress = ChecksumAddress('0x' + '11' * 20)


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch):
    instance: rpc.Connection = rpc.Connection(ChainID.SEPOLIA, 'http://127.0.0.1:1')
    assert instance.start()
    monkeypatch.setattr(instance.w3.eth, 'get_balance', Mock(return_value=123))
    monkeypatch.setattr(instance.w3.eth, 'get_block', Mock(return_value={
        'number': 10, 'hash': HexBytes('22' * 32),
    }))
    try:
        yield instance
    finally:
        instance.stop()


@pytest.mark.parametrize('block', ['latest', 10])
def test_contract_state_read_preserves_arguments_and_block(block) -> None:
    contract: Mock = Mock(address=ADDRESS)
    contract.get_function_by_name.return_value.return_value.call.return_value = 4

    assert rpc.contract_call(contract, 'commitments', b'commitment', block_identifier=block) == 4

    contract.get_function_by_name.assert_called_once_with('commitments')
    contract.get_function_by_name.return_value.assert_called_once_with(b'commitment')
    contract.get_function_by_name.return_value.return_value.call.assert_called_once_with(block_identifier=block)


def test_contract_state_read_defaults_to_latest() -> None:
    contract: Mock = Mock(address=ADDRESS)
    rpc.contract_call(contract, 'nextIndex')
    contract.get_function_by_name.return_value.return_value.call.assert_called_once_with(block_identifier='latest')


def test_historical_balance_and_block_reads_use_exact_requested_block(connection: rpc.Connection) -> None:
    assert connection.balance(ADDRESS, block=10) == 123
    block: BlockData | rpc.Error = connection.block(10)
    assert block['number'] == 10
    assert block['hash'] == HexBytes('22' * 32)
    connection.w3.eth.get_balance.assert_called_once_with(ADDRESS, 10)
    connection.w3.eth.get_block.assert_called_once_with(10, full_transactions=False)


@pytest.mark.parametrize('method', ['balance', 'block'])
def test_database_read_failures_are_reported_without_falling_back_to_latest(
    connection: rpc.Connection, method: str,
) -> None:
    read: Mock = getattr(connection.w3.eth, 'get_balance' if method == 'balance' else 'get_block')
    read.side_effect = Timeout('Historical state unavailable')

    result = connection.balance(ADDRESS, block=10) if method == 'balance' else connection.block(10)

    assert isinstance(result, rpc.Error)
    assert result.code == rpc.ErrorCode.GATEWAY_TIMEOUT
    assert read.call_count == 1


def test_stopped_connection_does_not_query_balance_or_block(connection: rpc.Connection) -> None:
    balance: Mock = connection.w3.eth.get_balance
    block  : Mock = connection.w3.eth.get_block
    connection.stop()

    for result in (connection.balance(ADDRESS, block=10), connection.block(10)):
        assert isinstance(result, rpc.Error)
        assert result.code == rpc.ErrorCode.RPC_NOT_STARTED
    balance.assert_not_called()
    block.assert_not_called()


def test_shared_connection_reads_actual_chain_once_for_concurrent_callers(
    connection: rpc.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request: Mock = Mock(return_value='0x38')
    monkeypatch.setattr(connection.w3.manager, 'request_blocking', request)

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _: connection.remote_chain_id(), range(8)))

    # A mismatched provider must remain visible instead of returning the configured Sepolia ID.
    assert results == [56] * 8
    assert connection.start()
    assert connection.remote_chain_id() == 56
    request.assert_called_once_with('eth_chainId', [])


@pytest.mark.parametrize('invalid', [None, True, 'invalid', '0x0'])
def test_invalid_chain_id_response_is_not_cached(
    connection: rpc.Connection, monkeypatch: pytest.MonkeyPatch, invalid,
) -> None:
    request: Mock = Mock(side_effect=[invalid, hex(ChainID.SEPOLIA.value)])
    monkeypatch.setattr(connection.w3.manager, 'request_blocking', request)

    failed = connection.remote_chain_id()
    assert isinstance(failed, rpc.Error)
    assert failed.code == rpc.ErrorCode.RPC_INVALID_RESPONSE
    assert connection.remote_chain_id() == ChainID.SEPOLIA.value
    assert connection.remote_chain_id() == ChainID.SEPOLIA.value
    assert request.call_count == 2


def test_chain_id_request_exception_is_not_cached(connection: rpc.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    request: Mock = Mock(side_effect=[Timeout('Temporary failure'), hex(ChainID.SEPOLIA.value)])
    monkeypatch.setattr(connection.w3.manager, 'request_blocking', request)

    failed = connection.remote_chain_id()
    assert isinstance(failed, rpc.Error)
    assert failed.code == rpc.ErrorCode.GATEWAY_TIMEOUT
    assert connection.remote_chain_id() == ChainID.SEPOLIA.value
    assert connection.remote_chain_id() == ChainID.SEPOLIA.value
    assert request.call_count == 2


def test_reconnecting_resets_cached_chain_id(connection: rpc.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    previous: Mock = Mock(return_value=hex(ChainID.SEPOLIA.value))
    monkeypatch.setattr(connection.w3.manager, 'request_blocking', previous)
    assert connection.remote_chain_id() == ChainID.SEPOLIA.value
    connection.stop()
    assert connection._chain_id is None
    assert isinstance(connection.remote_chain_id(), rpc.Error)

    assert connection.start()
    current: Mock = Mock(return_value='0x38')
    monkeypatch.setattr(connection.w3.manager, 'request_blocking', current)
    assert connection.remote_chain_id() == 56
    assert connection.remote_chain_id() == 56
    previous.assert_called_once_with('eth_chainId', [])
    current.assert_called_once_with('eth_chainId', [])
