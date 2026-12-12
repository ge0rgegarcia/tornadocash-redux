"""Local WebSocket backend; www/ is an independent static frontend."""

from __future__ import annotations

from dataclasses import dataclass, field
from eth_typing import ChecksumAddress
from functools import partial
from hexbytes import HexBytes
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from web3 import Web3
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
import asyncio
import json
import re
import signal
import threading

from blockchain import rpc
from blockchain.sync import ChainReader, EventDeposit, EventWithdraw
from core import batch_tx
from core.pool import Tornado
from util import helper_func, log
from util.mytype import ChainID, chain_to_string, Metadata, Note, Symbol, SymbolType, TornadoUnit
import config


STATUS_MESSAGES: dict[str, str] = {
    'starting'    : 'Waiting to initialize.',
    'initializing': 'Opening and checking the local database.',
    'connecting'  : 'Waiting for a response from the blockchain RPC.',
    'retrying'    : 'RPC request failed. Retrying; synchronization is paused.',
    'syncing'     : 'Synchronizing deposit and withdrawal events.',
    'ready'       : 'Synchronized with the blockchain RPC.',
    'stopped'     : 'Event polling has stopped.',
    'error'       : 'Backend initialization or synchronization failed.',
}

ACTIVITY_MESSAGES: dict[str, str] = {
    'fetching_head'  : 'Fetching the latest block from RPC.',
    'fetching_events': 'Fetching deposit and withdrawal events from RPC.',
    'retry_wait'     : 'Waiting before the next RPC retry.',
    'persisting'     : 'Saving events to the local database.',
    'idle'           : '',
    'creating_note'  : 'Creating a note.',
    'checking_note'  : 'Checking the note on chain.',
    'checking_tx'    : 'Checking the transaction receipt.',
    'syncing'        : 'Syncing with the blockchain RPC.',
    'building_tree'  : 'Preparing the withdrawal Merkle tree.',
    'proving'        : 'Preparing and verifying the withdrawal proof.',
    'relaying'       : 'Preparing and submitting the relayer withdrawal.',
    'approving'      : 'Building the token approval transaction.',
    'depositing'     : 'Building the deposit transaction.',
}


