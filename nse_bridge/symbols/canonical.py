"""Canonical instrument identifiers + broker-name regex grammar.

A canonical ID names an instrument independently of any broker's
naming quirks, so the server can ask for ``XAU/USD`` without knowing
whether this broker calls it ``XAUUSD``, ``XAUUSDm``, ``XAUUSD.a``,
``mXAUUSD`` or ``GOLD#``. Decisions stay server-side; this module is
only the Bridge-local name translation against the terminal's real
symbol inventory (never an invented symbol).

Scheme (``BASE/QUOTE``)
-----------------------
``<BASE>/<QUOTE>`` — both parts uppercase, slash-separated:
``EUR/USD``, ``XAU/USD``, ``BTC/USD``, ``US30/USD``. ``BASE`` is an
ISO 4217 / asset code or a server-defined root code (``US30``,
``SPX500``). The Bridge does NOT invent a split for an unseparated
code it cannot parse: a 6-letter all-alpha code (``EURUSD``) splits
3+3; anything else without a slash (``US30``, ``SPX500USD``) is
UNPARSEABLE and ``resolve()`` reports ``not_found`` rather than
guessing. Documented metal aliases parse too: ``GOLD`` /
``GOLDUSD`` → ``XAU/USD``, ``SILVER`` / ``SILVERUSD`` → ``XAG/USD``.

Broker-name grammar (ONE regex, no per-broker if-chains)
--------------------------------------------------------
A broker name denotes ``BASE/QUOTE`` iff it matches, case-insensitively::

    ^ PREFIX? CORE SUFFIX? [#.+]* $

* ``PREFIX`` — a broker tag before the core: either separator-delimited
  (``FX_XAUUSD``, ``MT5.XAUUSD`` — 1-4 alphanumerics + ``[._\\-/ ]``;
  a separator declares "this is a tag, not part of the instrument")
  or a single attached letter (``mXAUUSD``).
* ``CORE`` — ``BASE`` + optional separator + ``QUOTE``
  (``XAUUSD``, ``XAU/USD``, ``XAU.USD``); or a documented alias core
  (``GOLD``, ``GOLDUSD``, ``SILVER``); or, for digit-bearing index
  roots only, the bare root (``US30``, ``SPX500`` — brokers list
  indices bare, and a digit root cannot be confused with a currency).
* ``SUFFIX`` — a broker tag after the core: separator-delimited
  (``XAUUSD.pro``, ``XAUUSD-ECN``, ``XAUUSD_i``, ``XAUUSD.r`` — any
  1-5 letter tag, the separator declares it) or attached, where it
  must be a single letter/digit (``XAUUSDm``, ``XAUUSDc``, ``XAUUSDz``)
  or a known account-type token (:data:`BROKER_SUFFIX_TOKENS`:
  ``XAUUSDPRO``, ``EURUSDmicro``). An attached unknown multi-letter
  tail (``XAUUSDEUR``) is a DIFFERENT instrument, never a suffix —
  that is what stops gold-in-USD matching gold-in-EUR spellings.

The name test is only half the guard: the resolver additionally
requires reported ``currency_base`` / ``currency_profit`` to agree
with ``BASE`` / ``QUOTE`` (alias-aware), and multiple surviving
candidates are ``ambiguous`` — fail closed, never a silent pick.
Exact verbatim broker names win before the grammar runs, and
contract-size metadata (``expected`` / chart-only ``preferred``)
distinguishes standard vs mini variants (``XAUUSD`` 100 oz vs
``XAUUSDm`` 10 oz are never merged).

BRIDGE-LOCAL status (contract dependency D7)
--------------------------------------------
CONTRACT v1 defines NO canonical instrument format and NO
symbol-inventory sync channel. Until it does, server and Bridge
agree on ``BASE/QUOTE`` out of band; this module is the single place
that changes if the contract defines a different format.
"""

from __future__ import annotations

import re
from functools import lru_cache

