# tempo-e2e

End-to-end tests for the **tempo** EVM L1 binary.

## Quickstart

```bash
uv sync
make test                  # boots a local dev node and runs the whole suite
make test-tempo            # only tempo-native feature tests (TIP-20, AA tx, DEX, fees)
make test-consensus        # consensus_* RPC against a 4-validator BFT localnet
make test-consensus-docker # same, but validators run in Docker containers
make lint                  # ruff
```

## Parallel runs

`make test`, `test-tempo` and `test-consensus` run on pytest-xdist workers (`-n auto`), each with a
dev node of its own. `make test N=4` sets how many; `N=0`, like plain `pytest`, runs one test at a
time. Use that with `--pdb`, `-s` or `--tempo-rpc`, where every worker would write to the same chain.

## Consensus localnet

`make test-consensus` (or `pytest -m consensus --consensus`) launches four
validators that run real Simplex BFT consensus — `tempo-xtask generate-localnet`
writes the genesis and validator keys, and the nodes peer over 127.0.0.1 with
distinct ports (`--consensus.bypass-ip-check`, no loopback aliases needed). It
needs `tempo-xtask` built (`cargo build -p tempo-xtask`). Without `--consensus`
these tests skip, since a `--dev` node does not serve `consensus_*`.

`--consensus-validators N` sets the validator count (default 4, the minimum that
tolerates one fault). The fault-tolerance tests derive how many nodes to stop
from `N` (BFT `N = 3f + 1`) and skip when `N < 4`.

The datadir is kept after each run (pass `--clean-data` to wipe it). Every node
keeps its chain data and a live `node.log` you can `tail -f` mid-run.

### Docker mode

`make test-consensus-docker` (or `pytest -m consensus --consensus-docker`) runs
the *same* consensus tests with each validator in its own container, via a
generated `docker-compose.yml`. `tempo-xtask` still builds genesis + keys on the
host; the node binary comes from the image (default `tempo:latest`, override with
`TEMPO_IMAGE` / `--tempo-image`). RPC ports are published to the host, so the
tests are backend-agnostic. Skips if `docker` is missing or the image is absent.