def encode_wallet_format_tx(value: Any) -> Any:
    """Encode Python transaction quantities for an EIP-1193 wallet."""
    if rpc.is_error(value):
        if value.code == rpc.ErrorCode.GAS_LIMIT_EXCEEDED:
            raise RuntimeError(batch_tx.GAS_LIMIT_MESSAGE)
        raise RuntimeError(f'Could not build transaction: {value}')
    if value is None:
        raise RuntimeError('Could not build transaction. Check backend logs; ERC20 deposits need token approval first.')
    if isinstance(value, bytes):
        return HexBytes(value).to_0x_hex()
    if isinstance(value, int):
        return hex(value)
    if isinstance(value, dict):
        return {key: encode_wallet_format_tx(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode_wallet_format_tx(item) for item in value]
    return value


@dataclass
class Instance:
    chain            : ChainID
    symbol           : Symbol
    unit             : TornadoUnit
    tornado          : Tornado | None               = None
    error            : str | None                   = None
    lock             : threading.Lock               = field(default_factory=threading.Lock)
    totals           : tuple[int, int]              = (0, 0)
    phase            : str                          = 'starting'
    activity         : str | None                   = None
    progress         : str | None                   = None
    progress_callback: Callable[[str], None] | None = None


class Counters(Tornado.Handler):

    def __init__(self, item: Instance) -> None:
        self.item: Instance = item

    def on_sync(self, block_from: int, block_to: int, deposits: list[EventDeposit], withdrawals: list[EventWithdraw]) -> None:
        deposited, withdrawn = self.item.totals
        self.item.totals = deposited + len(deposits), withdrawn + len(withdrawals)

    def on_progress(self, message: str) -> None:
        callback: Callable[[str], None] | None = self.item.progress_callback
        if callback is not None:
            callback(message)


class Backend:

    def __init__(self, chains: set[ChainID]) -> None:
        self.metadata    : dict[ChainID, Metadata]       = helper_func.load_metadata()
        self.instances   : dict[str, Instance]           = {}
        self.data_conns  : dict[ChainID, rpc.Connection] = {}
        self.wallet_conns: dict[ChainID, rpc.Connection] = {}
        self.stopping    : bool                          = False
        for chain, meta in self.metadata.items():
            if chain not in chains:
                continue
            for symbol, units in meta.deployment.items():
                for unit in units:
                    name: str = f'{chain_to_string(chain)}-{symbol.value}-{unit.value}'
                    self.instances[name] = Instance(chain, symbol, unit)

    async def start(self) -> None:
        async def start_chain(chain: ChainID) -> None:
            items: list[Instance] = [item for item in self.instances.values() if item.chain == chain]
            role: str = 'DATA'
            try:
                if self.stopping:
                    return
                for item in items:
                    item.phase = 'connecting'
                data_conn: rpc.Connection = rpc.Connection(chain, config.RPC_URLS_DATA[chain])
                self.data_conns[chain] = data_conn
                if not await asyncio.to_thread(data_conn.start):
                    raise RuntimeError('RPC connection failed to start')
                if self.stopping:
                    return
                role = 'WALLET'
                wallet_conn: rpc.Connection = rpc.Connection(chain, config.RPC_URLS_WALLET[chain])
                self.wallet_conns[chain] = wallet_conn
                if not await asyncio.to_thread(wallet_conn.start):
                    raise RuntimeError('Wallet RPC connection failed to start')
                if self.stopping:
                    return
                reader: ChainReader = ChainReader(data_conn, expected_chain_id=chain.value)
            except Exception:
                message: str = f'{role} RPC initialization failed.'
                log.error('WebUI', f'{chain_to_string(chain)}: {message}')
                for item in items:
                    item.error = message
            else:
                # A chain shares its RPC workers. Queue one check at a time so a slow
                # endpoint cannot occupy the threads serving other chains and clients.
                for item in items:
                    if self.stopping:
                        return
                    await asyncio.to_thread(self._start, item, reader)
            if not any(item.tornado is not None for item in items):
                for connections in (self.data_conns, self.wallet_conns):
                    if chain in connections:
                        try:
                            await asyncio.to_thread(connections[chain].stop)
                            del connections[chain]
                        except Exception as error:
                            log.error('WebUI', f'{chain_to_string(chain)} RPC shutdown failed: {type(error).__name__}')

        results: list[Any] = await asyncio.gather(*(start_chain(chain) for chain in {item.chain for item in self.instances.values()}),
                                                 return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    def _start(self, item: Instance, reader: ChainReader) -> None:
        with item.lock:
            if self.stopping:
                return
            tornado: Tornado | None = None
            try:
                item.phase = 'initializing'
                chain     : ChainID        = item.chain
                data_conn  : rpc.Connection = self.data_conns[chain]
                wallet_conn: rpc.Connection = self.wallet_conns[chain]
                tornado = Tornado(chain, item.symbol, item.unit, wallet_conn, data_conn=data_conn, reader=reader)
                if not tornado.init(sync_only=True):
                    item.error = tornado.initialization_error or 'Instance initialization failed.'
                    return
                totals: tuple[int, int] | None = tornado.db.get_event_counts()
                if totals is None:
                    item.error = 'Could not read event counts.'
                    return
                item.totals = totals
                if self.stopping:
                    return
                tornado.add_handler(Counters(item))
                if not tornado.start_sync():
                    item.error = 'Could not start synchronization.'
                    return
                item.tornado = tornado
            except Exception:
                item.error = 'Instance initialization failed.'
            finally:
                if item.error:
                    log.error('WebUI', f'{chain_to_string(item.chain)} {item.unit.value} {item.symbol.value}: {item.error}')
                if tornado is not None and item.tornado is None:
                    try:
                        tornado.un_init()
                    except Exception as error:
                        log.error('WebUI', f'{chain_to_string(item.chain)} {item.unit.value} {item.symbol.value} '
                                           f'cleanup failed: {type(error).__name__}')

    def status(self) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        for name, item in self.instances.items():
            meta: Metadata = self.metadata[item.chain]
            tornado: Tornado | None = item.tornado
            deposited, withdrawn = item.totals
            sync: dict[str, Any] = tornado.poller.status() if tornado else {
                'synced_block'    : None,
                'latest_block'    : None,
                'start_block'     : None,
                'remaining_blocks': None,
                'progress'        : None,
                'deposits'        : 0,
                'withdrawals'     : 0,
                'error'           : item.error,
            }
            if tornado:
                phase: str = sync['phase']
            else:
                phase = 'error' if item.error else item.phase
            ready   : bool       = phase == 'ready'
            activity: str | None = item.activity or sync.get('activity')
            state   : str        = phase
            working : bool       = bool(item.activity) and phase not in ('error', 'stopped')
            if working:
                state = activity if activity in ('syncing', 'building_tree', 'proving', 'relaying') else 'working'
            message: str = (item.progress or ACTIVITY_MESSAGES[activity]) if working else (item.error or STATUS_MESSAGES[phase])
            if phase not in ('syncing', 'ready'):
                sync['progress'] = sync['remaining_blocks'] = None
            rows.append({
                **sync,
                'id'                : name,
                'chain'             : chain_to_string(item.chain),
                'chain_id'          : item.chain.value,
                'symbol'            : item.symbol.value,
                'unit'              : item.unit.value,
                'address'           : meta.deployment[item.symbol][item.unit][0],
                'decimals'          : meta.decimals[item.symbol],
                'native'            : helper_func.get_symbol_type(item.symbol) == SymbolType.NATIVE,
                'deposits_total'    : deposited,
                'withdrawals_total' : withdrawn,
                'anonymity_set'     : deposited,
                'last_update_sec'   : tornado.last_update_sec if tornado else None,
                'state'             : state,
                'sync_state'        : phase,
                'ready'             : ready,
                'message'           : message,
                'activity'          : ACTIVITY_MESSAGES.get(activity, ''),
                'sync_activity'     : ACTIVITY_MESSAGES.get(sync.get('activity'), ''),
                'operation_progress': item.progress if working else None,
            })
        return {
            'type'                    : 'status',
            'ready'                   : not self.stopping and bool(rows) and all(row['ready'] for row in rows),
            'stopping'                : self.stopping,
            'instances'               : rows,
            'relayer_fee_rate'        : config.RELAYER_FEE_RATE,
            'walletconnect_project_id': config.WEBUI_WALLETCONNECT_PROJECT_ID,
        }

    def dispatch(self, method: str, params: dict[str, Any], cancelled: threading.Event | None = None,
                 progress: Callable[[str], None] | None = None) -> dict[str, Any]:
        if method == 'status':
            return self.status()
        if method in ('create_notes', 'deploy_batch', 'approve_batch', 'deposit_batch', 'withdraw_batch', 'note_status_batch'):
            return self._dispatch_batch(method, params, cancelled, progress)

        def check_cancelled() -> None:
            if self.stopping:
                raise ValueError('Backend is shutting down. Operations are locked.')
            if cancelled is not None and cancelled.is_set():
                raise ValueError('Request was cancelled.')

        fields: dict[str, tuple[str, ...]] = {
            'create_note'   : ('instance',),
            'approve'       : ('instance', 'account'),
            'deposit'       : ('instance', 'account', 'note'),
            'withdraw'      : ('note', 'recipient', 'account'),
            'relay_withdraw': ('note', 'recipient', 'relayer'),
            'note_status'   : ('note',),
            'receipt'       : ('instance', 'hash'),
        }
        if method not in fields:
            raise ValueError('Unknown method.')
        if not isinstance(params, dict):
            raise ValueError('params must be an object.')
        for field in fields[method]:
            if not isinstance(params.get(field), str) or not params[field].strip():
                raise ValueError(f'Missing or invalid field: {field}.')
        check_cancelled()
        name: str | None = params.get('instance')
        if 'note' in fields[method]:
            parsed: tuple[ChainID, Symbol, TornadoUnit, Note] | None = Note.from_text(params['note'])
            if parsed is None:
                raise ValueError('Invalid Tornado note.')
            chain, symbol, unit, note = parsed
            note_instance: str = f'{chain_to_string(chain)}-{symbol.value}-{unit.value}'
            if method == 'deposit' and name != note_instance:
                raise ValueError('Note belongs to a different instance.')
            name = note_instance
        addresses: dict[str, ChecksumAddress] = {}
        for field in ('account', 'recipient'):
            if field in fields[method]:
                if not Web3.is_address(params[field]):
                    raise ValueError(f'Invalid {field} address.')
                addresses[field] = Web3.to_checksum_address(params[field])
        item: Instance | None = self.instances.get(name)
        if item is None or (method != 'create_note' and item.tornado is None):
            raise ValueError('Instance is unavailable.')
        if not item.lock.acquire(blocking=False):
            raise ValueError('Instance is busy. Please wait for the current operation.')

        def report(message: str) -> None:
            if item.progress_callback is not report:
                return
            check_cancelled()
            item.progress = message
            if progress:
                progress(message)

        try:
            item.progress_callback = report
            check_cancelled()
            if method == 'create_note':
                return self._create_note(item, check_cancelled, report)
            if method == 'receipt':
                return self._receipt(item, params['hash'], check_cancelled, report, params.get('transaction'))
            if method == 'note_status':
                return self._note_status(item, name, note, check_cancelled, report)
            if method in ('withdraw', 'relay_withdraw'):
                self._prepare_tree(item, cancelled, check_cancelled, report)
            if method == 'approve':
                return self._approve(item, addresses['account'], check_cancelled, report)
            if method == 'deposit':
                return self._deposit(item, note, addresses['account'], check_cancelled, report)
            if method == 'withdraw':
                return self._withdraw(item, note, addresses['account'], addresses['recipient'], check_cancelled, report)
            return self._relay_withdraw(item, note, addresses['recipient'], params['relayer'], cancelled, check_cancelled, report)
        finally:
            item.progress_callback = None
            item.progress = None
            item.activity = None
            item.lock.release()

    def _dispatch_batch(self, method: str, params: dict[str, Any], cancelled: threading.Event | None,
                        progress: Callable[[str], None] | None) -> dict[str, Any]:
        def check_cancelled() -> None:
            if self.stopping or (cancelled is not None and cancelled.is_set()):
                raise ValueError('Batch request was cancelled.')

        check_cancelled()
        if not isinstance(params, dict):
            raise ValueError('params must be an object.')
        creating: bool = method == 'create_notes'
        values = params.get('entries' if creating else 'notes')
        if not isinstance(values, list) or not values:
            raise ValueError('Enter at least one deposit or note.')
        entries: list[tuple[str, Instance, Note | None]] = []
        for value in values:
            if creating:
                if not isinstance(value, dict) or not isinstance(value.get('instance'), str):
                    raise ValueError('Each deposit needs an instance.')
                count = value.get('count')
                if type(count) is not int or count < 1:
                    raise ValueError('Deposit count must be a positive integer.')
                name, note = value['instance'], None
            else:
                parsed = Note.from_text(value) if isinstance(value, str) else None
                if parsed is None:
                    raise ValueError('Invalid Tornado note.')
                chain, symbol, unit, note = parsed
                name, count = f'{chain_to_string(chain)}-{symbol.value}-{unit.value}', 1
            item = self.instances.get(name)
            if item is None or (not creating and item.tornado is None):
                raise ValueError('Instance is unavailable.')
            entries.extend((name, item, note) for _ in range(count))
        items: dict[str, Instance] = {name: item for name, item, _ in entries}
        if len({item.chain for item in items.values()}) != 1:
            raise ValueError('A batch transaction must use one network.')
        account: ChecksumAddress | None = None
        if method in ('deploy_batch', 'approve_batch', 'deposit_batch', 'withdraw_batch'):
            if not Web3.is_address(params.get('account', '')):
                raise ValueError('Invalid account address.')
            account = Web3.to_checksum_address(params['account'])
        depositor: ChecksumAddress | None = None
        if method in ('approve_batch', 'deposit_batch') and params.get('contract_address') is not None:
            if not Web3.is_address(params['contract_address']):
                raise ValueError('Invalid batch contract address.')
            depositor = Web3.to_checksum_address(params['contract_address'])
        if method == 'withdraw_batch' and not Web3.is_address(params.get('recipient', '')):
            raise ValueError('Invalid recipient address.')

        def report(message: str) -> None:
            check_cancelled()
            for item in items.values():
                item.progress = message
            if progress:
                progress(message)

        locked: list[Instance] = []
        try:
            for name in sorted(items):
                item = items[name]
                if not item.lock.acquire(blocking=False):
                    raise ValueError('Instance is busy. Please wait for the current operation.')
                locked.append(item)
                item.progress_callback = report
                if method != 'withdraw_batch':
                    item.activity = 'creating_note' if creating else 'checking_note'
            check_cancelled()
            if method == 'create_notes':
                return self._create_notes(entries, check_cancelled, report)
            if method == 'note_status_batch':
                return self._note_status_batch(entries, check_cancelled, report)
            deposits = [(item.tornado, note.commitment) for _, item, note in entries]
            if method == 'deploy_batch':
                for item in items.values():
                    item.activity = 'depositing'
                report('Building the batch contract deployment transaction.')
                result = batch_tx.deploy_tx(deposits, account)
            elif method == 'approve_batch':
                symbol = Symbol(params.get('symbol'))
                for item in items.values():
                    item.activity = 'approving'
                report('Building batch token approval transaction.')
                return self._approve_batch(deposits, account, symbol, depositor, check_cancelled)
            elif method == 'deposit_batch':
                for item in items.values():
                    item.activity = 'depositing'
                report(f'Building a transaction for {len(entries)} deposit{"s" if len(entries) != 1 else ""}.')
                result = batch_tx.deposit_tx(deposits, account, depositor=depositor)
            else:
                for item in items.values():
                    self._prepare_tree(item, cancelled, check_cancelled, report)
                    item.activity = 'proving'
                report(f'Preparing {len(entries)} withdrawal proof{"s" if len(entries) != 1 else ""}.')
                result = batch_tx.withdraw_tx([(item.tornado, note) for _, item, note in entries], account,
                                           Web3.to_checksum_address(params['recipient']))
            check_cancelled()
            if method == 'withdraw_batch' and result is None:
                raise RuntimeError('Could not prepare batch withdrawal. Check note status, synchronization and backend logs.')
            return encode_wallet_format_tx(result)
        finally:
            for item in locked:
                item.progress_callback = None
                item.progress = None
                item.activity = None
                item.lock.release()

    def _approve_batch(self, deposits: list[tuple[Tornado, HexBytes]], account: ChecksumAddress, symbol: Symbol,
                       depositor: ChecksumAddress | None, check_cancelled: Callable[[], None]) -> dict[str, Any]:
        if depositor is None:
            raise ValueError('Deploy the batch contract before approving tokens.')
        amounts = batch_tx.token_amounts(deposits)
        if symbol not in amounts:
            raise ValueError('This token has no deposits in the batch.')
        tornado = next(item for item, _ in deposits if item.symbol == symbol)
        allowance = rpc.contract_call(tornado.token_contract, 'allowance', account, depositor)
        check_cancelled()
        if rpc.is_error(allowance):
            raise RuntimeError(f'Allowance RPC error: {allowance.code.value}.')
        if allowance >= amounts[symbol]:
            return {'approved': True}
        if allowance:
            raise ValueError('Reset the existing token allowance for the batch contract before approving again.')
        transaction = batch_tx.approve_tx(deposits, account, symbol, depositor=depositor)
        check_cancelled()
        return {'approved': False, 'transaction': encode_wallet_format_tx(transaction)}

    def _create_notes(self, entries: list[tuple[str, Instance, Note | None]], check_cancelled: Callable[[], None],
                      report: Callable[[str], None]) -> dict[str, Any]:
        notes: list[dict[str, str]] = []
        for index, (name, item, _) in enumerate(entries, 1):
            report(f'Creating note {index}/{len(entries)}.')
            notes.append({'instance': name, **self._create_note(item, check_cancelled, report)})
        return {'notes': notes}

    def _note_status_batch(self, entries: list[tuple[str, Instance, Note]], check_cancelled: Callable[[], None],
                           report: Callable[[str], None]) -> dict[str, Any]:
        notes: list[dict[str, Any]] = []
        for index, (name, item, note) in enumerate(entries, 1):
            report(f'Checking note {index}/{len(entries)}.')
            notes.append(self._note_status(item, name, note, check_cancelled, report))
        return {'notes': notes}

    def _create_note(self, item: Instance, check_cancelled: Callable[[], None],
                     report: Callable[[str], None]) -> dict[str, Any]:
        item.activity = 'creating_note'
        report(ACTIVITY_MESSAGES['creating_note'])
        note: Note = Note.create()
        check_cancelled()
        return {
            'note'   : Note.to_text(item.chain, item.symbol, item.unit, note),
            'invoice': Note.to_invoice(item.chain, item.symbol, item.unit, note),
        }

    def _receipt(self, item: Instance, tx_hash: str, check_cancelled: Callable[[], None],
                 report: Callable[[str], None], expected: dict[str, str] | None = None) -> dict[str, Any]:
        item.activity = 'checking_tx'
        report(ACTIVITY_MESSAGES['checking_tx'])
        if not re.fullmatch(r'0x[0-9a-fA-F]{64}', tx_hash):
            raise ValueError('Invalid transaction hash.')
        tornado: Tornado = item.tornado
        result = tornado.wallet_conn.transaction_receipt(HexBytes(tx_hash))
        check_cancelled()
        if rpc.is_error(result):
            if result.code == rpc.ErrorCode.TX_HASH_NOT_FOUND:
                return {'status': 'pending'}
            raise RuntimeError(f'Receipt RPC error: {result.code.value}.')
        if expected is not None:
            actual = tornado.wallet_conn.transaction(HexBytes(tx_hash))
            check_cancelled()
            if rpc.is_error(actual) or actual is None or actual.get('blockHash') != result.get('blockHash'):
                raise RuntimeError('Could not verify the confirmed transaction. Retry the receipt check.')
            matches = (actual['from'].lower() == expected['from'].lower()
                       and (actual.get('to') or '').lower() == expected.get('to', '').lower()
                       and HexBytes(actual['input']) == HexBytes(expected['data'])
                       and actual['value'] == int(expected['value'], 16))
            if not matches:
                return {'status': 'mismatch', 'message': 'The confirmed transaction differs from the batch plan.'}
            if result['status'] == 1 and not expected.get('to'):
                address = result.get('contractAddress')
                if not Web3.is_address(address):
                    raise RuntimeError('Could not read the deployed contract address. Retry the receipt check.')
                return {'status': 'confirmed', 'contract_address': Web3.to_checksum_address(address)}
        if result['status'] != 1:
            log.error('WebUI', f'Transaction reverted: {tx_hash}')
            return {'status': 'failed'}
        return {'status': 'confirmed'}

    def _note_status(self, item: Instance, name: str, note: Note, check_cancelled: Callable[[], None],
                     report: Callable[[str], None]) -> dict[str, Any]:
        item.activity = 'checking_note'
        report(ACTIVITY_MESSAGES['checking_note'])
        tornado: Tornado = item.tornado
        deposited = tornado.note_deposited(note.commitment)
        spent = tornado.note_withdrawn(note.nullifier_hash)
        if deposited is None or spent is None:
            raise RuntimeError('Could not query note status from RPC.')
        age = tornado.note_age(note.commitment) if deposited else None
        check_cancelled()
        return {
            'instance'         : name,
            'deposited'        : deposited,
            'spent'            : spent,
            'deposits_after'   : age[0] if age else 0,
            'withdrawals_after': age[1] if age else 0,
        }

    def _prepare_tree(self, item: Instance, cancelled: threading.Event | None,
                      check_cancelled: Callable[[], None], report: Callable[[str], None]) -> None:
        tornado: Tornado = item.tornado

        def wait_sync(refresh: bool = False) -> None:
            item.activity = 'syncing'
            report(ACTIVITY_MESSAGES['syncing'])
            if not tornado.poller.wait_sync(cancel=lambda: self.stopping or (cancelled is not None and cancelled.is_set()),
                                           refresh=refresh):
                check_cancelled()
                raise RuntimeError('Synchronization has stopped. Restart the instance and retry.')
            check_cancelled()

        # Check a new head once; reuse it after initializing the tree.
        wait_sync(refresh=True)
        item.activity = 'building_tree'
        report(ACTIVITY_MESSAGES['building_tree'])
        if not tornado.init(sync_only=False):
            raise RuntimeError('Could not initialize the withdrawal tree. Check backend logs.')
        wait_sync()

    def _approve(self, item: Instance, account: ChecksumAddress, check_cancelled: Callable[[], None],
                 report: Callable[[str], None]) -> dict[str, Any]:
        item.activity = 'approving'
        report(ACTIVITY_MESSAGES['approving'])
        if helper_func.get_symbol_type(item.symbol) != SymbolType.ERC20:
            raise ValueError('Native currency does not require approval.')
        tornado: Tornado = item.tornado
        result = tornado.approve_tx(account)
        check_cancelled()
        return encode_wallet_format_tx(result)

    def _deposit(self, item: Instance, note: Note, account: ChecksumAddress, check_cancelled: Callable[[], None],
                 report: Callable[[str], None]) -> dict[str, Any]:
        item.activity = 'depositing'
        report(ACTIVITY_MESSAGES['depositing'])
        tornado: Tornado = item.tornado
        result = tornado.deposit_tx(note.commitment, account)
        check_cancelled()
        return encode_wallet_format_tx(result)

    def _withdraw(self, item: Instance, note: Note, account: ChecksumAddress, recipient: ChecksumAddress,
                  check_cancelled: Callable[[], None], report: Callable[[str], None]) -> dict[str, Any]:
        item.activity = 'proving'
        report(ACTIVITY_MESSAGES['proving'])
        tornado: Tornado = item.tornado
        proof = tornado.prepare_withdraw(note, recipient)
        check_cancelled()
        if proof is None:
            raise RuntimeError('Could not prepare withdrawal. Check note status, synchronization and backend logs.')
        result = tornado.withdraw_tx(note, account, recipient, *proof)
        check_cancelled()
        return encode_wallet_format_tx(result)

    def _relay_withdraw(self, item: Instance, note: Note, recipient: ChecksumAddress, relayer: str,
                        cancelled: threading.Event | None, check_cancelled: Callable[[], None],
                        report: Callable[[str], None]) -> dict[str, Any]:
        item.activity = 'relaying'
        report('Checking relayer status.')
        tornado: Tornado = item.tornado
        tx_hash = tornado.withdraw(
            note, recipient, relayer,
            can_submit=lambda: not self.stopping and not (cancelled is not None and cancelled.is_set()),
        )
        if tx_hash is None:
            check_cancelled()
            raise RuntimeError('Relayer withdrawal failed. Check backend logs.')
        return {'hash': HexBytes(tx_hash).to_0x_hex()}

    def request_stop(self) -> None:
        self.stopping = True
        # Release queued RPC callers before waiting for pollers and database transactions.
        for rpc_conn in (*self.data_conns.values(), *self.wallet_conns.values()):
            rpc_conn.request_stop()

    async def close(self) -> None:
        self.request_stop()

        def close_instance(item: Instance) -> None:
            with item.lock:
                if item.tornado:
                    item.tornado.un_init()

        errors: list[Any] = await asyncio.gather(*(asyncio.to_thread(close_instance, item) for item in self.instances.values()),
                                                return_exceptions=True)
        errors += await asyncio.gather(*(asyncio.to_thread(rpc_conn.stop) for rpc_conn in (*self.data_conns.values(), *self.wallet_conns.values())),
                                       return_exceptions=True)
        for error in errors:
            if isinstance(error, Exception):
                log.error('WebUI', f'Shutdown failed: {type(error).__name__}')


async def handle_client(socket: ServerConnection, backend: Backend) -> None:
    cancelled: threading.Event = threading.Event()

    async def dispatch_request(request_id: str | int, method: str, params: Any) -> dict[str, Any]:
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        active: bool = True

        def progress(message: str) -> None:
            if active and not cancelled.is_set():
                loop.call_soon_threadsafe(queue.put_nowait, message)

        async def publish_progress() -> None:
            while (message := await queue.get()) is not None:
                await socket.send(json.dumps({'id': request_id, 'type': 'progress', 'message': message}))

        publisher: asyncio.Task[None] = asyncio.create_task(publish_progress())
        try:
            return await asyncio.to_thread(backend.dispatch, method, params, cancelled, progress)
        finally:
            active = False
            loop.call_soon_threadsafe(queue.put_nowait, None)
            await publisher

    async def publish() -> None:
        last_log_id: int  = 0
        reset_logs : bool = True
        while True:
            await socket.send(json.dumps(backend.status()))
            entries: list[dict] = log.get_recent(last_log_id)
            if entries or reset_logs:
                await socket.send(json.dumps({'type': 'logs', 'reset': reset_logs, 'entries': entries}))
                if entries:
                    last_log_id = entries[-1]['id']
                reset_logs = False
            await asyncio.sleep(1)

    async def respond() -> None:
        async for raw in socket:
            request_id: str | int | None = None
            try:
                request: Any = json.loads(raw)
                if not isinstance(request, dict):
                    raise ValueError('Request must be an object.')
                request_id = request.get('id')
                if type(request_id) not in (int, str) or len(str(request_id)) > 128:
                    request_id = None
                    raise ValueError('Request requires a string or integer id.')
                method: str | None = request.get('method')
                if not isinstance(method, str):
                    raise ValueError('Request requires a method.')
                result  : dict[str, Any] = await dispatch_request(request_id, method, request.get('params', {}))
                response: dict[str, Any] = {'id': request_id, 'result': result}
            except (ValueError, RuntimeError) as error:
                response = {'id': request_id, 'error': str(error)}
            except Exception:
                response = {'id': request_id, 'error': 'Operation failed. Check backend configuration and logs.'}
            await socket.send(json.dumps(response))

    tasks: list[asyncio.Task] = [asyncio.create_task(publish()), asyncio.create_task(respond()), asyncio.create_task(socket.wait_closed())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except ConnectionClosed:
        pass
    finally:
        cancelled.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class HTTPHandler(SimpleHTTPRequestHandler):

    _log_escape_table = {
        **{code: f'\\x{code:02x}' for code in (*range(0x20), *range(0x7f, 0xa0))},
        ord('\\'): '\\\\',
    }

    def log_message(self, format: str, *args: Any) -> None:
        log.info('HTTP', f'{self.address_string()} {format % args}'.translate(self._log_escape_table))

    def log_error(self, format: str, *args: Any) -> None:
        log.error('HTTP', f'{self.address_string()} {format % args}'.translate(self._log_escape_table))


async def run() -> None:
    backend: Backend                   = Backend(config.WEBUI_CHAINS)
    http   : ThreadingHTTPServer | None = None
    stop   : asyncio.Event             = asyncio.Event()
    loop   : asyncio.AbstractEventLoop = asyncio.get_running_loop()

    def request_stop() -> None:
        if not stop.is_set():
            backend.request_stop()
            log.info('WebUI', 'Shutting down; waiting for active RPC requests and database writes to finish.')
            stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop)
        except NotImplementedError:  # Windows uses asyncio.run's KeyboardInterrupt handling.
            pass
    startup: asyncio.Task[None] | None = None
    try:
        async with serve(partial(handle_client, backend=backend), config.WEBUI_HOST, config.WEBUI_WS_PORT, max_size=16_384):
            if config.WEBUI_SERVE_UI:
                handler = partial(HTTPHandler, directory=str(Path(__file__).parent / 'www'))
                http = ThreadingHTTPServer((config.WEBUI_HOST, config.WEBUI_PORT), handler)
                threading.Thread(target=http.serve_forever, daemon=True).start()
                ws = quote(f'ws://{config.WEBUI_HOST}:{config.WEBUI_WS_PORT}', safe='')
                print(f'Web UI: http://{config.WEBUI_HOST}:{config.WEBUI_PORT}/?ws={ws}', flush=True)
            print(f'WebSocket: ws://{config.WEBUI_HOST}:{config.WEBUI_WS_PORT}', flush=True)
            startup = asyncio.create_task(backend.start())
            startup.add_done_callback(lambda task: request_stop() if task.cancelled() or task.exception() is not None else None)
            await stop.wait()
    finally:
        request_stop()
        if http:
            await asyncio.to_thread(http.shutdown)
            http.server_close()
        try:
            if startup:
                await startup
        finally:
            await backend.close()
            log.info('WebUI', 'Shutdown complete.')


if __name__ == '__main__':
    log.init(config.LOG_DIR, 'webui')
    log.set_level(log.Level.INFO)
    log.set_console_enable(True)
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    finally:
        log.un_init()
