"""
model.py — « Comprendre la communication » : à partir du DBC, construit le modèle
de communication (qui émet quoi, à quel rythme, vers qui, avec quelle protection)
et le rôle de chaque message vis-à-vis du calculateur testé (DUT).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .codec import MessageCodec
from .dbc_parser import Message, Network, parse_dbc, resolve_attr
from .e2e import E2EConfig

ROLE_SIMULATED = "simulated"     # émis par la plateforme (restbus)
ROLE_DUT_TX = "dut_tx"           # émis par le calculateur testé -> surveillé
ROLE_UNUSED = "unused"           # ni émis par un nœud simulé, ni concerné


@dataclass
class MessageSpec:
    msg: Message
    codec: MessageCodec
    e2e: E2EConfig
    role: str
    transmitters: list[str]
    receivers: list[str]
    send_type: str
    cycle_ms: int
    fast_cycle_ms: int
    repetitions: int
    start_delay_ms: int
    is_fd: bool
    brs: bool
    frame_time_us: float = 0.0
    onchange_signals: set = field(default_factory=set)

    @property
    def name(self) -> str:
        return self.msg.name

    @property
    def can_id(self) -> int:
        return self.msg.can_id

    @property
    def extended(self) -> bool:
        return self.msg.is_extended

    @property
    def periodic(self) -> bool:
        return self.cycle_ms > 0

    @property
    def arbitration_key(self) -> tuple:
        """Ordre de priorité CAN : ID de base 11 bits, puis standard avant étendu."""
        if self.extended:
            return (self.can_id >> 18, 1, self.can_id & 0x3FFFF)
        return (self.can_id, 0, 0)

    def to_dict(self) -> dict:
        return {
            "name": self.name, "id": self.can_id, "id_hex": f"0x{self.can_id:X}",
            "extended": self.extended, "dlc": self.msg.dlc, "can_fd": self.is_fd, "brs": self.brs,
            "role": self.role, "transmitters": self.transmitters, "receivers": self.receivers,
            "send_type": self.send_type, "cycle_ms": self.cycle_ms, "fast_cycle_ms": self.fast_cycle_ms,
            "repetitions": self.repetitions, "start_delay_ms": self.start_delay_ms,
            "e2e": {"crc": self.e2e.crc_signal.name if self.e2e.crc_signal else None,
                    "counter": self.e2e.counter_signal.name if self.e2e.counter_signal else None},
            "frame_time_us": round(self.frame_time_us, 1),
            "signals": [s.name for s in self.msg.signals],
        }


def frame_time_us(dlc: int, extended: bool, fd: bool, brs: bool, nominal: int, data_rate: int) -> float:
    if not fd:
        return ((67 if extended else 47) + 8 * dlc) / nominal * 1e6
    arb = 36 if extended else 17
    crc = 21 if dlc > 16 else 17
    data = 1 + 4 + 8 * dlc + 4 + crc + math.ceil((crc + 4) / 4)
    if brs:
        return (arb + 13) / nominal * 1e6 + data / data_rate * 1e6
    return (arb + data + 13) / nominal * 1e6


class CommunicationModel:
    def __init__(self, net: Network, dut: list[str] | None = None, simulate: list[str] | None = None):
        self.net = net
        self.nodes = list(net.nodes)
        self.dut = [d for d in (dut or [])]
        unknown = [n for n in self.dut + (simulate or []) if n not in self.nodes]
        if unknown:
            raise ValueError(f"Nœud(s) inconnu(s) : {unknown}. Nœuds du DBC : {self.nodes}")
        self.simulated_nodes = simulate or [n for n in self.nodes if n not in self.dut]
        self.nominal = int(net.attributes.get("Baudrate") or 500000)
        self.data_rate = int(net.attributes.get("BaudrateCANFD") or self.nominal)
        self.bus_type = str(net.attributes.get("BusType", "CAN"))
        self.messages: dict[int, MessageSpec] = {}
        self.by_name: dict[str, MessageSpec] = {}
        for m in net.messages.values():
            spec = self._build(m)
            self.messages[m.can_id] = spec
            self.by_name[m.name] = spec

    @classmethod
    def from_dbc(cls, path: str, dut=None, simulate=None) -> "CommunicationModel":
        net = parse_dbc(path)
        if isinstance(net.attributes.get("DBName"), str) and net.attributes["DBName"]:
            net.name = net.attributes["DBName"]
        return cls(net, dut, simulate)

    def _build(self, m: Message) -> MessageSpec:
        R = lambda name: resolve_attr(self.net, "BO_", name, m.attributes)  # noqa: E731
        tx = [m.transmitter] + m.extra_transmitters
        rx = sorted({r for s in m.signals for r in s.receivers if r != "Vector__XXX"})
        if set(tx) & set(self.simulated_nodes):
            role = ROLE_SIMULATED
        elif set(tx) & set(self.dut):
            role = ROLE_DUT_TX
        else:
            role = ROLE_UNUSED
        ff = str(R("VFrameFormat") or "")
        fd = "FD" in ff.upper() or m.dlc > 8
        brs = fd and str(R("CANFD_BRS")) in ("1", "Yes")
        spec = MessageSpec(
            msg=m, codec=MessageCodec(m, self.net), e2e=E2EConfig(m, self.net), role=role,
            transmitters=tx, receivers=rx, send_type=str(R("GenMsgSendType") or "Cyclic"),
            cycle_ms=int(R("GenMsgCycleTime") or 0), fast_cycle_ms=int(R("GenMsgCycleTimeFast") or 0),
            repetitions=int(R("GenMsgNrOfRepetition") or 0), start_delay_ms=int(R("GenMsgStartDelayTime") or 0),
            is_fd=fd, brs=brs,
        )
        spec.frame_time_us = frame_time_us(m.dlc, m.is_extended, fd, brs, self.nominal, self.data_rate)
        for s in m.signals:
            st = str(resolve_attr(self.net, "SG_", "GenSigSendType", s.attributes) or "")
            if st.startswith(("OnChange", "OnWrite")):
                spec.onchange_signals.add(s.name)
        return spec

    # ---------- résolution des noms utilisés dans les scénarios ----------
    def resolve_signal(self, ref: str) -> tuple[MessageSpec, str]:
        """'Message.Signal' ou 'Signal' (si unique) -> (spec, nom du signal)."""
        if "." in ref:
            mname, sname = ref.split(".", 1)
            spec = self.by_name.get(mname)
            if not spec or sname not in spec.codec.signals:
                raise KeyError(f"Signal introuvable : {ref}{self._suggest(ref)}")
            return spec, sname
        hits = [(sp, ref) for sp in self.by_name.values() if ref in sp.codec.signals]
        if not hits:
            raise KeyError(f"Signal introuvable : {ref}{self._suggest(ref)}")
        if len(hits) > 1:
            raise KeyError(f"Signal ambigu : {ref} (dans {[h[0].name for h in hits]}) — utiliser Message.Signal")
        return hits[0]

    def resolve_message(self, ref: str) -> MessageSpec:
        if ref in self.by_name:
            return self.by_name[ref]
        try:
            return self.messages[int(str(ref), 0)]
        except (ValueError, KeyError):
            raise KeyError(f"Message introuvable : {ref}{self._suggest(ref)}") from None

    def _suggest(self, ref: str) -> str:
        import difflib
        pool = list(self.by_name) + [f"{m}.{s}" for m, sp in self.by_name.items() for s in sp.codec.signals]
        close = difflib.get_close_matches(ref, pool, n=3, cutoff=0.6)
        return f" — vouliez-vous dire : {', '.join(close)} ?" if close else ""

    # ---------- résumé lisible pour la plateforme ----------
    def summary(self) -> dict:
        roles = {}
        for sp in self.messages.values():
            roles.setdefault(sp.role, 0)
            roles[sp.role] += 1
        load = {n: 0.0 for n in self.nodes}
        for sp in self.messages.values():
            if sp.periodic:
                for t in sp.transmitters:
                    load[t] = load.get(t, 0) + sp.frame_time_us / (sp.cycle_ms * 1000) * 100
        links = {}
        for sp in self.messages.values():
            for t in sp.transmitters:
                for r in sp.receivers:
                    links[f"{t} -> {r}"] = links.get(f"{t} -> {r}", 0) + 1
        return {
            "network": self.net.name, "bus_type": self.bus_type,
            "baudrate": self.nominal, "baudrate_data": self.data_rate,
            "nodes": self.nodes, "dut": self.dut, "simulated_nodes": self.simulated_nodes,
            "messages_total": len(self.messages), "messages_by_role": roles,
            "signals_total": sum(len(sp.msg.signals) for sp in self.messages.values()),
            "e2e_protected": sum(1 for sp in self.messages.values() if sp.e2e.enabled),
            "theoretical_bus_load_pct": {k: round(v, 2) for k, v in load.items()},
            "links": links,
        }

    def to_dict(self) -> dict:
        return {"summary": self.summary(),
                "messages": [sp.to_dict() for sp in sorted(self.messages.values(), key=lambda s: s.can_id)]}
