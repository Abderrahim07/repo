"""
codec.py — Encodage / décodage des signaux CAN à partir du modèle DBC.

  physique  --(÷facteur, -offset)-->  brut  --(placement des bits)-->  octets
  octets    --(extraction des bits)-->  brut  --(×facteur, +offset)-->  physique

Gère : Intel (little-endian) / Motorola (big-endian), signé / non signé,
IEEE float/double, multiplexage, tables de valeurs (texte <-> brut).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .dbc_parser import Message, Network, Signal, resolve_attr


def bit_positions(sig: Signal) -> list[int]:
    """Positions des bits du signal (numérotation DBC : octet*8 + bit).
    Ordre retourné : du LSB au MSB de la valeur brute."""
    if sig.byte_order == "Intel":
        return list(range(sig.start_bit, sig.start_bit + sig.length))
    bits, b = [], sig.start_bit                     # Motorola : start = MSB
    for _ in range(sig.length):
        bits.append(b)
        b = b - 1 if b % 8 else b + 15
    return bits[::-1]                               # -> LSB d'abord


def raw_limits(sig: Signal) -> tuple[int, int]:
    if sig.is_signed:
        return -(1 << (sig.length - 1)), (1 << (sig.length - 1)) - 1
    return 0, (1 << sig.length) - 1


def mux_value(sig: Signal) -> int | None:
    """'m3' / 'm3M' -> 3 ; 'M' ou '' -> None."""
    if sig.mux and sig.mux.startswith("m"):
        return int(sig.mux[1:].rstrip("M"))
    return None


@dataclass
class SignalCodec:
    sig: Signal
    bits: list[int] = field(init=False)
    rmin: int = field(init=False)
    rmax: int = field(init=False)
    labels_to_raw: dict = field(init=False)

    def __post_init__(self):
        self.bits = bit_positions(self.sig)
        self.rmin, self.rmax = raw_limits(self.sig)
        self.labels_to_raw = {str(v).strip().lower(): k for k, v in self.sig.values.items()}

    # ---------- conversions ----------
    def phys_to_raw(self, value) -> int:
        """Accepte une valeur physique ou un libellé de table de valeurs ('Init', 'Fehler'…)."""
        if isinstance(value, str):
            key = value.strip().lower()
            if key in self.labels_to_raw:
                return int(self.labels_to_raw[key])
            value = float(value)
        s = self.sig
        if s.value_type != "Integer":
            return value  # float : encodé tel quel
        raw = round((value - s.offset) / s.factor) if s.factor else int(value)
        return max(self.rmin, min(self.rmax, int(raw)))

    def raw_to_phys(self, raw):
        s = self.sig
        if s.value_type != "Integer":
            return raw
        v = raw * s.factor + s.offset
        return round(v, 9)

    def label(self, raw) -> str | None:
        return self.sig.values.get(raw)

    # ---------- bits ----------
    def insert(self, payload: int, raw) -> int:
        s = self.sig
        if s.value_type == "IEEE Float":
            raw = struct.unpack("<I", struct.pack("<f", float(raw)))[0]
        elif s.value_type == "IEEE Double":
            raw = struct.unpack("<Q", struct.pack("<d", float(raw)))[0]
        raw = int(raw) & ((1 << s.length) - 1)       # complément à 2 pour les signés
        for i, pos in enumerate(self.bits):
            if (raw >> i) & 1:
                payload |= 1 << pos
            else:
                payload &= ~(1 << pos)
        return payload

    def extract(self, payload: int):
        raw = 0
        for i, pos in enumerate(self.bits):
            raw |= ((payload >> pos) & 1) << i
        s = self.sig
        if s.value_type == "IEEE Float":
            return struct.unpack("<f", struct.pack("<I", raw))[0]
        if s.value_type == "IEEE Double":
            return struct.unpack("<d", struct.pack("<Q", raw))[0]
        if s.is_signed and raw & (1 << (s.length - 1)):
            raw -= 1 << s.length
        return raw


class MessageCodec:
    """Encode/décode un message complet. Les signaux multiplexés ne sont écrits
    que si leur valeur de mux correspond au sélecteur courant."""

    def __init__(self, msg: Message, net: Network):
        self.msg = msg
        self.signals = {s.name: SignalCodec(s) for s in msg.signals}
        self.mux_switch = next((s.name for s in msg.signals if s.mux == "M"), None)
        self.mux_values = sorted({mux_value(s) for s in msg.signals if mux_value(s) is not None})
        self.length = msg.dlc
        self.init_raw = {}
        for s in msg.signals:
            v = resolve_attr(net, "SG_", "GenSigStartValue", s.attributes)
            c = self.signals[s.name]
            self.init_raw[s.name] = max(c.rmin, min(c.rmax, int(v))) if isinstance(v, (int, float)) else 0

    def encode(self, raw_values: dict) -> bytes:
        payload = 0
        mux = raw_values.get(self.mux_switch) if self.mux_switch else None
        for name, c in self.signals.items():
            mv = mux_value(c.sig)
            if mv is not None and mv != mux:
                continue
            payload = c.insert(payload, raw_values.get(name, self.init_raw[name]))
        return payload.to_bytes(self.length, "little")

    def decode(self, data: bytes) -> dict:
        payload = int.from_bytes(bytes(data).ljust(self.length, b"\0")[: self.length], "little")
        out = {}
        mux = self.signals[self.mux_switch].extract(payload) if self.mux_switch else None
        for name, c in self.signals.items():
            mv = mux_value(c.sig)
            if mv is not None and mv != mux:
                continue
            out[name] = c.extract(payload)
        return out
