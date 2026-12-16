"""ABIs for tempo precompiles, each bound to its address; token ops reuse ``eth_contract.erc20.ERC20``."""

from eth_contract import Contract
from eth_utils import to_checksum_address
from tempo.constants import (
    ACCOUNT_KEYCHAIN_ADDRESS,
    ADDRESS_REGISTRY_ADDRESS,
    FEE_MANAGER_ADDRESS,
    NONCE_ADDRESS,
    RECEIVE_POLICY_GUARD_ADDRESS,
    SIGNATURE_VERIFIER_ADDRESS,
    STABLECOIN_DEX_ADDRESS,
    STORAGE_CREDITS_ADDRESS,
    TIP20_CHANNEL_RESERVE_ADDRESS,
    TIP20_FACTORY_ADDRESS,
    TIP403_REGISTRY_ADDRESS,
    VALIDATOR_CONFIG_ADDRESS,
    VALIDATOR_CONFIG_V2_ADDRESS,
)
from tempo.contracts import ACCOUNT_KEYCHAIN as _ACCOUNT_KEYCHAIN

# 2D nonce precompile (INonce). Nonce key 0 is the protocol nonce and reverts here.
NONCE = Contract.from_abi(
    ["function getNonce(address account, uint256 nonceKey) view returns (uint64)"], to=NONCE_ADDRESS
)

# Stablecoin DEX precompile (IStablecoinDEX): order book keyed against PATH_USD.
DEX = Contract.from_abi(
    [
        "function place(address token, uint128 amount, bool isBid, int16 tick) returns (uint128 orderId)",
        "function placeFlip(address token, uint128 amount, bool isBid, int16 tick, int16 flipTick) returns (uint128 orderId)",
        "function cancel(uint128 orderId)",
        "function createPair(address base) returns (bytes32 key)",
        "function balanceOf(address user, address token) view returns (uint128)",  # internal (escrow) balance
        "function withdraw(address token, uint128 amount)",
        "function swapExactAmountIn(address tokenIn, address tokenOut, uint128 amountIn, uint128 minAmountOut) returns (uint128 amountOut)",
        "function quoteSwapExactAmountIn(address tokenIn, address tokenOut, uint128 amountIn) view returns (uint128 amountOut)",
        "function getOrder(uint128 orderId) view returns ((uint128 orderId, address maker, bytes32 key, bool isBid, int16 tick, uint128 amount, uint128 remaining, uint128 prev, uint128 next, bool isFlip, int16 flipTick))",
        "function nextOrderId() view returns (uint128)",
        "function pairKey(address a, address b) pure returns (bytes32)",
        "function tickToPrice(int16 tick) pure returns (uint32)",
        "function priceToTick(uint32 price) pure returns (int16)",
        "function MIN_ORDER_AMOUNT() pure returns (uint128)",
        "function storageCredits(address user) view returns (uint64)",  # TIP-1064 reusable-order credits
        # TIP-1087 (T8+): a book carries a compact index into the append-only book_keys vector,
        # so orders can store the 4-byte index instead of the 32-byte key.
        "function bookIndexForKey(bytes32 bookKey) view returns (bool set, uint32 index)",
        "function bookKeyForIndex(uint32 index) view returns (bytes32 bookKey)",
        "function setBookIndex(uint32 index)",
    ],
    to=STABLECOIN_DEX_ADDRESS,
)

# Fee manager / fee AMM precompile (IFeeManager + IFeeAMM).
FEE = Contract.from_abi(
    [
        "function setUserToken(address token)",
        "function setValidatorToken(address token)",
        "function userTokens(address user) view returns (address)",
        "function validatorTokens(address validator) view returns (address)",
        "function getPool(address userToken, address validatorToken) view returns ((uint128 reserveUserToken, uint128 reserveValidatorToken))",
        "function getPoolId(address userToken, address validatorToken) pure returns (bytes32)",
        "function mint(address userToken, address validatorToken, uint256 amountValidatorToken, address to) returns (uint256 liquidity)",
        "function burn(address userToken, address validatorToken, uint256 liquidity, address to) returns (uint256 amountUserToken, uint256 amountValidatorToken)",
        "function liquidityBalances(bytes32 poolId, address user) view returns (uint256)",
        "function collectedFees(address validator, address token) view returns (uint256)",
        "function distributeFees(address validator, address token)",
        "function claimFeeShares(address token)",
        "function feeWallets() view returns (address, address, address, address)",
        "function proposeFeeWallet(address wallet)",
        "function acceptFeeWallet()",
        "event FeesDistributed(address indexed validator, address indexed token, uint256 amount)",
    ],
    to=FEE_MANAGER_ADDRESS,
)

