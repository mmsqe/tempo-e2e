"""T14's configurable accounts (TIP-1112): a weighted owner quorum signs for an address, which an EOA
upgrades into or a configuration derives. The quorum signature is built here from the spec, since
tempo-py has none."""

import functools
import os
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
import rlp
from eth_contract.erc20 import ERC20
from eth_utils import keccak, to_canonical_address, to_checksum_address
from tempo import Signer, get_sign_payload, serialize, sign_transaction
from tempo.constants import PATH_USD
from tempo.contracts import ACCOUNT_KEYCHAIN_ADDRESS
from tempo.keychain import KeyAuthorization, KeychainSignature, sign_tx_registered_key
from web3.exceptions import ContractLogicError, TransactionNotFound, Web3RPCError

from .abi import ACCOUNT_KEYCHAIN as KC
from .abi import CONFIGURABLE_ACCOUNT as CA
from .abi import CONFIGURABLE_ACCOUNT_ADDRESS
from .abi import SIGNATURE_VERIFIER as SIG
from .abi import TIP20_CHANNEL_RESERVE as CR
from .network import dev_node, running
from .pq import PqKey, ml_dsa_key, slh_dsa_key
from .utils import (
    RETURN_42_INIT,
    SET_CODE_GAS,
    UNKNOWN_FUNCTION,
    ZERO_ADDRESS,
    assert_second_call_is_warm,
    call_revert,
    deploy_contract,
    emitted,
    fund,
    funded,
    key_restrictions,
    new_account,
    prepare_tx,
    rpc,
    send_call,
    send_calls,
    send_set_code_tx,
    send_signed,
    skip_before,
    trace_tx,
    transfer_call,
    wait_for_block,
    without_zero_bytes,
)

pytestmark = pytest.mark.tempo

SECP256K1, CONFIGURABLE_ACCOUNT = 0, 3
MARKER = b"\xef"  # the code a configurable account holds


@dataclass(frozen=True)
class Envelope:
    """A sender signature tempo-py cannot build, carried as its wire bytes."""

    raw: bytes

    def to_bytes(self) -> bytes:
        return self.raw


@dataclass(frozen=True)
class Multisig:
    """A configurable account and the owner keys of its current configuration, sorted by address as
    the protocol requires."""

    address: str
    salt: bytes
    version: int
    threshold: int
    owners: tuple  # ((LocalAccount, weight), ...)

    @classmethod
    def derived(cls, threshold: int, owners) -> "Multisig":
        """A fresh version-zero configuration and the address it derives."""
        salt = os.urandom(32)
        address = keccak(b"tempo:configurable-account:account" + salt + _set(threshold, owners))[12:]
        return cls(to_checksum_address(address), salt, 0, threshold, owners)

    @classmethod
    def upgraded(cls, root: str, threshold: int, owners) -> "Multisig":
        """The version-one configuration ``upgradeAccount`` gives the EOA ``root``."""
        salt = keccak(b"tempo:configurable-account:upgrade" + to_canonical_address(root))
        return cls(root, salt, 1, threshold, owners)

    @property
    def abi_owners(self) -> tuple:
        return tuple((owner.address, weight) for owner, weight in self.owners)

    @property
    def commitment(self) -> bytes:
        version = self.version.to_bytes(8, "big")
        return keccak(b"tempo:configurable-account:config" + self.salt + version + _set(self.threshold, self.owners))

    def rotate(self, threshold: int, owners):
        """The ``updateConfig`` call to the next version, and the account as it stands after it."""
        current = (self.salt, self.version, self.threshold, self.abi_owners)
        after = Multisig(self.address, self.salt, self.version + 1, threshold, owners)
        return CA.fns.updateConfig(current, threshold, after.abi_owners), after

    def quorum(self, digest: bytes, signers=None) -> bytes:
        """The ``0x05`` envelope in which ``signers`` (all owners by default) approve ``digest``."""
        account, version = to_canonical_address(self.address), self.version.to_bytes(8, "big")
        approved = keccak(b"tempo:configurable-account:signature" + digest + account + version)
        chosen = {s.address for s in signers} if signers is not None else None
        approvals = [_approve(owner, approved) for owner, _ in self.owners if chosen is None or owner.address in chosen]
        entries = [[to_canonical_address(owner.address), weight] for owner, weight in self.owners]
        return b"\x05" + rlp.encode([account, [self.salt, self.version, self.threshold, entries], approvals])

    def sign(self, tx, signers=None):
        return tx._replace_fields(
            sender_signature=Envelope(self.quorum(get_sign_payload(tx), signers)), sender_address=self.address
        )

    def sign_as_key(self, tx, parent: str):
        """``tx`` from ``parent``, signed by this account as one of its access keys."""
        inner = self.quorum(KeychainSignature.signing_hash(get_sign_payload(tx), parent))
        raw = KeychainSignature(raw=b"\x04" + to_canonical_address(parent) + inner)
        return tx._replace_fields(sender_signature=raw, sender_address=parent)

    async def send(self, w3, chain_id: int, calls, signers=None):
        return await send_signed(w3, self.sign(await prepare_tx(w3, chain_id, self, calls), signers))


