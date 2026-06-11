"""Chain-address canonicalization shared by every layer.

One rule, one place: EVM (0x-prefixed) addresses are lowercased so EIP-55
checksum and raw forms collapse into a single comparison key; Solana base58
is case-sensitive and returned as-is. Every module that compares, stores or
LIKE-matches an address must go through normalize_address() — a single site
that forgets the EVM lowercase silently drops wallets from holder matching.

Deliberately a leaf module (no imports) so db.py, wallet_aggregator.py,
gmgn_client.py and mcp_tools can all use it without pulling in config/DB.
"""


def normalize_address(addr):
    """Return the canonical form of one CA / wallet address ("" if falsy)."""
    addr = (addr or "").strip()
    if addr.startswith("0x"):
        return addr.lower()
    return addr