The image must match the host `tempo-xtask` version. Pull it from
[ghcr.io/tempoxyz/tempo](https://github.com/tempoxyz/tempo/pkgs/container/tempo)
instead of building — `latest` tracks the newest `main` build, so it pairs with a
`tempo-xtask` built from an up-to-date checkout:

```bash
docker pull ghcr.io/tempoxyz/tempo:latest && docker tag ghcr.io/tempoxyz/tempo:latest tempo:latest
make test-consensus-docker
```

If your `tempo-xtask` comes from an older checkout, pull that release's tag
(e.g. `ghcr.io/tempoxyz/tempo:1.10.1`) rather than `latest`.

## Indexer RPCs

`eth_getTransactions` and the `token_*` namespace are registered on tempo but every
handler returns `unimplemented`, so by default `test_indexer.py` only checks the wire
contract (methods registered, params deserialize) — enough to pin the schema before
allegro serves it from a reth ExEx.

Pass `--indexer` once a backend answers them for real: the semantic tests then run and
compare against an oracle built from plain `eth_` RPC. On tempo they fail with
`unimplemented`, which is the point of the flag being opt-in.

`--tidx` additionally runs [tempoxyz/tidx](https://github.com/tempoxyz/tidx) (docker:
tidx + postgres) over the same node as a second, independent index, so the differential
tests are two implementations concurring rather than a node confirming itself. It binds
the node's RPC to `0.0.0.0` so the container can reach it, and skips if docker or the
image is missing. The two flags are orthogonal — tidx indexing the chain does not make
the node's own handlers answer, so the differential tests need both:

```bash
docker pull --platform linux/amd64 ghcr.io/tempoxyz/tidx:latest
pytest integration_tests/test_indexer.py --indexer --tidx
```

tidx publishes `linux/amd64` only, so an Apple-silicon host runs it emulated — via
Rosetta (Docker Desktop → Settings → General) or the QEMU handlers (`docker run
--privileged --rm tonistiigi/binfmt --install amd64`). The suite probes this up front
and skips with the docker error if neither is available.

Emulation is avoidable — tidx's Dockerfile has nothing architecture-specific in it:

```bash
git clone https://github.com/tempoxyz/tidx && cd tidx && docker build -t tidx:local .
TIDX_IMAGE=tidx:local TIDX_PLATFORM= pytest integration_tests/test_indexer.py --indexer --tidx
```

`TIDX_PLATFORM=` matters as much as `$TIDX_IMAGE`: at its default the compose file still
pins `linux/amd64`, so a native image is emulated anyway, or refused for having no amd64
variant.

## Replay image

The `Dockerfile` builds an image that runs `integration_tests.replay` (Python 3.14, deps from
`uv.lock`, non-root uid 10001, `tini` as PID 1). The `contracts` submodule must be checked out:
`anchoring.py` reads `contracts/layout/` at import.

```bash
git submodule update --init contracts
docker build --build-arg VCS_REF="$(git rev-parse HEAD)" -t nvnm-replay:"$(git rev-parse --short HEAD)" .
```

CI pushes it as `ghcr.io/nvnm-chain/nvnm-next-e2e`, tagged with the commit's short SHA. Replay prints the
full one (`VCS_REF`, or a checkout's HEAD) when it starts.

The arguments are those of `python -m integration_tests.replay`. The default is `--help`.

```bash
# read-only: id,name CSV of the registries on the node
docker run --rm -e TEMPO_RPC=http://host.docker.internal:8545 nvnm-replay:<tag> ids

# signs: key from a file (REPLAY_KEY_FILE), the export mounted read-only
docker run --rm \
  -e TEMPO_RPC=http://host.docker.internal:8545 \
  -e NVNMCHAIN_EXPORT_DIR=/data/mainnet-full-export \
  -e REPLAY_KEY_FILE=/secrets/replay-key \
  -v "$PWD/mainnet-full-export:/data/mainnet-full-export:ro" \
  -v "$PWD/replay-key:/secrets/replay-key:ro" \
  nvnm-replay:<tag> records --ramp 2026-12-01:25000
```

| Variable | Meaning |
|---|---|
| `TEMPO_RPC` | node JSON-RPC (default `http://127.0.0.1:8545`) |
| `NVNMCHAIN_EXPORT_DIR` | unpacked export (`registries.json`, `manifest.json`) |
| `NVNMCHAIN_API` | old chain API (default `https://api.nvnmchain.io`) |
| `REPLAY_KEY`, `REPLAY_KEY_FILE` | the signing key, or a file holding it |
| `REPLAY_PER_BLOCK` | as in `--help`; default 2 |
| `REPLAY_FIRST_ID` | as in `--help`; default 1 |
| `REPLAY_WRITERS` | as in `--help` |

`REPLAY_REGISTRIES` is not read by replay: `systemd/replay@.service` expands it into
positional arguments. In a container, pass registries as arguments after the command, for example
`records us-ca1 --ramp 2026-11-24:25000` (Kubernetes: `args: ["records", "us-ca1", "--ramp", "$(REPLAY_RAMP)"]`).

`python -m integration_tests.replay_predict` predicts a records run from the same ramp, without a node.
`replay check` watches that run until it ends and can post to Telegram; `--help` says what.

The image writes nothing to its filesystem except through Python's `multiprocessing` (`/dev/shm`,
`/tmp`). With `readOnlyRootFilesystem: true`, mount an `emptyDir` at `/tmp`. `os.cpu_count()` sees the
node's cores, not the pod's limit, and replay starts 4 fewer workers than it counts. Set
`PYTHON_CPU_COUNT` to the pod's CPU limit plus 4.

## Markers

- `tempo` — tempo-native features (TIP-20, AA tx, nonces, fees, DEX)
- `consensus` — needs the multi-validator consensus localnet; skips on a `--dev` node
- `anchoring` — needs the nvnmchain-contracts submodule at `contracts/`
- `slow` — long-running (e.g. node restart)

## Test map

### Liveness & core EVM/RPC

| File | TIP(s) | Covers |
|---|---|---|
| `test_smoke.py` | — | blocks advance |
| `test_chain_id.py` | — | `net_version` matches the chain id; a chain id no binary claims; bootnodes by chain id (`slow`) |
| `test_rpc.py` | TIP-1031 | client version, not-syncing, tx-by-hash (0x76 AA), block receipts, state override, the gas-price oracle over zero tips |
| `test_eip1559.py` | EIP-1559 | effective price is base fee plus tip, capped by maxFee; maxFee-below-basefee rejection |
| `test_fee_history.py` | — | `eth_feeHistory` shape and reward percentiles |
| `test_filters.py` | — | event logs / filters: `get_logs` over a range, block & log filters, query limits |
| `test_indexer.py` | — | `eth_getTransactions` / `token_*`: wire contract vs the stubs, semantics vs an `eth_` oracle (`--indexer`) and vs tidx (`--tidx`) |
| `test_subscribe.py` | — | `eth_subscribe`: new heads, logs |
| `test_tracing.py` | — | callTracer, struct logs and vmTrace of a batch's every call, a failing call, a self-destruct, a block's traces |
| `test_contract.py` | — | EVM contract deploy + call via tempo (0x76) txs |
| `test_native_token.py` | — | no native token: `BALANCE` opcode is 0, `eth_getBalance` is a fixed placeholder |
| `test_block_hashes.py` | EIP-2935 | history-storage predeploy: present at genesis, in-window hash read, out-of-window revert |
| `test_mempool.py` | — | `txpool_content` and `operator_peers` RPCs; what the pool admits, holds and evicts |
| `test_faucet.py` | — | `tempo_fundAddress` faucet RPC |
| `test_simulate.py` | — | `tempo_simulateV1`: gas for a reverting call, transfer trace + TIP-20 metadata |
| `test_validation.py` | — | malformed / unfunded tx rejection |
| `test_gas.py` | TIP-1000, TIP-1010 | gas estimation/accounting: state-creation cost, 30M per-tx cap |
| `test_node_ops.py` | — | restart from persisted state, refused start-up flags and `consensus info` misuse, a genesis ahead of the clock (`slow`) |
| `test_snapshot.py` | — | `tempo snapshot-manifest` / `tempo download` round trip, for a dev node and a follower (`slow`) |

### Genesis & hardforks

| File | TIP(s) | Covers |
|---|---|---|
| `test_genesis.py` | — | what `tempo-xtask generate-genesis` writes: anchoring proxy, nUSD, OUSD, the deployment gas token, `--hardfork` |
| `test_hardfork.py` | — | fork boundaries crossed on a running chain install the genesis state they skipped; T12's anchoring proxy; T13's dropped system calls; T14's admin-key demotion; `shadow-replay` (`slow`) |
| `test_abi_strictness.py` | TIP-1100 | strict precompile calldata decoding from T11, trailing bytes allowed again at T12, per-word gas |

### Tempo native tx & account abstraction

| File | TIP(s) | Covers |
|---|---|---|
| `test_tempo_tx.py` | — | native 0x76 tx: heterogeneous batching under one nonce, validity windows, a tip above the fee cap |
| `test_p256_webauthn.py` | — | P-256 / WebAuthn (passkey) signatures, as the sender and as a keychain access key |
| `test_standard_tx.py` | TIP-1060 | unmodified type-2 tx pays gas in the default stablecoin |
| `test_nonces.py` | — | 2D nonces: parallel keys, sequencing, replay, Nonce precompile |
| `test_expiring_nonce.py` | TIP-1009 | expiring nonces: success, expiry, replay, max-window, zero-nonce |
| `test_7702.py` | EIP-7702 | set-code delegation: install, execute, revoke |
| `test_access_keys.py` | — | an access key provisioned inline signs a tempo tx |
| `test_configurable_accounts.py` | TIP-1112 | configurable accounts (T14): EOA upgrade, owner quorum, rotation, as a key's parent and as a key |
| `test_access_key_scopes.py` | TIP-1011 | scoped access keys: call scoping, spend caps, period resets |
| `test_permit.py` | TIP-1004 | EIP-2612 permit: 712 approval, domain, expiry/wrong-signer/replay reverts |
| `test_keychain_admin.py` | TIP-1049, TIP-1053, TIP-1137 | AccountKeychain admin keys + witnesses (T5/T6), none made from T14 |
| `test_signature_precompile.py` | TIP-1020 | SignatureVerifier precompile: recover/verify, admin/expired-key cases |

### TIP-20 stablecoin & addressing

| File | TIP(s) | Covers |
|---|---|---|
| `test_tip20.py` | TIP-20 | transfer, approve/transferFrom, transferWithMemo |
| `test_tip20_factory.py` | TIP-20, TIP-1006 | factory: createToken, ISSUER_ROLE, mint, burn, `burnAt` (T12) |
| `test_virtual_address.py` | TIP-1022, TIP-1035 | virtual addresses (T3+): deposit/mint/transferFrom forward to master |
| `test_channel_reserve.py` | TIP-1034, TIP-1035 | payment-channel reserve (T5): lock, voucher settle, close/refund |

### Policies

| File | TIP(s) | Covers |
|---|---|---|
| `test_policy.py` | TIP-403, TIP-1022 | transfer policy whitelist/blacklist; virtual address rejected as member |
| `test_compound_policy.py` | TIP-1015, TIP-403 | compound policies compose sender/recipient/mint sub-policies by role (T2+) |
| `test_receive_policy.py` | TIP-1028, TIP-403 | receive policies + guard (T6): escrow/claim/recovery, token/sender filters |

### Fees, gas market, storage credits & rewards

| File | TIP(s) | Covers |
|---|---|---|
| `test_fee_amm.py` | — | a creator seeds a FeeManager AMM pool and pays gas through it, no-pool token rejected naming the fee token, the temporary deployment gas token |
| `test_fee_routing.py` | TIP-1033 | two-hop FeeAMM routing X→ALPHA→PATH; direct-pool preference; m² haircut |
| `test_fee_token.py` | TIP-1115 | pay gas in a chosen stablecoin via the `fee_token` field (FeeAMM), or by the fallback list when none is named |
| `test_fee_sponsor.py` | — | a fee payer covers gas for another account; unfunded payer rejected |
| `test_fee_manager_policy.py` | TIP-1042 | FeeManager policy exemptions (T8+): blacklist still pays gas; mint/burn auth |
| `test_dynamic_basefee.py` | TIP-1067 | dynamic base fee: congestion raises, idle decays (EIP-1559 integer formula) |
| `test_storage_credits.py` | TIP-1060, TIP-1064 | storage credits (T7): slot-delete mint, recreate refund, replace consume |
| `test_payment_lane.py` | TIP-1045 | payment-lane classification (T5): general lane capped, TIP-20 payments not, a 32-byte tag on a payment (T15) |
| `test_rewards_deprecation.py` | TIP-1075 | TIP-20 rewards deprecation (T8 removes machinery): opt-in/distribute noop, no accrual |

### DEX

| File | TIP(s) | Covers |
|---|---|---|
| `test_dex.py` | TIP-1030, TIP-1056, TIP-1087 | stablecoin DEX against PATH_USD: limit orders & swaps, same-tick flip orders (flip-in-place, cancel refund; T5+), book index (T8+) |

### Precompiles & on-chain config

| File | TIP(s) | Covers |
|---|---|---|
| `test_precompiles.py` | — | a contract STATICCALLs each enshrined precompile for deterministic output |
| `test_current_committee.py` | TIP-1070 | current-committee precompile (T8+): read members, system-only writes, epoch boundary |
| `test_validator_config.py` | TIP-1017 | ValidatorConfig V2 append-only registry: genesis state, key rotation, owner-gated mutators, endpoint bounds (T14) |
| `test_zone_factory.py` | TIP-1091 | zone factory: the genesis owner flags, T12 handing it to the registry owner, a zone's portal |
| `test_anchoring.py` | — | anchoring contract at `0x…0a00`: the precompile's ABI, a seed corpus loaded at block 0, writes on top, each sender type as the caller, owner recovery |
| `test_anchoring_service.py` | — | nvnmchain-anchoring translating the node's search onto the module's REST route: its JSON, its mode names and `/health` |
| `test_anchoring_name_index.py` | — | the node's own name index (`--anchoring.name-index`): the seeded corpus, which emitted no logs, and a live registry |

### Consensus & networking (`consensus` marker)

| File | TIP(s) | Covers |
|---|---|---|
| `test_consensus_rpc.py` | TIP-1031 | `consensus_*` RPC on a multi-validator localnet; restart / quorum recovery |
| `test_consensus_storage.py` | — | SIGKILL/unclean-kill recovery, consensus-storage wipe rejoin, strict-startup (`slow`) |
| `test_public_node.py` | — | validators→follower→public→proxy: sync, same-fork, devp2p peering, tx gossip |
| `test_devp2p_sync.py` | — | `--consensus.devp2p.finalizations`: a follower with a dead upstream syncs from its peers (`slow`) |

### allegro (`--backend allegro`)

| File | TIP(s) | Covers |
|---|---|---|
| `test_valset.py` | — | genesis-embedded validators, finalization, sub-second timestamps |
| `test_payload.py` | — | proposals reuse the payload job prepared a view early |
