"""BIP39/BIP32 derivation for wallet import — pinned against reference vectors.

Vectors generated with bip-utils 2.x (independent implementation of the
same specs, itself validated against the trezor BIP39 vectors). The
no-passphrase "abandon … about" address additionally matches what
TronLink/Ledger derive for that phrase at m/44'/195'/0'/0/0.
"""
from __future__ import annotations

import pytest

from app.keygen import (
    address_of,
    from_mnemonic,
    from_private_hex,
    generate,
)

# (mnemonic, passphrase, private key hex at m/44'/195'/0'/0/0, TRON address)
VECTORS = [
    ("abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about",
     "",
     "b5a4cea271ff424d7c31dc12a3e43e401df7a40d7412a15750f3f0b6b5449a28",
     "TUEZSdKsoDHQMeZwihtdoBiN46zxhGWYdH"),
    ("abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about",
     "TREZOR",
     "554d613c6ae7cfe1f7cc0814f48e8eab176ca316fd7d1153fcd7a45b73fee11e",
     "TAyDUYP5rcf56xFwrg8cU1qQwvnWpkeapM"),
    ("legal winner thank year wave sausage worth useful legal winner thank yellow",
     "",
     "abde94314a030ae8860a58db8adde7fc962cca2455db9d2979e480038c49dcbc",
     "TUJ2YbSDGtCqzRz7quPQidRCMC98jDAPXc"),
    ("legal winner thank year wave sausage worth useful legal winner thank yellow",
     "TREZOR",
     "eb4a7b73b297017001e6dea04b3761cf3375c891c6c41f3805c376952d9ce92c",
     "TLKvhyqakrxrN5SYXFpLETSyHvy4QMS84L"),
]


class TestFromMnemonic:
    @pytest.mark.parametrize("mnemonic,passphrase,priv_hex,address", VECTORS)
    def test_reference_vectors(self, mnemonic, passphrase, priv_hex, address):
        priv = from_mnemonic(mnemonic, passphrase)
        assert priv.hex() == priv_hex
        assert address_of(priv) == address

    def test_tolerates_case_and_extra_whitespace(self):
        m = VECTORS[0][0]
        messy = "  " + m.title().replace(" ", "   ") + " \n"
        assert from_mnemonic(messy) == from_mnemonic(m)

    def test_passphrase_changes_the_key(self):
        m = VECTORS[0][0]
        assert from_mnemonic(m, "") != from_mnemonic(m, "x")

    def test_rejects_wrong_word_count(self):
        with pytest.raises(ValueError):
            from_mnemonic("abandon abandon about")


class TestFromPrivateHex:
    def test_parses_and_derives_same_address(self):
        _, _, priv_hex, address = VECTORS[0]
        priv = from_private_hex(priv_hex)
        assert priv.hex() == priv_hex
        assert address_of(priv) == address

    def test_tolerates_0x_upper_and_whitespace(self):
        priv_hex = VECTORS[0][2]
        assert from_private_hex(" 0x" + priv_hex.upper() + "\n") == from_private_hex(priv_hex)

    @pytest.mark.parametrize("bad", [
        "",                     # empty
        "12" * 16,              # too short
        "zz" * 32,              # not hex
        "00" * 32,              # zero — out of range
        "ff" * 32,              # >= the group order
    ])
    def test_rejects_invalid(self, bad):
        with pytest.raises(ValueError):
            from_private_hex(bad)


class TestGenerate:
    def test_valid_and_distinct(self):
        a, b = generate(), generate()
        assert len(a) == 32 and len(b) == 32
        assert a != b
        assert address_of(a).startswith("T")
        # A generated key passes our own parser (range and format).
        assert from_private_hex(a.hex()) == a