#: Broker base-name aliases: broker root code -> canonical base code.
#: Explicit table, nothing more — only unambiguous metal names.
BROKER_BASE_ALIASES: dict[str, str] = {
    "GOLD": "XAU",
    "SILVER": "XAG",
}

#: Canonical quote assumed for a bare metal alias (``GOLD`` = XAU/USD).
_ALIAS_DEFAULT_QUOTE = "USD"

#: Major fiat currency codes. A canonical pair of two of these is a
#: major FX instrument whose standard contract size is 100,000 units
#: of the base currency.
MAJOR_FIAT_CURRENCIES: frozenset[str] = frozenset({"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD"})

#: Longest broker suffix accepted after the ``BASE+QUOTE`` core.
MAX_BROKER_SUFFIX_LEN = 5

#: Known attached account-type suffix tokens. An attached tail must be
#: one of these (or a single letter/digit); anything else attached is
#: a different instrument name. Separator-delimited tags need no
#: entry here — the separator itself declares the tag.
BROKER_SUFFIX_TOKENS: frozenset[str] = frozenset(
    {
        "pro",
        "ecn",
        "raw",
        "std",
        "micro",
        "mini",
        "cent",
        "vip",
        "prime",
        "zero",
        "classic",
        "stp",
        "ndd",
        "dma",
        "inst",
        "spot",
        "cash",
        "fx",
        "mt",
    }
)

_SEP = r"[._\-/ ]"


def parse_canonical_id(raw: str | None) -> tuple[str, str] | None:
    """Parse a canonical ID into ``(BASE, QUOTE)``, or ``None``.

    Accepts ``BASE/QUOTE`` (any case, ``-``/``_``/space as separator),
    bare 6-letter all-alpha codes (``EURUSD`` → ``EUR/USD``) and the
    documented metal aliases (``GOLD``/``GOLDUSD`` → ``XAU/USD``,
    ``SILVER``/``SILVERUSD`` → ``XAG/USD``). Returns ``None`` for
    anything whose split cannot be determined without guessing.
    """
    if raw is None:
        return None
    text = str(raw).strip().upper()
    if not text:
        return None
    for sep in ("-", "_", " "):
        text = text.replace(sep, "/")
    parts = [p for p in text.split("/") if p]
    if len(parts) == 2 and all(p.isalnum() for p in parts):
        base = BROKER_BASE_ALIASES.get(parts[0], parts[0])
        return (base, parts[1])
    if len(parts) == 1:
        code = parts[0]
        if code in BROKER_BASE_ALIASES:
            return (BROKER_BASE_ALIASES[code], _ALIAS_DEFAULT_QUOTE)
        for alias, canonical in BROKER_BASE_ALIASES.items():
            if code == f"{alias}{_ALIAS_DEFAULT_QUOTE}":
                return (canonical, _ALIAS_DEFAULT_QUOTE)
        if len(code) == 6 and code.isalpha():
            return (code[:3], code[3:])
    return None


def normalize_canonical_id(raw: str | None) -> str | None:
    """Canonical ``BASE/QUOTE`` form of ``raw``, or ``None`` if unparseable."""
    parsed = parse_canonical_id(raw)
    if parsed is None:
        return None
    return f"{parsed[0]}/{parsed[1]}"


def normalize_broker_name(name: str) -> str:
    """Broker symbol name reduced to uppercase alphanumerics only."""
    return "".join(ch for ch in str(name).upper() if ch.isalnum())


def canonical_base_for_broker_base(broker_base: str) -> str:
    """Canonical base code for a broker's root code (alias-aware)."""
    return BROKER_BASE_ALIASES.get(str(broker_base).upper(), str(broker_base).upper())


