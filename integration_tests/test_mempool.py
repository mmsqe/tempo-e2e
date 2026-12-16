"""txpool & operator RPC namespaces, and what the pool admits."""

import pytest
from tempo import Signer, add_fee_payer_signature, serialize, sign_transaction
from web3.exceptions import TransactionNotFound, Web3RPCError

from .network import dev_node, running
from .utils import (
    build_tempo_tx,
    funded,
    get_nonce,
    latest_timestamp,
    mnemonic_account,
    new_account,
    rpc,
    rpc_result,
    suggested_max_fee,
    transfer_call,
)

# allegro, a bare reth fork, serves neither the txpool namespace nor `operator_*`.
pytestmark = pytest.mark.tempo

MAX_ACCOUNT_SLOTS = 64  # txpool.max-account-slots, which also caps every other account a tx names


async def test_txpool_status_has_pending_and_queued(w3):
    result = await rpc_result(w3, "txpool_status")
    assert "pending" in result and "queued" in result


async def test_txpool_content_has_pending_and_queued(w3):
    result = await rpc_result(w3, "txpool_content")
    assert "pending" in result and "queued" in result


async def test_operator_peers_returns_a_list(w3):
    assert isinstance(await rpc_result(w3, "operator_peers"), list)  # empty on a single dev node


def _transfer(chain_id: int, max_fee: int, nonce: int = 0, **kwargs):
    """A transfer to a fresh account; a ``nonce`` past the sender's next one holds it in the pool."""
    calls = [transfer_call(new_account().address, 1)]
    return build_tempo_tx(chain_id=chain_id, nonce=nonce, max_fee_per_gas=max_fee, calls=calls, **kwargs)


async def _overfill(w3, signed_txs) -> list:
    """The pool takes all of ``signed_txs`` but the last; returns the hashes it took."""
    *taken, refused = signed_txs
    hashes = [await w3.eth.send_raw_transaction(serialize(signed)) for signed in taken]
    with pytest.raises(Web3RPCError, match="txpool is full"):
        await w3.eth.send_raw_transaction(serialize(refused))
    return hashes


async def test_a_sender_pools_at_most_64_transactions(w3, chain_id):
    """#9161: the default was 150,000."""
    sender, max_fee = Signer((await funded(w3)).key.hex()), await suggested_max_fee(w3)
    nonces = range(1, MAX_ACCOUNT_SLOTS + 2)
    await _overfill(w3, [sign_transaction(_transfer(chain_id, max_fee, nonce), sender) for nonce in nonces])


async def test_a_fee_payer_backs_at_most_64_pooled_transactions(w3, chain_id):
    """#9184: each fresh sender stays far under its own cap."""
    payer, max_fee = Signer((await funded(w3)).key.hex()), await suggested_max_fee(w3)
    senders = (Signer(new_account().key.hex()) for _ in range(MAX_ACCOUNT_SLOTS + 1))
    sponsored = (sign_transaction(_transfer(chain_id, max_fee, 1, awaiting_fee_payer=True), s) for s in senders)
    await _overfill(w3, [add_fee_payer_signature(signed, payer) for signed in sponsored])


async def test_a_full_lane_still_takes_the_nonce_the_chain_expects(w3, chain_id):
    """#9318: in place of the lane's highest nonce, so a gap no longer holds the lane for good."""
    account = await funded(w3)
    sender, max_fee = Signer(account.key.hex()), await suggested_max_fee(w3)
    gapped = [_transfer(chain_id, max_fee, nonce, nonce_key=1) for nonce in range(1, MAX_ACCOUNT_SLOTS + 2)]
    *_, last_mined, highest = await _overfill(w3, [sign_transaction(tx, sender) for tx in gapped])
    await w3.eth.send_raw_transaction(serialize(sign_transaction(_transfer(chain_id, max_fee, 0, nonce_key=1), sender)))
    await w3.eth.wait_for_transaction_receipt(last_mined)
    assert await get_nonce(w3, account.address, 1) == MAX_ACCOUNT_SLOTS
    with pytest.raises(TransactionNotFound):
        await w3.eth.get_transaction(highest)


async def test_the_delayed_pool_takes_one_past_the_sender_cap(w3, chain_id):
    """#9259: a transaction not valid yet waits apart from the 64 its sender already pools."""
    sender, max_fee = Signer((await funded(w3)).key.hex()), await suggested_max_fee(w3)
    later = await latest_timestamp(w3) + 60
    gapped = [_transfer(chain_id, max_fee, nonce) for nonce in range(1, MAX_ACCOUNT_SLOTS + 1)]
    valid_now, delayed = (_transfer(chain_id, max_fee, nonce_key=1, valid_after=at) for at in (None, later))
    await _overfill(w3, [sign_transaction(tx, sender) for tx in (*gapped, valid_now)])
    await w3.eth.send_raw_transaction(serialize(sign_transaction(delayed, sender)))


async def test_the_delayed_pool_holds_delayed_max_count_until_valid_after(tmp_path):
    """#9259: a held transaction lands in the first block that reaches its ``valid_after``."""
    with running(dev_node(tmp_path, extra_args=["--txpool.delayed-max-count", "1"])) as node:
        async with rpc(node) as w3:
            chain_id, max_fee = await w3.eth.chain_id, await suggested_max_fee(w3)
            sender, opens = Signer((await funded(w3)).key.hex()), await latest_timestamp(w3) + 5
            held = (_transfer(chain_id, max_fee, nonce_key=key, valid_after=opens) for key in (1, 2))
            [tx_hash] = await _overfill(w3, [sign_transaction(tx, sender) for tx in held])

            receipt = await w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
            assert receipt["status"] == 1
            assert (await w3.eth.get_block(receipt["blockNumber"]))["timestamp"] >= opens


async def test_a_pending_eviction_takes_the_end_of_the_cheapest_lane(tmp_path):
    """#9580: its head stays, so the rest of the lane stays pending rather than queued behind a gap."""
    node = dev_node(tmp_path, block_time="1h", extra_args=["--txpool.pending-max-count", "4"])
    with running(node, want_block=0):  # no block is built, so all five stay in the pool
        async with rpc(node) as w3:
            max_fee = await suggested_max_fee(w3)
            cheap, *others = (Signer(mnemonic_account(index).key.hex()) for index in (1, 2, 3))
            lane = [_transfer(node.chain_id, max_fee, 0, nonce_key=1, max_priority_fee_per_gas=1)]
            lane += [_transfer(node.chain_id, max_fee, nonce, nonce_key=1) for nonce in (1, 2)]
            kept = [await w3.eth.send_raw_transaction(serialize(sign_transaction(tx, cheap))) for tx in lane]
            for other in others:
                await w3.eth.send_raw_transaction(serialize(sign_transaction(_transfer(node.chain_id, max_fee), other)))

            assert await rpc_result(w3, "txpool_status") == {"pending": hex(4), "queued": hex(0)}
            *kept, evicted = kept
            for tx_hash in kept:
                assert await w3.eth.get_transaction(tx_hash)
            with pytest.raises(TransactionNotFound):
                await w3.eth.get_transaction(evicted)