def _set(threshold: int, owners) -> bytes:
    """The threshold and owner list as the address and commitment preimages encode them."""
    entries = b"".join(to_canonical_address(owner.address) + bytes([weight]) for owner, weight in owners)
    return bytes([threshold, len(owners)]) + entries


def _approve(owner, digest: bytes) -> bytes:
    """``owner``'s approval of ``digest``: a post-quantum key's prefixed signature, or 65 secp256k1 bytes."""
    if isinstance(owner, PqKey):
        return owner.sign(digest)
    return Signer(owner.key.hex()).sign(digest).to_canonical_bytes()


def ranked(*pairs) -> tuple:
    """``(owner, weight)`` pairs sorted by address, as a configuration lists them."""
    return tuple(sorted(pairs, key=lambda o: int(o[0].address, 16)))


def owners(*weights: int) -> tuple:
    """Fresh owner keys of ``weights``, sorted by address."""
    return ranked(*((new_account(), w) for w in weights))


async def derived(w3, threshold: int, keys) -> Multisig:
    """A funded, not yet registered, derived account."""
    account = Multisig.derived(threshold, keys)
    await fund(w3, account.address)
    return account


@pytest.fixture
async def t14(w3):
    await skip_before(w3, "T14")


def configured(receipt, event: str) -> list[tuple]:
    """Each ``event`` the precompile logged, its account checksummed and its owners as ``(owner, weight)``."""
    return [
        (to_checksum_address(account), *fields, tuple((o["owner"], o["weight"]) for o in owners))
        for account, *fields, owners in emitted(receipt, CA, event)
    ]


