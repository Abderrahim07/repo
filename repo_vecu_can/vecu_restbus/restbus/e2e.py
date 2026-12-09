"""
e2e.py — Protection de bout en bout (compteur + CRC applicatif).

Profil par défaut "vw" : CRC-8 SAE-J1850 poly 0x2F (AUTOSAR "CRC8H2F"),
init 0xFF, xor 0xFF, calculé sur les octets de données SANS l'octet CRC,
suivi d'un octet "Data ID" dépendant du compteur, lu dans l'attribut DBC
GenMsgPDUConstants (16 valeurs, une par valeur du compteur) ; à défaut,
l'octet faible de GenMsgChkConstant.

⚠ À valider contre des traces réelles ou la spécification E2E du constructeur :
   le profil est isolé ici pour pouvoir être remplacé (register_profile()).
"""
from __future__ import annotations

from typing import Callable

from .dbc_parser import Message, Network, resolve_attr


def crc8_h2f(data: bytes, init: int = 0xFF, xorout: int = 0xFF) -> int:
    crc = init
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x2F) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc ^ xorout


class E2EConfig:
    """Décrit les signaux CRC / compteur d'un message, déduits de GenSigFuncType."""

    def __init__(self, msg: Message, net: Network):
        self.crc_signal = self.counter_signal = None
        for s in msg.signals:
            ft = str(resolve_attr(net, "SG_", "GenSigFuncType", s.attributes) or "")
            if ft.upper().startswith("CRC") and self.crc_signal is None:
                self.crc_signal = s
            elif ft == "MsgCounter" and self.counter_signal is None:
                self.counter_signal = s
        self.data_ids: list[int] = []
        pdu = resolve_attr(net, "BO_", "GenMsgPDUConstants", msg.attributes)
        if isinstance(pdu, str) and pdu.strip():
            try:
                self.data_ids = [int(x, 0) & 0xFF for x in pdu.split(",") if x.strip()]
            except ValueError:
                self.data_ids = []
        chk = resolve_attr(net, "BO_", "GenMsgChkConstant", msg.attributes)
        if isinstance(chk, str):
            chk = int(chk, 0)
        self.chk_constant = int(chk or 0)

    @property
    def enabled(self) -> bool:
        return self.crc_signal is not None

    @property
    def counter_max(self) -> int:
        return (1 << self.counter_signal.length) - 1 if self.counter_signal else 0

    def data_id(self, counter: int) -> int:
        if self.data_ids:
            return self.data_ids[counter % len(self.data_ids)]
        return self.chk_constant & 0xFF


def _vw_profile(cfg: E2EConfig, data: bytearray, counter: int) -> int:
    crc_byte = cfg.crc_signal.start_bit // 8
    body = bytes(data[:crc_byte] + data[crc_byte + 1:])
    return crc8_h2f(body + bytes([cfg.data_id(counter)]))


_PROFILES: dict[str, Callable[[E2EConfig, bytearray, int], int]] = {"vw": _vw_profile}


def register_profile(name: str, fn: Callable[[E2EConfig, bytearray, int], int]):
    """Permet de brancher l'algorithme exact du constructeur."""
    _PROFILES[name] = fn


def compute_crc(profile: str, cfg: E2EConfig, data: bytearray, counter: int) -> int:
    return _PROFILES[profile](cfg, data, counter)
