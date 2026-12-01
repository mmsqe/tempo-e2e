"""Tempo 2D nonces: parallel keys, sequencing, replay protection, and the Nonce precompile."""

import asyncio
import time

import pytest
from tempo import Signer, serialize, sign_transaction

from .abi import NONCE
from .utils import build_tempo_tx, get_nonce, new_account, send_tempo_tx, suggested_max_fee, transfer_call

pytestmark = pytest.mark.tempo


async def _transfer_tx(w3, chain_id, *, nonce, nonce_key, amount=10):
    return build_tempo_tx(
        chain_id=chain_id,
        nonce=nonce,
        nonce_key=nonce_key,
        max_fee_per_gas=await suggested_max_fee(w3),
        calls=[transfer_call(new_account().address, amount)],
    )


async def test_parallel_nonce_keys_each_start_at_zero(w3, chain_id, funded_account):
    pk = funded_account.key.hex()
    for nonce_key in (0, 7, 99):
        tx = await _transfer_tx(w3, chain_id, nonce=0, nonce_key=nonce_key)
        assert (await send_tempo_tx(w3, tx, pk))["status"] == 1, nonce_key


async def test_sequential_nonces_within_a_key(w3, chain_id, funded_account):
    pk = funded_account.key.hex()
    for nonce in (0, 1, 2):
        tx = await _transfer_tx(w3, chain_id, nonce=nonce, nonce_key=3)
        assert (await send_tempo_tx(w3, tx, pk))["status"] == 1, nonce


async def test_replayed_nonce_is_rejected(w3, chain_id, funded_account):
    pk = funded_account.key.hex()
    assert (await send_tempo_tx(w3, await _transfer_tx(w3, chain_id, nonce=0, nonce_key=11), pk))["status"] == 1
    replay = sign_transaction(await _transfer_tx(w3, chain_id, nonce=0, nonce_key=11), Signer(pk))
    with pytest.raises(Exception):
        await w3.eth.send_raw_transaction(serialize(replay))


@pytest.mark.parametrize("nonce_key", [0, 13], ids=["protocol", "lane"])
async def test_a_resent_transaction_is_refused_while_its_block_lands(w3, chain_id, funded_account, nonce_key):
    """Validated just before the block that mines it, a transaction sent again used to enter the pool after that
    block had left it, and stay (tempo #9266)."""
    signer = Signer(funded_account.key.hex())
    start = time.monotonic()
    await get_nonce(w3, funded_account.address, nonce_key)
    trip = time.monotonic() - start  # to the node and back
    for nonce in range(30):
        raw = serialize(sign_transaction(await _transfer_tx(w3, chain_id, nonce=nonce, nonce_key=nonce_key), signer))
        # In batches, so the node is validating one whenever the block lands, however long a request takes to reach it.
        copies = [("eth_sendRawTransaction", [raw])] * 200

        async def resend(delay: float) -> int:
            """The copies the node admits, sent from `delay` on until the nonce is spent."""
            await asyncio.sleep(delay)
            admitted = 0
            while await get_nonce(w3, funded_account.address, nonce_key) == nonce:
                admitted += sum("error" not in reply for reply in await w3.provider.make_batch_request(copies))
            return admitted

        async with asyncio.timeout(60):
            # Eight loops start apart, so a far node gets a stream.
            admitted = sum(await asyncio.gather(*(resend(i * trip / 2) for i in range(8))))
        assert admitted == 1, f"nonce {nonce} was admitted {admitted} times"


async def test_nonce_precompile_tracks_increments(w3, chain_id, funded_account):
    """getNonce(account, key) on the Nonce precompile starts at 0 and increments per tx."""
    pk, key = funded_account.key.hex(), 42
    assert await NONCE.fns.getNonce(funded_account.address, key).call(w3) == 0
    for expected in (1, 2):
        await send_tempo_tx(w3, await _transfer_tx(w3, chain_id, nonce=expected - 1, nonce_key=key), pk)
        assert await NONCE.fns.getNonce(funded_account.address, key).call(w3) == expected
    assert await get_nonce(w3, funded_account.address, key) == 2


async def test_nonce_precompile_rejects_protocol_key(w3, funded_account):
    """Nonce key 0 is the protocol nonce, held in account state; the precompile reverts."""
    with pytest.raises(Exception):
        await NONCE.fns.getNonce(funded_account.address, 0).call(w3)