@pytest.mark.usefixtures("t14")
class TestUpgrade:
    """An EOA keeps its address and balance; its owners take over from its key."""

    async def test_an_upgrade_keeps_the_address_and_retires_the_root_key(self, w3, chain_id):
        root, keys = await funded(w3), owners(1, 1)
        account = Multisig.upgraded(root.address, 2, keys)
        receipt = await send_call(w3, chain_id, root, CA.fns.upgradeAccount(2, account.abi_owners))

        [event] = configured(receipt, "AccountUpgraded")
        assert event == (root.address, account.commitment, account.salt, 2, account.abi_owners)
        assert await CA.fns.getConfigCommitment(root.address).call(w3) == account.commitment
        assert await w3.eth.get_code(root.address) == MARKER

        recipient = new_account().address
        with pytest.raises(Web3RPCError, match="is retired and cannot act as the transaction sender"):
            await send_calls(w3, chain_id=chain_id, private_key=root.key.hex(), calls=[transfer_call(recipient, 1)])
        assert (await account.send(w3, chain_id, [transfer_call(recipient, 7)]))["status"] == 1
        assert await ERC20.fns.balanceOf(recipient).call(w3, to=PATH_USD) == 7

    async def test_an_upgrade_may_follow_other_calls_but_nothing_may_reconfigure_after_it(self, w3, chain_id):
        """Since #8778 the upgrade need not be the only call; a later updateConfig undoes the batch."""
        root, keys, recipient = await funded(w3), owners(1), new_account().address
        account = Multisig.upgraded(root.address, 1, keys)
        upgrade = CA.fns.upgradeAccount(1, account.abi_owners)
        rotate, _ = account.rotate(1, owners(1))

        calls = [upgrade, rotate]
        receipt = await send_calls(w3, chain_id=chain_id, private_key=root.key.hex(), calls=calls)
        assert receipt["status"] == 0
        assert await CA.fns.getConfigCommitment(root.address).call(w3) == bytes(32)

        calls = [transfer_call(recipient, 5), upgrade]
        receipt = await send_calls(w3, chain_id=chain_id, private_key=root.key.hex(), calls=calls)
        assert receipt["status"] == 1
        assert await ERC20.fns.balanceOf(recipient).call(w3, to=PATH_USD) == 5
        assert await CA.fns.getConfigCommitment(root.address).call(w3) == account.commitment

    async def test_only_a_plain_account_upgrades_once_to_a_valid_configuration(self, w3, chain_id):
        root = await funded(w3)
        _, contract = await deploy_contract(w3, chain_id=chain_id, private_key=root.key.hex(), bytecode=RETURN_42_INIT)
        account = Multisig.upgraded(root.address, 2, owners(1, 1))
        valid = CA.fns.upgradeAccount(2, account.abi_owners)
        assert "AccountHasCode" in await call_revert(w3, valid, sender=contract)

        unsorted = CA.fns.upgradeAccount(2, account.abi_owners[::-1])
        assert "InvalidConfig" in await call_revert(w3, unsorted, sender=root.address)
        unreachable = CA.fns.upgradeAccount(3, account.abi_owners)
        assert "InvalidConfig" in await call_revert(w3, unreachable, sender=root.address)

        await send_call(w3, chain_id, root, valid)
        assert "AccountAlreadyConfigurable" in await call_revert(w3, valid, sender=root.address)

    async def test_the_pool_drops_what_the_retired_root_key_queued(self, w3, chain_id):
        """#8745: the root key's transaction queued behind its upgrade never lands. It goes in first,
        held by its nonce gap, since a 50 ms block could land the upgrade before it arrived."""
        root = await funded(w3)
        account = Multisig.upgraded(root.address, 1, owners(1))
        upgrade_tx = await prepare_tx(w3, chain_id, root, [CA.fns.upgradeAccount(1, account.abi_owners)])
        later = await prepare_tx(w3, chain_id, root, [transfer_call(new_account().address, 1)])
        signer = Signer(root.key.hex())
        later_hash = await w3.eth.send_raw_transaction(
            serialize(sign_transaction(later._replace_fields(nonce=upgrade_tx.nonce + 1), signer))
        )

        receipt = await send_signed(w3, sign_transaction(upgrade_tx, signer))
        assert receipt["status"] == 1
        await wait_for_block(w3, receipt["blockNumber"] + 20)
        with pytest.raises(TransactionNotFound):
            await w3.eth.get_transaction(later_hash)


@pytest.mark.usefixtures("t14")
class TestQuorum:
    """Which approvals the account accepts."""

    @pytest.mark.parametrize("heavy_first", [True, False], ids=["heavy-first", "light-first"])
    async def test_weights_decide_whether_the_owners_signing_suffice(self, w3, chain_id, heavy_first):
        """Light alone falls short and heavy alone suffices, so heavy with light is one approval too many, in
        either order (#9229 for light first)."""
        first, second = sorted((new_account(), new_account()), key=lambda owner: int(owner.address, 16))
        heavy, light = (first, second) if heavy_first else (second, first)
        account = await derived(w3, 2, tuple((owner, 2 if owner is heavy else 1) for owner in (first, second)))
        transfer = [transfer_call(new_account().address, 1)]

        for signers in ([light], [first, second]):
            with pytest.raises(Web3RPCError, match="invalid transaction signature"):
                await account.send(w3, chain_id, transfer, signers=signers)
        assert (await account.send(w3, chain_id, transfer, signers=[heavy]))["status"] == 1

    async def test_a_derived_account_registers_on_its_first_transaction(self, w3, chain_id):
        account = await derived(w3, 2, owners(1, 1, 1))
        derived_address = await CA.fns.deriveAccount(account.salt, 2, account.abi_owners).call(w3)
        assert to_checksum_address(derived_address) == account.address
        assert await CA.fns.getConfigCommitment(account.address).call(w3) == bytes(32)
        assert await w3.eth.get_code(account.address) == b""

        signers = [owner for owner, _ in account.owners[1:]]
        receipt = await account.send(w3, chain_id, [transfer_call(new_account().address, 1)], signers=signers)
        assert receipt["status"] == 1
        [event] = configured(receipt, "ConfigurableAccountConfigUpdated")
        assert event == (account.address, account.salt, 0, 2, account.abi_owners)
        assert await CA.fns.getConfigCommitment(account.address).call(w3) == account.commitment
        assert await w3.eth.get_code(account.address) == MARKER

    async def test_a_rotation_hands_the_account_to_the_next_owners(self, w3, chain_id):
        account = await derived(w3, 1, owners(1))
        rotate, after = account.rotate(2, owners(1, 1))
        receipt = await account.send(w3, chain_id, [rotate])
        assert receipt["status"] == 1
        registered, rotated = configured(receipt, "ConfigurableAccountConfigUpdated")
        assert registered == (account.address, account.salt, 0, 1, account.abi_owners)
        assert rotated == (account.address, account.salt, 1, 2, after.abi_owners)
        assert await CA.fns.getConfigCommitment(account.address).call(w3) == after.commitment

        transfer = [transfer_call(new_account().address, 1)]
        with pytest.raises(Web3RPCError, match="account configuration commitment mismatch"):
            await account.send(w3, chain_id, transfer)
        assert (await after.send(w3, chain_id, transfer))["status"] == 1

    async def test_a_prestate_diff_shows_the_commitment_a_rotation_replaces(self, w3, chain_id):
        """The commitment lives in the account's extension, a format tag then the hash (tempo#9654)."""
        root = await funded(w3)
        account = Multisig.upgraded(root.address, 1, owners(1))
        await send_call(w3, chain_id, root, CA.fns.upgradeAccount(1, account.abi_owners))
        rotate, after = account.rotate(1, owners(1))
        diff_mode = {"tracer": "prestateTracer", "tracerConfig": {"diffMode": True}}
        diff = await trace_tx(w3, await account.send(w3, chain_id, [rotate]), diff_mode)
        extensions = [diff[side][root.address.lower()].get("extension") for side in ("pre", "post")]
        assert extensions == ["0x00" + config.commitment.hex() for config in (account, after)], diff


