"""TIP-1017 ValidatorConfig V2: the owner adds validators after genesis; the owner or a validator deactivates.

The dev genesis seeds it initialized and empty, owned by the prefunded dev account.
"""

import asyncio
import time

import pytest
from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa
from eth_contract.erc20 import ERC20
from eth_utils import keccak, to_checksum_address
from tempo.constants import PATH_USD
from tempo.constants import VALIDATOR_CONFIG_V2_ADDRESS as V2_ADDR
from tempo.devnet.supervisor import _trusted_peers

from .abi import CURRENT_COMMITTEE, FEE
from .abi import VALIDATOR_CONFIG as V1
from .abi import VALIDATOR_CONFIG_V2 as V2
from .conftest import supervisord_net
from .network import ValidatorNode, free_port, gas_token_flags, running
from .utils import GENESIS_ADMIN, UNKNOWN_FUNCTION, call_revert, new_account, rpc, send_call, send_type_2, skip_before

pytestmark = pytest.mark.tempo

NS_ADD = b"TEMPO_VALIDATOR_CONFIG_V2_ADD_VALIDATOR"
NS_ROTATE = b"TEMPO_VALIDATOR_CONFIG_V2_ROTATE_VALIDATOR"
MAPPED_IP = "::ffff:10.5.0.1"  # 10.5.0.1 spelled as IPv6
MAPPED = f"[{MAPPED_IP}]:26656"


def enrolment(
    chain_id: int,
    address: str,
    ingress: str,
    egress: str | None = None,
    fee: str | None = None,
    key: ECC.EccKey | None = None,
    namespace: bytes = NS_ADD,
):
    """An Ed25519 key and its signature on `addValidator`'s terms, or `rotateValidator`'s under `NS_ROTATE`.
    Endpoints are validated before the signature, so neither may be empty; `egress` defaults to the ingress IP."""
    key = key or ECC.generate(curve="ed25519")
    egress = ingress.rsplit(":", 1)[0] if egress is None else egress
    fee = fee or address
    digest = keccak(
        chain_id.to_bytes(8, "big")
        + bytes.fromhex(V2_ADDR[2:])
        + bytes.fromhex(address[2:])
        + bytes([len(ingress)])
        + ingress.encode()
        + bytes([len(egress)])
        + egress.encode()
        + (bytes.fromhex(fee[2:]) if namespace == NS_ADD else b"")
    )
    signature = eddsa.new(key, "rfc8032").sign(bytes([len(namespace)]) + namespace + digest)
    return key.public_key().export_key(format="raw"), signature, egress, fee


async def join(w3, chain_id, owner, address: str, ingress: str, *, key=None, fee_token: str = PATH_USD):
    """The owner enrolling a validator that signed for it, which is the only way in."""
    pubkey, signature, egress, fee = enrolment(chain_id, address, ingress, key=key)
    add = V2.fns.addValidator(address, pubkey, ingress, egress, fee, signature)
    return pubkey, await send_call(w3, chain_id, owner, add, fee_token=fee_token)


@pytest.fixture
def owner():
    return GENESIS_ADMIN


class TestGenesisState:
    async def test_the_dev_genesis_seeds_an_empty_registry(self, w3, owner):
        """Read at block 0, so a validator another test adds cannot make this pass or fail."""
        assert await V2.fns.isInitialized().call(w3, block_identifier=0)
        assert await V2.fns.getInitializedAtHeight().call(w3, block_identifier=0) == 0
        assert await V2.fns.validatorCount().call(w3, block_identifier=0) == 0
        assert not await V2.fns.getActiveValidators().call(w3, block_identifier=0)
        assert await V2.fns.getNextNetworkIdentityRotationEpoch().call(w3, block_identifier=0) == 0
        held = await V2.fns.owner().call(w3, block_identifier=0)
        assert to_checksum_address(held) == owner.address  # the prefunded dev account