def broker_cores_for(base: str, quote: str) -> list[str]:
    """Broker-name cores that can denote canonical ``BASE/QUOTE``.

    Primary ``BASE+QUOTE`` first, then documented alias cores
    (``GOLD``, ``GOLDUSD``), then the bare root for digit-bearing
    index bases (``US30``). Diagnostic/legacy view of the grammar's
    CORE alternatives.
    """
    cores = [f"{base}{quote}"]
    for alias, canonical in BROKER_BASE_ALIASES.items():
        if canonical == base:
            for alias_core in (alias, f"{alias}{quote}"):
                if alias_core not in cores:
                    cores.append(alias_core)
    if any(ch.isdigit() for ch in base) and base not in cores:
        cores.append(base)
    return cores


def is_broker_suffix(tail: str) -> bool:
    """True when an ATTACHED ``tail`` is a broker suffix, not an instrument.

    Single letter/digit, or a known account-type token
    (:data:`BROKER_SUFFIX_TOKENS`), optionally followed by one digit.
    """
    text = str(tail).lower()
    if len(text) == 1 and text.isalnum():
        return True
    if text[-1:].isdigit():
        text = text[:-1]
    return text in BROKER_SUFFIX_TOKENS


@lru_cache(maxsize=512)
def _broker_name_pattern(base: str, quote: str) -> re.Pattern[str]:
    """Compiled grammar for one canonical pair (see module docstring)."""
    core_alts = [rf"{re.escape(base)}{_SEP}?{re.escape(quote)}"]
    for alias, canonical in BROKER_BASE_ALIASES.items():
        if canonical == base:
            core_alts.append(rf"{alias}{_SEP}?{re.escape(quote)}")
            core_alts.append(alias)
    if any(ch.isdigit() for ch in base):
        core_alts.append(re.escape(base))
    # Longest core first so GOLDUSD wins over GOLD, US30USD over US30.
    core_alts.sort(key=len, reverse=True)
    core = "(?:" + "|".join(core_alts) + ")"
    prefix = rf"(?:[A-Za-z0-9]{{1,4}}{_SEP}|[A-Za-z](?=[A-Za-z]))?"
    known = "|".join(sorted(BROKER_SUFFIX_TOKENS, key=len, reverse=True))
    suffix = (
        rf"(?:{_SEP}(?:[A-Za-z]{{1,{MAX_BROKER_SUFFIX_LEN}}}|\d{{1,2}})"
        rf"|(?:{known})\d?|[A-Za-z]|\d)?"
    )
    return re.compile(rf"^{prefix}{core}{suffix}[#.+]*$", re.IGNORECASE)


def broker_name_match_rule(name: str, base: str, quote: str) -> str | None:
    """Grammar rule label when broker ``name`` denotes ``BASE/QUOTE``.

    ``"exact-core"`` for the bare core, ``"affixed-core"`` when a
    prefix/suffix/separator variant matched, ``None`` for no match.
    The label exists for resolution logging — one line naming HOW a
    broker spelling was accepted.
    """
    text = str(name).strip()
    if not _broker_name_pattern(base, quote).match(text):
        return None
    if text.upper() in broker_cores_for(base, quote):
        return "exact-core"
    return "affixed-core"


def broker_name_matches(name: str, base: str, quote: str) -> bool:
    """Name-only test: does broker symbol ``name`` denote ``BASE/QUOTE``?

    The regex grammar only — the resolver applies the currency guard
    and ambiguity rules on top, because a similar name with different
    currencies (or a second surviving candidate) must fail closed.
    """
    return broker_name_match_rule(name, base, quote) is not None


def canonical_preferred_contract_size(raw: str | None) -> float | None:
    """Standard contract size for a known canonical instrument, or ``None``.

    A *preference* basis for chart-data disambiguation only — never a
    hard requirement and never an order-path guess. Known standards:
    ``XAU/USD`` = 100 oz, major-FX pairs = 100,000. Anything else returns ``None`` — no preference is
    invented for instruments this table does not state.
    """
    parsed = parse_canonical_id(raw)
    if parsed is None:
        return None
    base, quote = parsed
    if quote == "USD" and base == "XAU":
        return 100.0
    if base in MAJOR_FIAT_CURRENCIES and quote in MAJOR_FIAT_CURRENCIES:
        return 100_000.0
    return None