@pytest.mark.usefixtures("t14")
class TestKeys:
    """A configurable account in the keychain, as a parent and as a key."""

    async def test_its_owners_authorize_an_access_key_for_it(self, w3, chain_id):
        account, key, recipient = await derived(w3, 1, owners(1)), new_account(), new_account().address
        grant = KC.fns.authorizeKey(key.address, SECP256K1, key_restrictions())
        assert (await account.send(w3, chain_id, [grant]))["status"] == 1

        tx = await prepare_tx(w3, chain_id, account, [transfer_call(recipient, 3)])
        signed = sign_tx_registered_key(tx, Signer(key.key.hex()), account.address)
        assert (await send_signed(w3, signed))["status"] == 1
        assert await ERC20.fns.balanceOf(recipient).call(w3, to=PATH_USD) == 3

    async def test_it_signs_as_another_accounts_key(self, w3, chain_id):
        """#8750: the parent names the delegate, and the delegate's quorum signs for the parent."""
        parent, delegate, recipient = await funded(w3), Multisig.derived(2, owners(1, 1)), new_account().address
        await send_call(w3, chain_id, parent, _delegate(delegate.address))

        tx = await prepare_tx(w3, chain_id, parent, [transfer_call(recipient, 4)])
        assert (await send_signed(w3, delegate.sign_as_key(tx, parent.address)))["status"] == 1
        assert await ERC20.fns.balanceOf(recipient).call(w3, to=PATH_USD) == 4

    async def test_a_code_free_delegate_is_a_key(self, w3, chain_id):
        root, delegate = await funded(w3), new_account().address
        await send_call(w3, chain_id, root, _delegate(delegate))
        signature_type, key_id, _, _, is_revoked = await KC.fns.getKey(root.address, delegate).call(w3)
        assert (signature_type, key_id.lower(), is_revoked) == (CONFIGURABLE_ACCOUNT, delegate.lower(), False)

    async def test_a_delegate_with_code_or_a_reserved_address_is_refused(self, w3, chain_id):
        """The granting account itself, a contract, a TIP-20 and a precompile are not delegates."""
        root = await funded(w3)
        _, contract = await deploy_contract(w3, chain_id=chain_id, private_key=root.key.hex(), bytecode=RETURN_42_INIT)
        for key_id in (root.address, contract, PATH_USD, ACCOUNT_KEYCHAIN_ADDRESS):
            assert "InvalidKeyId" in await call_revert(w3, _delegate(key_id), sender=root.address), key_id

    async def test_the_keychain_verifier_accepts_a_delegate_quorum(self, w3, chain_id):
        """#9079: ``verifyKeychain`` checks a delegate's ``0x05`` signature against the delegate's configuration."""
        parent, delegate, digest = await funded(w3), Multisig.derived(2, owners(1, 1)), os.urandom(32)
        await send_call(w3, chain_id, parent, _delegate(delegate.address))
        parent_bytes = to_canonical_address(parent.address)
        blob = b"\x04" + parent_bytes + delegate.quorum(keccak(b"\x04" + digest + parent_bytes))
        assert await SIG.fns.verifyKeychain(parent.address, digest, blob).call(w3)

    async def test_an_upgraded_account_takes_only_a_delegate_grant(self, w3, chain_id):
        """#9128: its root key is retired, so a primitive grant naming the account would revive that key."""
        upgraded, parent = await funded(w3), await funded(w3)
        account = Multisig.upgraded(upgraded.address, 1, owners(1))
        await send_call(w3, chain_id, upgraded, CA.fns.upgradeAccount(1, account.abi_owners))
        primitive = _delegate(upgraded.address, SECP256K1)
        assert "InvalidSignatureType" in await call_revert(w3, primitive, sender=parent.address)
        assert (await send_call(w3, chain_id, parent, _delegate(upgraded.address)))["status"] == 1

    async def test_a_call_to_the_signing_delegate_pays_warm_access(self, w3, chain_id):
        """#9404: validation warms the delegate signing as the key."""
        parent, delegate = await funded(w3), without_zero_bytes(lambda: Multisig.derived(1, owners(1)))
        await send_call(w3, chain_id, parent, _delegate(delegate.address))

        async def send(calls):
            tx = await prepare_tx(w3, chain_id, parent, calls)
            return await send_signed(w3, delegate.sign_as_key(tx, parent.address))

        await assert_second_call_is_warm(send, delegate.address)