class TestJoining:
    """The set grows after block 0."""

    async def test_the_owner_adds_a_validator(self, w3, chain_id, owner):
        before = await V2.fns.validatorCount().call(w3)
        joiner = new_account()
        ingress = f"10.0.0.{1 + before % 250}:26656"
        pubkey, _ = await join(w3, chain_id, owner, joiner.address, ingress)

        assert await V2.fns.validatorCount().call(w3) == before + 1
        entry = await V2.fns.validatorByAddress(joiner.address).call(w3)
        assert entry[0] == pubkey and to_checksum_address(entry[1]) == joiner.address
        assert entry[2] == ingress
        assert entry[7] == 0, "a fresh validator is active, not deactivated"
        assert entry == await V2.fns.validatorByPublicKey(pubkey).call(w3)
        active = await V2.fns.getActiveValidators().call(w3)
        assert joiner.address in [to_checksum_address(v[1]) for v in active]

    async def test_a_validator_deactivates_itself(self, w3, chain_id, owner, funded_account):
        """Deactivation is not owner-only: an operator can withdraw its own node."""
        joiner = funded_account
        ingress = "10.9.0.1:26656"
        await join(w3, chain_id, owner, joiner.address, ingress)
        index = (await V2.fns.validatorByAddress(joiner.address).call(w3))[5]

        await send_call(w3, chain_id, joiner, V2.fns.deactivateValidator(index))
        assert (await V2.fns.validatorByAddress(joiner.address).call(w3))[7] != 0
        assert joiner.address not in [to_checksum_address(v[1]) for v in await V2.fns.getActiveValidators().call(w3)]

    async def test_a_rotated_key_still_leads_to_its_validator(self, w3, chain_id, owner, funded_account):
        """A validator replaces its own key, and the old one stays on record under its address."""
        validator = funded_account.address
        # The second endpoint stays held, so each run takes a pair of its own.
        subnet = 1 + await V2.fns.validatorCount().call(w3) % 250
        first, second = (f"10.9.{subnet}.{host}:26656" for host in (1, 2))
        old, _ = await join(w3, chain_id, owner, validator, first)
        index = (await V2.fns.validatorByAddress(validator).call(w3))[5]

        new, signature, egress, _ = enrolment(chain_id, validator, second, namespace=NS_ROTATE)
        rotate = V2.fns.rotateValidator(index, new, second, egress, signature)
        await send_call(w3, chain_id, funded_account, rotate)

        was, now = [await V2.fns.validatorByPublicKey(key).call(w3) for key in (old, new)]
        assert to_checksum_address(was[1]) == to_checksum_address(now[1]) == validator
        assert was[7] != 0 and now[7] == 0, "the old key is kept deactivated, the new one is live"


class TestRefusals:
    """What the registry will not accept, which bounds the owner's power."""

    async def test_mutators_are_owner_gated(self, w3):
        outsider = new_account()
        add = V2.fns.addValidator(outsider.address, b"\x11" * 32, "1.2.3.4:26656", "", outsider.address, b"")
        assert "Unauthorized" in await call_revert(w3, add, sender=outsider.address)
        handoff = V2.fns.transferOwnership(outsider.address)
        assert "Unauthorized" in await call_revert(w3, handoff, sender=outsider.address)

    async def test_the_owner_cannot_enrol_a_key_it_does_not_hold(self, w3, chain_id, owner):
        """The signature is what stops an admin from naming a node nobody runs."""
        joiner = new_account()
        pubkey, signature, egress, fee = enrolment(chain_id, joiner.address, "10.8.0.1:26656")
        stolen = V2.fns.addValidator(joiner.address, pubkey, "10.8.0.2:26656", egress, fee, signature)
        assert "InvalidSignature" in await call_revert(w3, stolen, sender=owner.address)

    async def test_a_signature_does_not_cross_chains(self, w3, chain_id, owner):
        joiner = new_account()
        pubkey, signature, egress, fee = enrolment(chain_id + 1, joiner.address, "10.7.0.1:26656")
        add = V2.fns.addValidator(joiner.address, pubkey, "10.7.0.1:26656", egress, fee, signature)
        assert "InvalidSignature" in await call_revert(w3, add, sender=owner.address)

    async def test_an_endpoint_has_to_be_one(self, w3, chain_id, owner):
        joiner = new_account()
        pubkey, signature, egress, fee = enrolment(chain_id, joiner.address, "not-an-endpoint", egress="10.6.0.1")
        add = V2.fns.addValidator(joiner.address, pubkey, "not-an-endpoint", egress, fee, signature)
        assert "NotIpPort" in await call_revert(w3, add, sender=owner.address)

    async def test_from_t14_an_endpoint_has_one_spelling_and_fits_its_length_byte(self, w3, owner):
        """An IPv4-mapped IPv6 address, or an endpoint past 255 bytes, is refused before the signature."""
        await skip_before(w3, "T14")
        joiner = new_account().address
        for ingress, egress in ((MAPPED, "10.5.0.1"), ("10.5.0.1:26656", MAPPED_IP), ("10.5.0.1:26656", "1" * 256)):
            add = V2.fns.addValidator(joiner, b"\x11" * 32, ingress, egress, joiner, b"")
            assert "InvalidIp" in await call_revert(w3, add, sender=owner.address), (ingress, egress)

    async def test_before_t14_a_mapped_endpoint_is_taken(self, held_back, owner):
        async with rpc(held_back("t14_time")) as w3:
            joiner = new_account().address
            pubkey, signature, egress, fee = enrolment(await w3.eth.chain_id, joiner, MAPPED, egress=MAPPED_IP)
            add = V2.fns.addValidator(joiner, pubkey, MAPPED, egress, fee, signature)
            assert await w3.eth.call({"from": owner.address, "to": V2_ADDR, "data": add.data})


