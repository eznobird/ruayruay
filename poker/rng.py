"""Provably-fair shuffling via random.org's signed integer API.

The "no rig" guarantee works like this:

1. For each hand we ask random.org for 52 *signed* random integers.
   random.org returns the random data AND a cryptographic signature over it,
   generated with random.org's private key.
2. We derive the deck order deterministically from those integers using a
   Fisher-Yates shuffle (see `shuffle_from_integers`).  The derivation is pure
   and public, so anyone can reproduce it.
3. We store the full signed response (`random` object + `signature`).  After a
   hand, a player can take that stored blob to
   https://api.random.org/verify (or our /verify page which calls
   verifySignature) and confirm:
       - the signature is valid  -> the numbers really came from random.org and
         were not altered by us, and
       - re-running the deterministic shuffle over those numbers reproduces the
         exact deck order that was dealt.
   The server cannot have chosen the cards, because it could not forge
   random.org's signature.

If no API key is configured (or the API call fails), we fall back to Python's
`secrets` module and clearly flag the shuffle as UNVERIFIED so nobody mistakes
it for a provably-fair one.
"""

from __future__ import annotations

import json
import secrets
import urllib.request

RANDOM_ORG_ENDPOINT = "https://api.random.org/json-rpc/4/invoke"


class ShuffleResult:
    def __init__(self, deck, verified, proof=None, note=""):
        self.deck = deck          # list[int] length 52, the dealt order
        self.verified = verified  # bool: came from signed random.org call
        self.proof = proof        # dict stored for the verification page
        self.note = note          # human-readable source description

    def to_public(self):
        """What we expose to clients about how this hand was shuffled."""
        pub = {"verified": self.verified, "note": self.note}
        if self.proof:
            pub["proof"] = self.proof
        return pub


def shuffle_from_integers(integers: list[int]) -> list[int]:
    """Deterministic Fisher-Yates.

    `integers[i]` selects the swap partner for position i.  This function is the
    public, reproducible core of the fairness proof: given the same integers it
    always returns the same deck.  Modulo bias over 52 positions is negligible
    and, crucially, is not something the server can exploit because it does not
    control the integers.
    """
    if len(integers) < 52:
        raise ValueError("need at least 52 integers to shuffle a deck")
    deck = list(range(52))
    for i in range(51, 0, -1):
        j = integers[51 - i] % (i + 1)
        deck[i], deck[j] = deck[j], deck[i]
    return deck


def _random_org_signed_integers(api_key: str, n: int = 52):
    """Call generateSignedIntegers. Returns (integers, random_obj, signature)."""
    payload = {
        "jsonrpc": "2.0",
        "method": "generateSignedIntegers",
        "params": {
            "apiKey": api_key,
            "n": n,
            "min": 0,
            "max": 1000000000,
            "replacement": True,
            "base": 10,
        },
        "id": 1,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        RANDOM_ORG_ENDPOINT, data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if "error" in body:
        raise RuntimeError(f"random.org error: {body['error']}")
    result = body["result"]
    integers = result["random"]["data"]
    return integers, result["random"], result["signature"]


def verify_signed_response(api_key: str, random_obj: dict, signature: str) -> bool:
    """Ask random.org to verify a stored (random, signature) pair."""
    payload = {
        "jsonrpc": "2.0",
        "method": "verifySignature",
        "params": {"random": random_obj, "signature": signature},
        "id": 1,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        RANDOM_ORG_ENDPOINT, data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if "error" in body:
        raise RuntimeError(f"random.org error: {body['error']}")
    return bool(body["result"].get("authenticity"))


def shuffle_deck(api_key: str | None) -> ShuffleResult:
    """Produce a shuffled deck, provably-fair if an API key is available."""
    if api_key:
        try:
            integers, random_obj, signature = _random_org_signed_integers(api_key)
            deck = shuffle_from_integers(integers)
            proof = {
                "source": "random.org (signed)",
                "random": random_obj,
                "signature": signature,
            }
            return ShuffleResult(
                deck, verified=True, proof=proof, note="random.org signed shuffle"
            )
        except Exception as exc:  # network / quota / key problems -> safe fallback
            note = f"random.org unavailable ({exc}); used local crypto RNG"
            return _local_shuffle(note)
    return _local_shuffle("no API key set; used local crypto RNG")


def _local_shuffle(note: str) -> ShuffleResult:
    # Cryptographically-secure but NOT third-party-verifiable.
    integers = [secrets.randbelow(1000000001) for _ in range(52)]
    deck = shuffle_from_integers(integers)
    return ShuffleResult(deck, verified=False, proof=None, note="UNVERIFIED — " + note)