def _delegate(key_id: str, signature_type: int = CONFIGURABLE_ACCOUNT):
    return KC.fns.authorizeKey(key_id, signature_type, key_restrictions())


async def _granting(w3, chain_id: int, root, key_id: str, key_type: int, *, gap: int = 0) -> bytes:
    """A raw transfer from ``root`` that grants ``key_id`` inline, ``gap`` nonces past ``root``'s next one."""
    grant = KeyAuthorization(chain_id=chain_id, key_type=key_type, key_id=key_id)
    signer = Signer(root.key.hex())
    tx = await prepare_tx(w3, chain_id, root, [transfer_call(new_account().address, 1)])
    grant_signature = signer.sign(grant.signature_hash()).to_canonical_bytes()
    tx = tx._replace_fields(nonce=tx.nonce + gap, key_authorization=[grant.to_rlp(), grant_signature])
    return serialize(sign_transaction(tx, signer))


async def _pooled_grant(w3, chain_id: int, root, key_id: str, key_type: int):
    """The hash of a grant of ``key_id`` that a nonce gap holds in the pool, shown to stay there for 20 blocks."""
    tx_hash = await w3.eth.send_raw_transaction(await _granting(w3, chain_id, root, key_id, key_type, gap=1))
    await wait_for_block(w3, await w3.eth.block_number + 20)
    assert await w3.eth.get_transaction(tx_hash)
    return tx_hash


async def _dropped_after(w3, tx_hash, receipt) -> None:
    """The pool has dropped ``tx_hash`` within 20 blocks of ``receipt``."""
    assert receipt["status"] == 1
    await wait_for_block(w3, receipt["blockNumber"] + 20)
    with pytest.raises(TransactionNotFound):
        await w3.eth.get_transaction(tx_hash)


@pytest.mark.usefixtures("t14")
class TestPooledGrants:
    """A transaction waiting in the pool leaves it once its inline grant can no longer hold (TIP-1111)."""

    async def test_a_primitive_grant_goes_when_its_key_upgrades(self, w3, chain_id):
        """#9134: from T14 a primitive grant cannot name a configurable account."""
        root, key = await funded(w3), await funded(w3)
        pooled = await _pooled_grant(w3, chain_id, root, key.address, SECP256K1)
        account = Multisig.upgraded(key.address, 1, owners(1))
        receipt = await send_call(w3, chain_id, key, CA.fns.upgradeAccount(1, account.abi_owners))
        await _dropped_after(w3, pooled, receipt)

    async def test_a_delegate_grant_goes_when_the_delegate_gets_code(self, w3, chain_id):
        """#9131: a delegate grant holds only while the delegate has no code, which a 7702 delegation gives it
        without a keychain event or a commitment change."""
        root, delegate, sponsor = await funded(w3), new_account(), await funded(w3)
        pooled = await _pooled_grant(w3, chain_id, root, delegate.address, CONFIGURABLE_ACCOUNT)
        receipt = await send_set_code_tx(
            w3,
            chain_id=chain_id,
            sponsor=sponsor,
            authority=delegate,
            delegate="0x" + "7d" * 20,
            auth_nonce=0,
            to=delegate.address,
            gas=2 * SET_CODE_GAS,  # the sponsor's first transaction also pays for creating its account
        )
        assert await w3.eth.get_code(delegate.address)
        await _dropped_after(w3, pooled, receipt)