# TIP-20 token factory (ITIP20Factory) and AccessControl on the created tokens.
TIP20_FACTORY = Contract.from_abi(
    [
        "function createToken(string name, string symbol, string currency, address quoteToken, address admin, bytes32 salt) returns (address)",
        "function createToken(string name, string symbol, string currency, address quoteToken, address admin, bytes32 salt, string logoURI) returns (address)",
        "function isTIP20(address token) view returns (bool)",
    ],
    to=TIP20_FACTORY_ADDRESS,
)
TIP20_ROLES = Contract.from_abi(["function grantRole(bytes32 role, address account)"])

# AccountKeychain: tempo-py's bindings plus the views only tests read.
ACCOUNT_KEYCHAIN = Contract(
    [
        *_ACCOUNT_KEYCHAIN.abi,
        *Contract.from_abi(
            [
                "function getRemainingLimitWithPeriod(address account, address keyId, address token)"
                " view returns (uint256 remaining, uint64 periodEnd)",
                "function getKey(address account, address keyId)"
                " view returns ((uint8 signatureType, address keyId, uint64 expiry, bool enforceLimits, bool isRevoked))",
            ]
        ).abi,
    ],
    tx={"to": ACCOUNT_KEYCHAIN_ADDRESS},
)

# Configurable account precompile (TIP-1112, T14+): an account whose owner quorum signs for it.
CONFIGURABLE_ACCOUNT_ADDRESS = to_checksum_address("0xAACC000000000000000000000000000000000000")
_OWNERS = "(address owner, uint8 weight)[]"
_CONFIG = f"(bytes32 salt, uint64 version, uint8 threshold, {_OWNERS} owners)"
CONFIGURABLE_ACCOUNT = Contract.from_abi(
    [
        f"function deriveAccount(bytes32 salt, uint8 threshold, {_OWNERS} owners) pure returns (address)",
        "function getConfigCommitment(address account) view returns (bytes32)",
        f"function updateConfig({_CONFIG} current, uint8 threshold, {_OWNERS} owners)",
        f"function upgradeAccount(uint8 threshold, {_OWNERS} owners) returns (bytes32)",
        f"event ConfigurableAccountConfigUpdated(address indexed account, bytes32 salt, uint64 version,"
        f" uint8 threshold, {_OWNERS} owners)",
        f"event AccountUpgraded(address indexed account, bytes32 indexed commitment, bytes32 salt, uint8 threshold,"
        f" {_OWNERS} owners)",
    ],
    to=CONFIGURABLE_ACCOUNT_ADDRESS,
)

# Tempo TIP-20 extensions beyond ERC-20 (standard ops use eth_contract.erc20.ERC20).
TIP20 = Contract.from_abi(
    [
        "function transferWithMemo(address to, uint256 amount, bytes32 memo)",
        "function burn(uint256 amount)",
        "function burnAt(address from, uint256 amount)",
        "function BURN_AT_ROLE() view returns (bytes32)",
        "function changeTransferPolicyId(uint64 newPolicyId)",
        "function transferPolicyId() view returns (uint64)",
        "function logoURI() view returns (string)",
        "function setLogoURI(string newLogoURI)",
        "function pause()",
        "function paused() view returns (bool)",
        "function PAUSE_ROLE() view returns (bytes32)",
    ]
)