class TestMigrationRetired:
    """#9350: from T15 V1 and V2's migration calls are unknown selectors."""

    MIGRATION = (V2.fns.migrateValidator(0), V2.fns.initializeIfMigrated())

    async def test_from_t15_they_are_unknown(self, w3, owner):
        await skip_before(w3, "T15")
        for call in (V1.fns.validatorCount(), *self.MIGRATION):
            assert UNKNOWN_FUNCTION in await call_revert(w3, call, sender=owner.address), call

    async def test_before_t15_they_dispatch(self, held_back, owner):
        async with rpc(held_back("t15_time")) as w3:
            assert await V1.fns.validatorCount().call(w3) == 0
            for call in self.MIGRATION:
                assert UNKNOWN_FUNCTION not in await call_revert(w3, call, sender=owner.address), call


@pytest.fixture(scope="module")
def onboarding_net(request, tmp_path_factory):
    """Three validators paying fees in xtask's temporary token, as the testnet does; short epochs."""
    flags = gas_token_flags(GENESIS_ADMIN.address)
    base = tmp_path_factory.mktemp("onboarding-net")
    yield from supervisord_net(request, base, 3, epoch_length=20, patch_genesis_flags=flags)


@pytest.mark.consensus
@pytest.mark.slow
class TestJoiningTheCommittee:
    """The next DKG deals a newcomer a share; from then on it proposes."""

    SHARE_TIMEOUT = 300
    BLOCKS = 60

    async def test_a_newcomer_signs_and_proposes_after_the_next_dkg(self, onboarding_net, owner, tmp_path):
        async with rpc(onboarding_net.node_rpc_url("node0")) as w3:
            chain_id = await w3.eth.chain_id
            # The owner also issues the token the network still pays fees in.
            token = to_checksum_address(await FEE.fns.userTokens(owner.address).call(w3))
            newcomer, key, ingress = new_account(), ECC.generate(curve="ed25519"), f"127.0.0.1:{free_port()}"
            signing_key = tmp_path / "signing.key"
            signing_key.write_text("0x" + key.seed.hex())

            # Without the token its blocks could collect no fee.
            await send_type_2(w3, owner, token, ERC20.fns.transfer(newcomer.address, 10**9).data)
            await send_call(w3, chain_id, newcomer, FEE.fns.setValidatorToken(token), fee_token=token)
            pubkey, _ = await join(w3, chain_id, owner, newcomer.address, ingress, key=key, fee_token=token)

            node = ValidatorNode(
                signing_key=signing_key,
                ingress=ingress,
                trusted_peers=_trusted_peers(onboarding_net.config, onboarding_net.data_dir),
                datadir=tmp_path / "node",
                log_path=tmp_path / "newcomer.log",
                genesis=onboarding_net.data_dir / "genesis.json",
                http_port=free_port(),
            )
            with running(node, want_block=0):
                deadline = time.time() + self.SHARE_TIMEOUT
                while not node.is_signer():
                    assert node.proc.poll() is None, f"the newcomer exited; see {node.log_path}"
                    assert time.time() < deadline, f"no share within {self.SHARE_TIMEOUT}s; see {node.log_path}"
                    await asyncio.sleep(2)
                _, members = await CURRENT_COMMITTEE.fns.getCommitteeMembers().call(w3)
                assert pubkey in members

                transfer = ERC20.fns.transfer(new_account().address, 1).data
                for _ in range(self.BLOCKS):
                    receipt = await send_type_2(w3, owner, token, transfer)
                    if (await w3.eth.get_block(receipt["blockNumber"]))["miner"] == newcomer.address:
                        break
                else:
                    pytest.fail(f"none of {self.BLOCKS} blocks was the newcomer's; see {node.log_path}")