@pytest.fixture(scope="module")
def listed():
    """What ``filtered`` lists: the first owner of ``account``, a configurable account to sign as a key, and a key."""
    account = Multisig.derived(1, owners(1, 1))
    owner = account.owners[0][0]
    return SimpleNamespace(account=account, owner=owner, delegate=Multisig.derived(1, owners(1)), key=new_account())


@pytest.fixture(scope="module")
def filtered(tmp_path_factory, listed):
    """A dev node whose ``--txpool.filter`` lists ``listed``."""
    flag = ["--txpool.filter", ",".join(subject.address for subject in (listed.owner, listed.delegate, listed.key))]
    with running(dev_node(tmp_path_factory.mktemp("filtered"), log_name="filtered.log", extra_args=flag)) as node:
        yield node


class TestPoolFilter:
    """The pool refuses a transaction naming a listed address in any role it signs or is granted in."""

    @pytest.fixture
    async def w3(self, filtered):
        async with rpc(filtered) as client:
            yield client

    @pytest.fixture
    def chain_id(self, filtered):
        return filtered.chain_id

    async def test_a_listed_owner_keeps_its_account_out_without_signing(self, w3, chain_id, listed):
        """#9132: every owner of the signing configuration counts, not only the derived sender."""
        await fund(w3, listed.account.address)
        [(other, _)] = listed.account.owners[1:]
        with pytest.raises(Web3RPCError, match=f"(?i)address check failed for {listed.owner.address}"):
            await listed.account.send(w3, chain_id, [transfer_call(new_account().address, 1)], signers=[other])

    async def test_a_listed_account_cannot_sign_as_a_key(self, w3, chain_id, listed):
        """#9369: the access key counts, here a configurable account acting as one."""
        parent = await funded(w3)
        await send_call(w3, chain_id, parent, _delegate(listed.delegate.address))
        tx = await prepare_tx(w3, chain_id, parent, [transfer_call(new_account().address, 1)])
        with pytest.raises(Web3RPCError, match=f"(?i)address check failed for {listed.delegate.address}"):
            await send_signed(w3, listed.delegate.sign_as_key(tx, parent.address))

    async def test_a_grant_cannot_name_a_listed_key(self, w3, chain_id, listed):
        """#9369: so does the key ID an inline grant names."""
        grant = await _granting(w3, chain_id, await funded(w3), listed.key.address, SECP256K1)
        with pytest.raises(Web3RPCError, match=f"(?i)address check failed for {listed.key.address}"):
            await w3.eth.send_raw_transaction(grant)


async def _channel(w3, chain_id: int, payer, operator, signer: str, salt: bytes):
    """A channel ``payer`` opens, ``signer`` signing its vouchers: its id, descriptor and receipt."""
    opening = CR.fns.open(new_account().address, operator.address, PATH_USD, 5000, salt, signer)
    receipt = await send_call(w3, chain_id, payer, opening)
    [(channel_id, _, payee, *_, expiring, _)] = emitted(receipt, CR, "ChannelOpened")
    return channel_id, (payer.address, payee, operator.address, PATH_USD, salt, signer, expiring), receipt