# EIP-2612 permit on TIP-20 tokens (TIP-1004, T2+). The 712 domain is
# {name: token.name(), version: "1", chainId, verifyingContract: token}.
TIP20_PERMIT = Contract.from_abi(
    [
        "function permit(address owner, address spender, uint256 value, uint256 deadline, uint8 v, bytes32 r, bytes32 s)",
        "function nonces(address owner) view returns (uint256)",
        "function DOMAIN_SEPARATOR() view returns (bytes32)",
        "function name() view returns (string)",
    ]
)

# TIP-20 rewards, deprecated by TIP-1075: at T7 setRewardRecipient/distributeReward
# are silent no-ops and transfers no longer accrue.
TIP20_REWARDS = Contract.from_abi(
    [
        "function setRewardRecipient(address recipient)",
        "function distributeReward(uint256 amount)",
        "function claimRewards() returns (uint256)",
        "function optedInSupply() view returns (uint128)",
        "function globalRewardPerToken() view returns (uint256)",
        "function getPendingRewards(address account) view returns (uint128)",
        "function userRewardInfo(address account) view returns (address rewardRecipient, uint256 rewardPerToken, uint256 rewardBalance)",
    ]
)

# TIP-403 transfer-policy registry (ITIP403Registry); PolicyType: WHITELIST=0, BLACKLIST=1, COMPOUND=2.
TIP403 = Contract.from_abi(
    [
        "function createPolicy(address admin, uint8 policyType) returns (uint64)",
        "function modifyPolicyWhitelist(uint64 policyId, address account, bool allowed)",
        "function modifyPolicyBlacklist(uint64 policyId, address account, bool restricted)",
        "function isAuthorized(uint64 policyId, address user) view returns (bool)",
        "function policyIdCounter() view returns (uint64)",
        "function policyData(uint64 policyId) view returns (uint8 policyType, address admin)",
        # Compound policies (TIP-1015, T2+): three simple sub-policies dispatched by role.
        "function createCompoundPolicy(uint64 senderPolicyId, uint64 recipientPolicyId, uint64 mintRecipientPolicyId) returns (uint64)",
        "function isAuthorizedSender(uint64 policyId, address user) view returns (bool)",
        "function isAuthorizedRecipient(uint64 policyId, address user) view returns (bool)",
        "function isAuthorizedMintRecipient(uint64 policyId, address user) view returns (bool)",
        "function compoundPolicyData(uint64 policyId) view returns (uint64 senderPolicyId, uint64 recipientPolicyId, uint64 mintRecipientPolicyId)",
        # Receive policies (TIP-1028, T6+): a receiver sets which senders/tokens it accepts.
        "function setReceivePolicy(uint64 senderPolicyId, uint64 tokenFilterId, address recoveryAuthority)",
        "function validateReceivePolicy(address token, address sender, address receiver) view returns (bool authorized, uint8 blockedReason)",
    ],
    to=TIP403_REGISTRY_ADDRESS,
)

# Receive policy guard precompile (IReceivePolicyGuard, TIP-1028, T6+): a transfer blocked
# by the recipient's receive policy is escrowed here (not reverted); the receiver claims it.
# `receipt` is the self-describing witness bytes emitted in the TransferBlocked event.
RECEIVE_POLICY_GUARD = Contract.from_abi(
    [
        "function balanceOf(bytes receipt) view returns (uint256 amount)",
        "function claim(address to, bytes receipt)",
        "function burnBlockedReceipt(bytes receipt)",
    ],
    to=RECEIVE_POLICY_GUARD_ADDRESS,
)

# ValidatorConfig V1 (IValidatorConfig); V2 shares its validatorCount selector.
VALIDATOR_CONFIG = Contract.from_abi(["function validatorCount() view returns (uint64)"], to=VALIDATOR_CONFIG_ADDRESS)

# ValidatorConfig V2 (TIP-1017, 0xCccC…01): append-only validator registry.
_VALIDATOR_TUPLE = (
    "(bytes32 publicKey, address validatorAddress, string ingress, string egress,"
    " address feeRecipient, uint64 index, uint64 addedAtHeight, uint64 deactivatedAtHeight)"
)
VALIDATOR_CONFIG_V2 = Contract.from_abi(
    [
        "function owner() view returns (address)",
        "function isInitialized() view returns (bool)",
        "function getInitializedAtHeight() view returns (uint64)",
        "function validatorCount() view returns (uint64)",
        f"function getActiveValidators() view returns ({_VALIDATOR_TUPLE}[])",
        "function getNextNetworkIdentityRotationEpoch() view returns (uint64)",
        "function addValidator(address validatorAddress, bytes32 publicKey, string ingress, string egress,"
        " address feeRecipient, bytes signature) returns (uint64)",
        "function deactivateValidator(uint64 idx)",
        "function rotateValidator(uint64 idx, bytes32 publicKey, string ingress, string egress, bytes signature)",
        "function setFeeRecipient(uint64 idx, address feeRecipient)",
        f"function validatorByAddress(address validatorAddress) view returns ({_VALIDATOR_TUPLE})",
        f"function validatorByPublicKey(bytes32 publicKey) view returns ({_VALIDATOR_TUPLE})",
        "function transferOwnership(address newOwner)",
        "function migrateValidator(uint64 idx)",
        "function initializeIfMigrated()",
    ],
    to=VALIDATOR_CONFIG_V2_ADDRESS,
)

# Zone factory precompile (TIP-1091, T10+): slot 0 packs the owner above a 32-bit nextZoneId.
ZONE_FACTORY_ADDRESS = to_checksum_address("0x5AF2000000000000000000000000000000000000")
_ZONE_PARAMS = (
    "(address initialToken, bool accessMode, bool gatewayMode, address[] allowedAccounts,"
    " address[] zoneGateways, address admin, address[] sequencers, uint8 threshold, string rpcUrl)"
)
_ZONE_INFO = (
    "(uint32 zoneId, address portal, bool accessMode, bool gatewayMode, address admin,"
    " address[] sequencers, uint8 threshold, address verifier, string rpcUrl)"
)
ZONE_FACTORY = Contract.from_abi(
    [
        "function owner() view returns (address)",
        "function nextZoneId() view returns (uint32)",
        "function transferOwnership(address newOwner)",
        f"function createZone({_ZONE_PARAMS} params) returns (uint32 zoneId, address portal)",
        f"function zones(uint32 id) view returns ({_ZONE_INFO} info)",
        "function isZonePortal(address portal) view returns (bool)",
        "event OwnershipTransferred(address indexed previousOwner, address indexed newOwner)",
        "event ZoneCreated(uint32 indexed zoneId, address indexed portal, address initialToken, bool accessMode,"
        " bool gatewayMode, address admin, address[] sequencers, uint8 threshold, address verifier)",
    ],
    to=ZONE_FACTORY_ADDRESS,
)
UPSTREAM_ZONE_OWNER = to_checksum_address("0xaF571FD4B3AD43a5807A5E58bFb25ea1aB327A14")  # INITIAL_FACTORY_OWNER

# Each zone's portal is an ERC-1167 proxy to this one implementation, which keeps no state of its own.
ZONE_PORTAL_IMPLEMENTATION = to_checksum_address("0x5AD1000000000000000000000000000000000000")
ZONE_MESSENGER_ADDRESS = to_checksum_address("0x5A4D000000000000000000000000000000000000")
ZONE_VERIFIER_ADDRESS = to_checksum_address("0x5A56000000000000000000000000000000000000")
ZONE_PORTAL = Contract.from_abi(
    [
        "function zoneId() view returns (uint32)",
        "function admin() view returns (address)",
        "function messenger() view returns (address)",
        "function verifier() view returns (address)",
        "function leader() view returns (address)",
        "function sequencerThreshold() view returns (uint8)",
        "function isSequencer(address account) view returns (bool)",
        "function isTokenEnabled(address token) view returns (bool)",
    ]
)