class TestVouchers:
    """TIP-1166 (T15): a configurable account signs a channel's vouchers with a ``0x05`` quorum."""

    async def test_a_registered_signer_keeps_the_configuration_it_opened_on(self, w3, chain_id):
        await skip_before(w3, "T15")
        root, payer, operator = await funded(w3), await funded(w3), await funded(w3)
        signer = Multisig.upgraded(root.address, 1, owners(1))
        await send_call(w3, chain_id, root, CA.fns.upgradeAccount(1, signer.abi_owners))
        opening = CR.fns.open(new_account().address, operator.address, PATH_USD, 5000, os.urandom(32), signer.address)
        assert "SaltNotSignerCommitment" in await call_revert(w3, opening, sender=payer.address)

        channel_id, channel, receipt = await _channel(w3, chain_id, payer, operator, signer.address, signer.commitment)
        recorded = emitted(receipt, CR, "OpeningCommitmentRecorded")
        assert recorded == [(channel_id, signer.address, signer.commitment)]
        digest = await CR.fns.getVoucherDigest(channel_id, 2000).call(w3)
        retired = bytes(root.unsafe_sign_hash(digest).signature)
        assert not await CR.fns.verifyVoucher(channel, 2000, retired).call(w3)
        assert await CR.fns.verifyVoucher(channel, 2000, signer.quorum(digest)).call(w3)
        await send_call(w3, chain_id, operator, CR.fns.settle(channel, 2000, signer.quorum(digest)))

        # The configuration the channel opened on still signs; the next one does not, and the deposit is fixed.
        rotation, rotated = signer.rotate(1, owners(1))
        await signer.send(w3, chain_id, [rotation])
        digest = await CR.fns.getVoucherDigest(channel_id, 3000).call(w3)
        assert not await CR.fns.verifyVoucher(channel, 3000, rotated.quorum(digest)).call(w3)
        assert "SignerConfigChanged" in await call_revert(w3, CR.fns.topUp(channel, 10), sender=payer.address)
        await send_call(w3, chain_id, operator, CR.fns.settle(channel, 3000, signer.quorum(digest)))
        assert (await CR.fns.getChannelState(channel_id).call(w3))[0] == 3000

    async def test_an_unregistered_signer_signs_with_its_derived_configuration(self, w3, chain_id):
        await skip_before(w3, "T15")
        payer, operator = await funded(w3), await funded(w3)
        signer = Multisig.derived(2, owners(1, 1))
        channel_id, channel, receipt = await _channel(w3, chain_id, payer, operator, signer.address, bytes(32))
        assert emitted(receipt, CR, "OpeningCommitmentRecorded") == []
        digest = await CR.fns.getVoucherDigest(channel_id, 1000).call(w3)
        [(one_owner, _), _] = signer.owners
        assert not await CR.fns.verifyVoucher(channel, 1000, signer.quorum(digest, [one_owner])).call(w3)
        await send_call(w3, chain_id, operator, CR.fns.settle(channel, 1000, signer.quorum(digest)))

        # Registering it fixes the deposit, and its vouchers still settle.
        await fund(w3, signer.address)
        await signer.send(w3, chain_id, [transfer_call(new_account().address, 1)])
        assert "RootKeyRetired" in await call_revert(w3, CR.fns.topUp(channel, 10), sender=payer.address)
        digest = await CR.fns.getVoucherDigest(channel_id, 2000).call(w3)
        await send_call(w3, chain_id, operator, CR.fns.settle(channel, 2000, signer.quorum(digest)))
        assert (await CR.fns.getChannelState(channel_id).call(w3))[0] == 2000

    async def test_before_t15_a_configurable_account_signs_no_voucher(self, held_back):
        node = held_back("t15_time")
        async with rpc(node) as w3:
            root, payer = await funded(w3), await funded(w3)
            signer = Multisig.upgraded(root.address, 1, owners(1))
            await send_call(w3, node.chain_id, root, CA.fns.upgradeAccount(1, signer.abi_owners))
            opening = CR.fns.open(
                new_account().address, ZERO_ADDRESS, PATH_USD, 5000, signer.commitment, signer.address
            )
            assert "RootKeyRetired" in await call_revert(w3, opening, sender=payer.address)
            channel = (payer.address, root.address, ZERO_ADDRESS, PATH_USD, bytes(32), ZERO_ADDRESS, bytes(32))
            assert UNKNOWN_FUNCTION in await call_revert(w3, CR.fns.verifyVoucher(channel, 1, b""))


@functools.cache
def _signed(make) -> tuple[bytes, bytes]:
    """A digest and a signature over it by one key of ``make``'s type, which takes seconds to produce."""
    digest = bytes(32)
    return digest, make().sign(digest)


@pytest.fixture(params=[slh_dsa_key, ml_dsa_key], ids=["slh-dsa", "ml-dsa"])
async def pq_key(request, w3):
    """A fresh key of each type; skips on a node that cannot verify it."""
    await skip_before(w3, "T15")
    try:
        await SIG.fns.recover(*_signed(request.param)).call(w3)
    except ContractLogicError:
        pytest.skip("tempo has no post-quantum keys")
    return request.param()


async def _signed_by(w3, chain_id: int, key, calls):
    """A transaction from ``key``'s own address, signed by it."""
    tx = await prepare_tx(w3, chain_id, key, calls)
    return tx._replace_fields(sender_signature=Envelope(key.sign(get_sign_payload(tx))), sender_address=key.address)