# Current committee precompile (ICurrentCommittee, TIP-1070, T8+): the committee picked by
# the epoch-boundary DKG outcome, written by a system call.
CURRENT_COMMITTEE_ADDRESS = to_checksum_address("0xC077E00000000000000000000000000000000000")
CURRENT_COMMITTEE = Contract.from_abi(
    [
        "function getCommitteeMembers() view returns (uint64 epoch, bytes32[] publicKeys)",
        "function setCommitteeMembers(uint64 epoch, bytes32[] publicKeys)",  # system-only: msg.sender must be 0x0
    ],
    to=CURRENT_COMMITTEE_ADDRESS,
)

# Address registry precompile (IAddressRegistry, TIP-1022, T3+): virtual-address forwarding.
# A master registers with a proof-of-work salt; deposits to a derived virtual address
# (masterId ‖ 0xFD*10 ‖ userTag) are forwarded to the master by the TIP-20 transfer path.
ADDRESS_REGISTRY = Contract.from_abi(
    [
        "function registerVirtualMaster(bytes32 salt) returns (bytes4 masterId)",
        "function getMaster(bytes4 masterId) view returns (address)",
        "function resolveRecipient(address to) view returns (address)",
        "function resolveVirtualAddress(address virtualAddr) view returns (address)",
        "function isVirtualAddress(address addr) pure returns (bool)",
        "function decodeVirtualAddress(address addr) pure returns (bool isVirtual, bytes4 masterId, bytes6 userTag)",
        "function isImplicitlyApproved(address addr) view returns (bool)",  # TIP-1035 implicit-approval list
    ],
    to=ADDRESS_REGISTRY_ADDRESS,
)

# Signature verifier precompile (ISignatureVerifier, TIP-1020, T3+; verifyKeychain* are T6+).
# recover/verify take a tempo signature (a plain 65-byte secp256k1 blob has no type prefix).
SIGNATURE_VERIFIER = Contract.from_abi(
    [
        "function recover(bytes32 hash, bytes signature) view returns (address)",
        "function verify(address signer, bytes32 hash, bytes signature) view returns (bool)",
        "function verifyKeychain(address account, bytes32 hash, bytes signature) view returns (bool)",
        "function verifyKeychainAdmin(address account, bytes32 hash, bytes signature) view returns (bool)",
    ],
    to=SIGNATURE_VERIFIER_ADDRESS,
)

# Storage credits precompile (IStorageCredits, TIP-1060, T7+): deleting a storage slot
# mints a credit to the slot's owner; mode/budget (Refund=0/Preserve=1/Direct=2) are
# transaction-local. mode 3 is reserved -> InvalidMode().
STORAGE_CREDITS = Contract.from_abi(
    [
        "function balanceOf(address account) view returns (uint64)",
        "function modeOf(address account) view returns (uint8)",
        "function budgetOf(address account) view returns (uint64)",
        "function setMode(uint8 newMode)",
        "function setBudget(uint64 credits)",
    ],
    to=STORAGE_CREDITS_ADDRESS,
)

# TIP-20 payment-channel reserve precompile (TIP-1034, T5+). `descriptor` is the
# 7-field channel identity; `expiringNonceHash` is assigned at open (read from the
# ChannelOpened event). settle's signature is an EIP-712 voucher over getVoucherDigest.
_CR_DESC = (
    "(address payer,address payee,address operator,address token,bytes32 salt,"
    "address authorizedSigner,bytes32 expiringNonceHash)"
)
_CR_STATE = "(uint96 settled,uint96 deposit,uint32 closeRequestedAt)"
TIP20_CHANNEL_RESERVE = Contract.from_abi(
    [
        "function CLOSE_GRACE_PERIOD() view returns (uint64)",
        "function domainSeparator() view returns (bytes32)",
        "function open(address payee, address operator, address token, uint96 deposit, bytes32 salt, address authorizedSigner) returns (bytes32 channelId)",
        f"function topUp({_CR_DESC} descriptor, uint96 additionalDeposit)",
        f"function requestClose({_CR_DESC} descriptor)",
        f"function settle({_CR_DESC} descriptor, uint96 cumulativeAmount, bytes signature)",
        # close is payee/operator-side and bypasses the grace period; withdraw is payer-side and timed.
        f"function close({_CR_DESC} descriptor, uint96 cumulativeAmount, uint96 captureAmount, bytes signature)",
        f"function withdraw({_CR_DESC} descriptor)",
        f"function getChannelState(bytes32 channelId) view returns ({_CR_STATE})",
        "function getVoucherDigest(bytes32 channelId, uint96 cumulativeAmount) view returns (bytes32)",
        f"function verifyVoucher({_CR_DESC} descriptor, uint96 cumulativeAmount, bytes signature) view returns (bool)",
        "event ChannelOpened(bytes32 indexed channelId, address indexed payer, address indexed payee, address operator,"
        " address token, address authorizedSigner, bytes32 salt, bytes32 expiringNonceHash, uint96 deposit)",
        "event OpeningCommitmentRecorded(bytes32 indexed channelId, address indexed signer, bytes32 commitment)",
    ],
    to=TIP20_CHANNEL_RESERVE_ADDRESS,
)

# Anchoring (0x…0a00): the precompile's methods and events, as a contract placed in genesis.
_ANCHORING_PAGE = "(bytes key, uint64 offset, uint64 limit, bool countTotal, bool reverse)"
_ANCHORING_PAGE_OUT = "(bytes nextKey, uint64 total)"
_ANCHORING_RECORD = (
    "(string uri, string checksum, string checksumAlgo, string metadata, string timestamp, string status,"
    " uint64 recordId, uint64 index, bool isLatest, uint64 registryId)"
)
_ANCHORING_REGISTRY = "(uint64 id, string name, string description, string creator, string createdAt, string metadata)"
ANCHORING_ADDRESS = to_checksum_address("0x0000000000000000000000000000000000000a00")
ANCHORING = Contract.from_abi(
    [
        "function addRegistry(string name, string description, string metadata) returns (uint64 registryId)",
        f"function addRecord({_ANCHORING_RECORD} record) returns (uint64 recordId)",
        "function updateRecordStatus(uint64 registryId, uint64 recordId, uint64 index, string status)",
        f"function records(uint64 registryId, string checksum, uint64 recordId, uint64 index, {_ANCHORING_PAGE} pagination)"
        f" view returns ({_ANCHORING_RECORD}[] recordsOut, {_ANCHORING_PAGE_OUT} paginationOut)",
        f"function registries(uint64 registryId, {_ANCHORING_PAGE} pagination)"
        f" view returns ({_ANCHORING_REGISTRY}[] registriesOut, {_ANCHORING_PAGE_OUT} paginationOut)",
        # matchMode 0/1 (exact) only; prefix, suffix and contains revert.
        f"function registriesByName(string name, uint8 matchMode, {_ANCHORING_PAGE} pagination)"
        f" view returns ({_ANCHORING_REGISTRY}[] registriesOut, {_ANCHORING_PAGE_OUT} paginationOut)",
        "function grantRole(uint64 registryId, string checksum, address account, string role)",
        "function revokeRole(uint64 registryId, string checksum, address account, string role)",
        # The contract's own role views and ERC-173 ownership; the precompile had neither.
        "function hasRole(bytes32 role, address account) view returns (bool)",
        "function roleMemberCount(bytes32 role) view returns (uint256)",
        "function owner() view returns (address)",
        "function transferOwnership(address newOwner)",
        "event OwnershipTransferred(address indexed previousOwner, address indexed newOwner)",
        # UUPS, behind the ERC-1967 proxy T12 puts here.
        "function upgradeToAndCall(address newImplementation, bytes data) payable",
        "event Upgraded(address indexed implementation)",
        "event AddRegistry(address indexed caller, uint64 registryId, string name)",
        "event AddRecord(address indexed caller, uint64 registryId, uint64 recordId, uint64 index, string checksum)",
        "event UpdateRecordStatus(address indexed caller, uint64 registryId, uint64 recordId, uint64 index, string status)",
        "event GrantRole(address indexed caller, uint64 registryId, string checksum, address account, string role)",
        "event RevokeRole(address indexed caller, uint64 registryId, string checksum, address account, string role)",
    ],
    to=ANCHORING_ADDRESS,
)