class TestPostQuantumKeys:
    async def test_a_key_sends_from_its_own_address(self, w3, chain_id, pq_key):
        """Its intrinsic gas adds the key's verification and its signature's calldata, less the 3,000 a secp256k1
        sender already pays."""
        await fund(w3, pq_key.address)
        recipient = new_account().address
        signed = await _signed_by(w3, chain_id, pq_key, [transfer_call(recipient, 5)])
        receipt = await send_signed(w3, signed)
        classical = await send_call(w3, chain_id, await funded(w3), **transfer_call(new_account().address, 5))
        calldata = sum(16 if byte else 4 for byte in signed.sender_signature.raw)
        assert receipt["gasUsed"] - classical["gasUsed"] == pq_key.verify_gas - 3_000 + calldata
        assert await ERC20.fns.balanceOf(recipient).call(w3, to=PATH_USD) == 5

    async def test_a_key_approves_beside_a_classical_owner(self, w3, chain_id, pq_key):
        """Alone it falls short of a threshold of two."""
        account = Multisig.derived(2, ranked((new_account(), 1), (pq_key, 1)))
        await fund(w3, account.address)
        transfer = [transfer_call(new_account().address, 1)]
        with pytest.raises(Web3RPCError, match="invalid transaction signature"):
            await account.send(w3, chain_id, transfer, signers=[pq_key])
        assert (await account.send(w3, chain_id, transfer))["status"] == 1

    async def test_a_key_signs_as_an_access_key(self, w3, chain_id, pq_key):
        parent = await funded(w3)
        await send_call(w3, chain_id, parent, KC.fns.authorizeKey(pq_key.address, pq_key.key_type, key_restrictions()))
        assert (await KC.fns.getKey(parent.address, pq_key.address).call(w3))[0] == pq_key.key_type
        tx = await prepare_tx(w3, chain_id, parent, [transfer_call(new_account().address, 1)])
        inner = pq_key.sign(KeychainSignature.signing_hash(get_sign_payload(tx), parent.address))
        signature = KeychainSignature(raw=b"\x04" + to_canonical_address(parent.address) + inner)
        receipt = await send_signed(w3, tx._replace_fields(sender_signature=signature, sender_address=parent.address))
        assert receipt["status"] == 1

    async def test_the_signature_verifier_recovers_a_key(self, w3, pq_key):
        digest = os.urandom(32)
        signature = pq_key.sign(digest)
        assert to_checksum_address(await SIG.fns.recover(digest, signature).call(w3)) == pq_key.address
        assert await SIG.fns.verify(pq_key.address, digest, signature).call(w3)
        assert "InvalidSignature" in await call_revert(w3, SIG.fns.verify(pq_key.address, os.urandom(32), signature))

    async def test_before_t15_no_key_signs(self, held_back, pq_key):
        node = held_back("t15_time")
        async with rpc(node) as w3:
            await fund(w3, pq_key.address)
            signed = await _signed_by(w3, node.chain_id, pq_key, [transfer_call(new_account().address, 1)])
            with pytest.raises(Web3RPCError, match="signature type is not active at this hardfork"):
                await send_signed(w3, signed)
            digest = os.urandom(32)
            assert "InvalidFormat" in await call_revert(w3, SIG.fns.recover(digest, pq_key.sign(digest)))
            grant = KC.fns.authorizeKey(pq_key.address, pq_key.key_type, key_restrictions())
            await call_revert(w3, grant, sender=(await funded(w3)).address)


class TestBeforeT14:
    async def test_a_delegate_is_refused(self, held_back):
        """The decoder refuses the type before dispatch, as it does any value past WebAuthn."""
        async with rpc(held_back("t14_time")) as w3:
            root, key_id = new_account().address, new_account().address
            plain = {"from": root, "to": ACCOUNT_KEYCHAIN_ADDRESS, "data": _delegate(key_id, SECP256K1).data}
            assert await w3.eth.call(plain) == b""
            assert await call_revert(w3, _delegate(key_id), sender=root) == "execution reverted"

    async def test_there_is_no_account_to_upgrade_into_or_sign_for(self, held_back):
        async with rpc(held_back("t14_time")) as w3:
            chain_id = await w3.eth.chain_id
            assert await w3.eth.get_code(CONFIGURABLE_ACCOUNT_ADDRESS) == b""
            account = await derived(w3, 1, owners(1))
            with pytest.raises(Web3RPCError):
                await account.send(w3, chain_id, [transfer_call(new_account().address, 1)])
