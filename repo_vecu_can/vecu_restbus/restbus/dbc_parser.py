#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dbc_parser.py (= dbc_to_excel.py) — Convertit un ou plusieurs fichiers de transmission CAN (format DBC,
quelle que soit l'extension : .dbc, .txt…) en un classeur Excel structuré.

Feuilles générées :
  Info            : fichiers sources, statistiques, date de génération
  Networks        : un réseau par fichier + attributs réseau (BusType, Baudrate, NM…)
  Nodes           : calculateurs (ECU) + attributs + nb de messages émis / reçus
  Messages        : trames (ID, format, DLC, émetteur, récepteurs, cycle, type d'envoi…) + attributs
  Signals         : signaux (position, longueur, byte order, facteur, offset, min/max, unité,
                    récepteurs, multiplexage, valeur init, CRC/BZ, commentaire…) + attributs
  ValueTables     : tables de valeurs (une ligne par couple valeur brute -> texte)
  AttributeDefs   : définitions des attributs (type, min, max, enum, valeur par défaut)

Ce classeur sert d'entrée au second script (génération de la KMatrix) : les noms de
colonnes de base sont stables (voir COLS_* ci-dessous).

Usage :
  python dbc_to_excel.py CAN_transmission.txt -o can_database.xlsx
  python dbc_to_excel.py dossier_dbc/ autre.dbc -o reseaux.xlsx
  python dbc_to_excel.py fichier.dbc --network-name "ADAS_CANFD"

Dépendance : openpyxl  (pip install openpyxl)
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import re
import sys
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from typing import Any

try:
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
except ImportError:  # pragma: no cover — openpyxl n'est requis que pour l'export Excel
    Workbook = None
    Alignment = Border = Font = PatternFill = Side = (lambda *a, **k: None)
    get_column_letter = None
    import re as _re
    ILLEGAL_CHARACTERS_RE = _re.compile(r"[\000-\010]|[\013-\014]|[\016-\037]")


# --------------------------------------------------------------------------- #
#  Modèle de données
# --------------------------------------------------------------------------- #
@dataclass
class AttrDef:
    obj_type: str            # "" (réseau), BU_, BO_, SG_, EV_, BU_SG_REL_ ...
    name: str
    value_type: str          # INT, HEX, FLOAT, STRING, ENUM
    minimum: Any = None
    maximum: Any = None
    enum_values: list[str] = field(default_factory=list)
    default: Any = None


@dataclass
class Signal:
    name: str
    start_bit: int
    length: int
    byte_order: str          # "Intel" | "Motorola"
    is_signed: bool
    factor: float
    offset: float
    minimum: float
    maximum: float
    unit: str
    receivers: list[str]
    mux: str = ""            # "", "M", "m0", "m1M" ...
    value_type: str = "Integer"  # Integer | IEEE Float | IEEE Double
    comment: str = ""
    values: "OrderedDict[int, str]" = field(default_factory=OrderedDict)
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass
class Message:
    raw_id: int              # ID tel qu'écrit dans le DBC (bit 31 = étendu)
    name: str
    dlc: int
    transmitter: str
    signals: list[Signal] = field(default_factory=list)
    extra_transmitters: list[str] = field(default_factory=list)
    comment: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def is_extended(self) -> bool:
        return bool(self.raw_id & 0x80000000) or (self.raw_id & 0x1FFFFFFF) > 0x7FF

    @property
    def can_id(self) -> int:
        return self.raw_id & 0x1FFFFFFF


@dataclass
class Node:
    name: str
    comment: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass
class Network:
    name: str
    source_file: str
    version: str = ""
    comment: str = ""
    nodes: "OrderedDict[str, Node]" = field(default_factory=OrderedDict)
    messages: "OrderedDict[int, Message]" = field(default_factory=OrderedDict)
    attr_defs: "OrderedDict[tuple[str, str], AttrDef]" = field(default_factory=OrderedDict)
    attributes: dict[str, Any] = field(default_factory=dict)
    value_tables: "OrderedDict[str, OrderedDict[int, str]]" = field(default_factory=OrderedDict)
    env_vars: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
#  Parseur DBC
# --------------------------------------------------------------------------- #
_TOKEN_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|([^\s;,"]+)', re.S)
_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"

_BO_RE = re.compile(r"^BO_\s+(\d+)\s+(\w+)\s*:\s*(\d+)\s+(\S+)")
_SG_RE = re.compile(
    rf"^SG_\s+(\w+)\s*(M|m\d+M?)?\s*:\s*(\d+)\|(\d+)@([01])([+-])\s*"
    rf"\(\s*({_NUM})\s*,\s*({_NUM})\s*\)\s*\[\s*({_NUM})\s*\|\s*({_NUM})\s*\]\s*"
    rf'"((?:[^"\\]|\\.)*)"\s*(.*)$'
)

# Instructions terminées par ';' (pouvant tenir sur plusieurs lignes)
_MULTI = {
    "VAL_TABLE_", "BO_TX_BU_", "EV_", "ENVVAR_DATA_", "SGTYPE_", "CM_", "BA_DEF_", "BA_DEF_DEF_",
    "BA_", "VAL_", "SIG_VALTYPE_", "SIG_GROUP_", "SG_MUL_VAL_", "BA_DEF_REL_", "BA_REL_",
    "BA_DEF_DEF_REL_", "BA_DEF_SGTYPE_", "BA_SGTYPE_", "SIG_TYPE_REF_", "SGTYPE_VAL_",
    "CAT_DEF_", "CAT_", "FILTER", "BU_SG_REL_", "BU_EV_REL_", "BU_BO_REL_",
}


def _read_text(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text.startswith("﻿"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _split_statements(text: str) -> list[str]:
    """Découpe le texte en instructions. Les instructions terminées par ';' peuvent
    s'étendre sur plusieurs lignes (commentaires multi-lignes) ; BO_/SG_/BU_ tiennent
    sur une ligne."""
    stmts: list[str] = []
    buf: list[str] = []
    in_quote = False
    multi = False
    in_ns = False
    for line in text.split("\n"):
        if not buf:
            s = line.strip()
            if not s or s.startswith("//"):
                continue
            # Bloc "NS_ :" : liste indentée de mots-clés à ignorer
            if in_ns and line[:1] in (" ", "\t"):
                continue
            in_ns = False
            first = s.split(None, 1)[0].rstrip(":")
            if first == "NS_":
                in_ns = True
                continue
            # Instructions mono-ligne (BO_, SG_, BU_, VERSION, BS_ …)
            if first not in _MULTI:
                stmts.append(s)
                continue
            multi = True
        buf.append(line)
        # suivi des guillemets pour trouver le ';' de fin
        i = 0
        while i < len(line):
            c = line[i]
            if c == "\\" and in_quote:
                i += 2
                continue
            if c == '"':
                in_quote = not in_quote
            i += 1
        if multi and not in_quote and line.rstrip().endswith(";"):
            stmts.append("\n".join(buf).strip())
            buf, multi = [], False
    if buf:
        stmts.append("\n".join(buf).strip())
    return stmts


def _tokens(s: str) -> list[tuple[str, bool]]:
    """Retourne une liste (valeur, est_chaine_entre_guillemets)."""
    out = []
    for m in _TOKEN_RE.finditer(s):
        if m.group(1) is not None:
            out.append((m.group(1).replace('\\"', '"'), True))
        else:
            out.append((m.group(2), False))
    return out


def _num(v: str) -> Any:
    try:
        if re.fullmatch(r"[-+]?\d+", v):
            return int(v)
        return float(v)
    except (TypeError, ValueError):
        return v


def parse_dbc(path: str, network_name: str | None = None) -> Network:
    text = _read_text(path)
    net = Network(name=network_name or os.path.splitext(os.path.basename(path))[0],
                  source_file=os.path.abspath(path))
    current: Message | None = None
    sig_index: dict[tuple[int, str], Signal] = {}

    for st in _split_statements(text):
        head = st.split(None, 1)[0]
        key = head.rstrip(":")

        # ---------------- VERSION ----------------
        if key == "VERSION":
            t = _tokens(st)
            net.version = t[1][0] if len(t) > 1 else ""
            current = None

        # ---------------- BU_ : nœuds ----------------
        elif key == "BU_":
            for n in st.split(":", 1)[1].split():
                net.nodes.setdefault(n, Node(n))
            current = None

        # ---------------- BO_ : message ----------------
        elif key == "BO_" and not st.startswith("BO_TX_BU_"):
            m = _BO_RE.match(st)
            if not m:
                net.warnings.append(f"BO_ illisible : {st[:80]}")
                current = None
                continue
            rid, name, dlc, tx = int(m.group(1)), m.group(2), int(m.group(3)), m.group(4)
            current = Message(rid, name, dlc, tx)
            if rid in net.messages:
                net.warnings.append(f"ID dupliqué {rid} ({name})")
            net.messages[rid] = current
            if tx != "Vector__XXX":
                net.nodes.setdefault(tx, Node(tx))

        # ---------------- SG_ : signal ----------------
        elif key == "SG_":
            if current is None:
                net.warnings.append(f"SG_ hors message : {st[:80]}")
                continue
            m = _SG_RE.match(st)
            if not m:
                net.warnings.append(f"SG_ illisible dans {current.name} : {st[:80]}")
                continue
            rx = [r for r in re.split(r"[\s,]+", m.group(12).strip()) if r]
            sig = Signal(
                name=m.group(1), mux=m.group(2) or "",
                start_bit=int(m.group(3)), length=int(m.group(4)),
                byte_order="Intel" if m.group(5) == "1" else "Motorola",
                is_signed=m.group(6) == "-",
                factor=_num(m.group(7)), offset=_num(m.group(8)),
                minimum=_num(m.group(9)), maximum=_num(m.group(10)),
                unit=m.group(11), receivers=rx,
            )
            current.signals.append(sig)
            sig_index[(current.raw_id, sig.name)] = sig
            for r in rx:
                if r != "Vector__XXX":
                    net.nodes.setdefault(r, Node(r))

        # ---------------- CM_ : commentaires ----------------
        elif key == "CM_":
            current = None
            t = _tokens(st[3:].rstrip().rstrip(";"))
            if not t:
                continue
            if t[0][1]:                       # commentaire réseau
                net.comment = t[0][0]
            elif t[0][0] == "BU_" and len(t) >= 3:
                net.nodes.setdefault(t[1][0], Node(t[1][0])).comment = t[2][0]
            elif t[0][0] == "BO_" and len(t) >= 3:
                msg = net.messages.get(int(t[1][0]))
                if msg:
                    msg.comment = t[2][0]
            elif t[0][0] == "SG_" and len(t) >= 4:
                sig = sig_index.get((int(t[1][0]), t[2][0]))
                if sig:
                    sig.comment = t[3][0]

        # ---------------- BA_DEF_ / BA_DEF_REL_ : définitions ----------------
        elif key in ("BA_DEF_", "BA_DEF_REL_"):
            current = None
            body = st[len(key):].strip().rstrip(";")
            t = _tokens(body)
            obj = ""
            if t and not t[0][1]:
                obj = t.pop(0)[0]
            if not t:
                continue
            name = t[0][0]
            vtype = t[1][0].upper() if len(t) > 1 else "STRING"
            ad = AttrDef(obj, name, vtype)
            rest = [x[0] for x in t[2:]]
            if vtype == "ENUM":
                ad.enum_values = [x[0] for x in t[2:] if x[1]]
            elif len(rest) >= 2:
                ad.minimum, ad.maximum = _num(rest[0]), _num(rest[1])
            net.attr_defs[(obj, name)] = ad

        # ---------------- BA_DEF_DEF_ : valeurs par défaut ----------------
        elif key in ("BA_DEF_DEF_", "BA_DEF_DEF_REL_"):
            current = None
            t = _tokens(st[len(key):].strip().rstrip(";"))
            if len(t) >= 2:
                for (obj, nm), ad in net.attr_defs.items():
                    if nm == t[0][0]:
                        ad.default = t[1][0] if t[1][1] else _num(t[1][0])

        # ---------------- BA_ : valeurs d'attributs ----------------
        elif key == "BA_":
            current = None
            t = _tokens(st[3:].strip().rstrip(";"))
            if len(t) < 2:
                continue
            name = t[0][0]
            obj = t[1][0] if not t[1][1] else ""
            try:
                if obj == "BU_":
                    net.nodes.setdefault(t[2][0], Node(t[2][0])).attributes[name] = _raw(t[3])
                elif obj == "BO_":
                    msg = net.messages.get(int(t[2][0]))
                    if msg:
                        msg.attributes[name] = _raw(t[3])
                elif obj == "SG_":
                    sig = sig_index.get((int(t[2][0]), t[3][0]))
                    if sig:
                        sig.attributes[name] = _raw(t[4])
                elif obj == "EV_":
                    pass
                else:
                    net.attributes[name] = _raw(t[1])
            except (IndexError, ValueError):
                net.warnings.append(f"BA_ illisible : {st[:80]}")

        # ---------------- VAL_TABLE_ ----------------
        elif key == "VAL_TABLE_":
            current = None
            t = _tokens(st[len(key):].strip().rstrip(";"))
            vt = OrderedDict()
            for i in range(1, len(t) - 1, 2):
                vt[_num(t[i][0])] = t[i + 1][0]
            net.value_tables[t[0][0]] = vt

        # ---------------- VAL_ ----------------
        elif key == "VAL_":
            current = None
            t = _tokens(st[4:].strip().rstrip(";"))
            if len(t) < 2 or not re.fullmatch(r"\d+", t[0][0]):
                continue  # VAL_ sur variable d'environnement
            sig = sig_index.get((int(t[0][0]), t[1][0]))
            if not sig:
                continue
            rest = t[2:]
            if len(rest) == 1 and not rest[0][1] and rest[0][0] in net.value_tables:
                sig.values = OrderedDict(net.value_tables[rest[0][0]])
            else:
                for i in range(0, len(rest) - 1, 2):
                    sig.values[_num(rest[i][0])] = rest[i + 1][0]

        # ---------------- SIG_VALTYPE_ ----------------
        elif key == "SIG_VALTYPE_":
            current = None
            m = re.match(r"SIG_VALTYPE_\s+(\d+)\s+(\w+)\s*:?\s*(\d)", st)
            if m:
                sig = sig_index.get((int(m.group(1)), m.group(2)))
                if sig:
                    sig.value_type = {"0": "Integer", "1": "IEEE Float", "2": "IEEE Double"}[m.group(3)]

        # ---------------- BO_TX_BU_ ----------------
        elif key == "BO_TX_BU_":
            current = None
            m = re.match(r"BO_TX_BU_\s+(\d+)\s*:\s*(.*?);?$", st, re.S)
            if m and int(m.group(1)) in net.messages:
                net.messages[int(m.group(1))].extra_transmitters = [
                    x for x in re.split(r"[\s,]+", m.group(2)) if x]

        # ---------------- SG_MUL_VAL_ (multiplexage étendu) ----------------
        elif key == "SG_MUL_VAL_":
            current = None
            m = re.match(r"SG_MUL_VAL_\s+(\d+)\s+(\w+)\s+(\w+)\s+(.*?);?$", st, re.S)
            if m:
                sig = sig_index.get((int(m.group(1)), m.group(2)))
                if sig:
                    sig.attributes["_MuxSwitch"] = m.group(3)
                    sig.attributes["_MuxRanges"] = m.group(4).strip()

        # ---------------- EV_ (variables d'environnement) ----------------
        elif key == "EV_":
            current = None
            t = _tokens(st[3:].strip().rstrip(";"))
            if t:
                net.env_vars.append({"name": t[0][0].rstrip(":"), "raw": st})

        else:
            # NS_, BS_, CAT_, FILTER, SGTYPE_ ... : ignorés, mais un BO_ se termine
            if key not in ("NS_", "BS_"):
                current = None

    net.messages = OrderedDict(sorted(net.messages.items(), key=lambda kv: kv[1].can_id))
    return net


def _raw(tok: tuple[str, bool]) -> Any:
    v, quoted = tok
    return v if quoted else _num(v)


# --------------------------------------------------------------------------- #
#  Résolution des attributs (défauts + énumérations)
# --------------------------------------------------------------------------- #
def resolve_attr(net: Network, obj: str, name: str, values: dict) -> Any:
    ad = net.attr_defs.get((obj, name))
    val = values.get(name, ad.default if ad else None)
    if ad and ad.value_type == "ENUM" and val is not None and ad.enum_values:
        if isinstance(val, int) and 0 <= val < len(ad.enum_values):
            return ad.enum_values[val]
        if isinstance(val, str) and re.fullmatch(r"\d+", val) and int(val) < len(ad.enum_values) \
                and val not in ad.enum_values:
            return ad.enum_values[int(val)]
    if ad and ad.value_type == "HEX" and isinstance(val, int):
        return f"0x{val:X}"
    return val


def attr_names(net: Network, obj: str, extra: list[dict]) -> list[str]:
    names = [n for (o, n) in net.attr_defs if o == obj]
    seen = set(names)
    for d in extra:
        for n in d:
            if n not in seen and not n.startswith("_"):
                names.append(n)
                seen.add(n)
    return names


# --------------------------------------------------------------------------- #
#  Construction des lignes Excel
# --------------------------------------------------------------------------- #
COLS_NETWORK = ["Network", "Source File", "Bus Type", "Baudrate [bit/s]", "Baudrate CAN FD [bit/s]",
                "Protocol", "DB Version", "Nodes", "Messages", "Signals", "Comment"]
COLS_NODE = ["Network", "Node", "TX Messages", "RX Messages", "TX Signals", "RX Signals", "Comment"]
COLS_MESSAGE = ["Network", "Message ID (dec)", "Message ID (hex)", "Raw DBC ID", "ID Format",
                "Frame Format", "CAN FD", "BRS", "Message Name", "DLC [byte]", "Transmitter",
                "Receivers", "Send Type", "Cycle Time [ms]", "Cycle Time Fast [ms]",
                "Start Delay [ms]", "Delay Time [ms]", "Nr Of Repetition", "Msg Type",
                "Nb Signals", "Multiplexed", "E2E CRC Signal", "E2E Counter Signal",
                "Payload Used [bit]", "Payload Free [bit]", "Comment"]
COLS_SIGNAL = ["Network", "Message ID (hex)", "Message Name", "Transmitter", "Signal Name",
               "Multiplex", "Start Bit", "Start Byte", "Length [bit]", "Byte Order", "Value Type",
               "Signed", "Factor", "Offset", "Min (phys)", "Max (phys)", "Min (raw)", "Max (raw)",
               "Unit", "Initial Value (raw)", "Initial Value (phys)", "Invalid/Error Value",
               "Inactive Value", "Function Type", "Signal Send Type", "Receivers",
               "Value Table", "Comment"]
COLS_VALUES = ["Network", "Message ID (hex)", "Message Name", "Signal Name", "Raw Value",
               "Raw Value (hex)", "Description"]
COLS_ATTRDEF = ["Network", "Object Type", "Attribute Name", "Value Type", "Minimum", "Maximum",
                "Enum Values", "Default"]

_OBJ_LABEL = {"": "Network", "BU_": "Node", "BO_": "Message", "SG_": "Signal",
              "EV_": "EnvVar", "BU_SG_REL_": "Node-Signal", "BU_BO_REL_": "Node-Message",
              "BU_EV_REL_": "Node-EnvVar"}

# Attributs déjà mappés dans des colonnes dédiées
_MSG_MAPPED = {"GenMsgSendType", "GenMsgCycleTime", "GenMsgCycleTimeFast", "GenMsgStartDelayTime",
               "GenMsgDelayTime", "GenMsgNrOfRepetition", "MsgType", "VFrameFormat", "CANFD_BRS"}
_SIG_MAPPED = {"GenSigStartValue", "Fehlerwert", "GenSigInactiveValue", "GenSigFuncType",
               "GenSigSendType"}


def _hex_id(msg: Message) -> str:
    return f"0x{msg.can_id:08X}" if msg.is_extended else f"0x{msg.can_id:03X}"


def _phys(raw, factor, offset):
    if raw is None or isinstance(raw, str):
        return None
    v = raw * factor + offset
    return round(v, 10)


def _raw_range(sig: Signal) -> tuple[int, int]:
    if sig.is_signed:
        return -(1 << (sig.length - 1)), (1 << (sig.length - 1)) - 1
    return 0, (1 << sig.length) - 1


def _used_bits(msg: Message) -> int:
    used = set()
    for s in msg.signals:
        if s.byte_order == "Intel":
            used.update(range(s.start_bit, s.start_bit + s.length))
        else:  # Motorola : numérotation "sawtooth"
            b = s.start_bit
            for _ in range(s.length):
                used.add(b)
                b = b - 1 if b % 8 else b + 15
    return len([b for b in used if b < msg.dlc * 8])


def build_rows(nets: list[Network]):
    net_rows, node_rows, msg_rows, sig_rows, val_rows, def_rows = [], [], [], [], [], []
    node_attr_cols, msg_attr_cols, sig_attr_cols, net_attr_cols = [], [], [], []

    for net in nets:
        for c in attr_names(net, "", [net.attributes]):
            if c not in net_attr_cols:
                net_attr_cols.append(c)
        for c in attr_names(net, "BU_", [n.attributes for n in net.nodes.values()]):
            if c not in node_attr_cols:
                node_attr_cols.append(c)
        for c in attr_names(net, "BO_", [m.attributes for m in net.messages.values()]):
            if c not in msg_attr_cols and c not in _MSG_MAPPED:
                msg_attr_cols.append(c)
        for c in attr_names(net, "SG_", [s.attributes for m in net.messages.values() for s in m.signals]):
            if c not in sig_attr_cols and c not in _SIG_MAPPED:
                sig_attr_cols.append(c)

    for net in nets:
        R = lambda obj, nm, vals: resolve_attr(net, obj, nm, vals)  # noqa: E731
        n_sig = sum(len(m.signals) for m in net.messages.values())

        # ---- Network
        row = OrderedDict(zip(COLS_NETWORK, [
            net.name, net.source_file, net.attributes.get("BusType", ""),
            net.attributes.get("Baudrate"), net.attributes.get("BaudrateCANFD"),
            net.attributes.get("ProtocolType", net.attributes.get("BusType", "")),
            net.version, len(net.nodes), len(net.messages), n_sig, net.comment]))
        for c in net_attr_cols:
            row[f"attr:{c}"] = R("", c, net.attributes)
        net_rows.append(row)

        # ---- Nodes : statistiques TX/RX
        tx_m, rx_m, tx_s, rx_s = defaultdict(int), defaultdict(set), defaultdict(int), defaultdict(int)
        for msg in net.messages.values():
            for t in [msg.transmitter] + msg.extra_transmitters:
                tx_m[t] += 1
                tx_s[t] += len(msg.signals)
            for s in msg.signals:
                for r in s.receivers:
                    rx_m[r].add(msg.raw_id)
                    rx_s[r] += 1
        for node in net.nodes.values():
            row = OrderedDict(zip(COLS_NODE, [net.name, node.name, tx_m[node.name],
                                              len(rx_m[node.name]), tx_s[node.name],
                                              rx_s[node.name], node.comment]))
            for c in node_attr_cols:
                row[f"attr:{c}"] = R("BU_", c, node.attributes)
            node_rows.append(row)

        # ---- Messages / Signals / Values
        for msg in net.messages.values():
            A = msg.attributes
            ff = R("BO_", "VFrameFormat", A)
            is_fd = (isinstance(ff, str) and "FD" in ff.upper()) or msg.dlc > 8
            brs = R("BO_", "CANFD_BRS", A) if is_fd else None
            receivers = sorted({r for s in msg.signals for r in s.receivers if r != "Vector__XXX"})
            crc = [s.name for s in msg.signals
                   if str(R("SG_", "GenSigFuncType", s.attributes)).upper().startswith("CRC")]
            bz = [s.name for s in msg.signals
                  if "MSGCOUNTER" in str(R("SG_", "GenSigFuncType", s.attributes)).upper()]
            used = _used_bits(msg)
            transmitters = ", ".join([msg.transmitter] + msg.extra_transmitters)
            row = OrderedDict(zip(COLS_MESSAGE, [
                net.name, msg.can_id, _hex_id(msg), msg.raw_id,
                "Extended (29 bit)" if msg.is_extended else "Standard (11 bit)",
                ff if ff is not None else ("CAN FD" if is_fd else "CAN"),
                "Yes" if is_fd else "No",
                ("Yes" if str(brs) in ("1", "Yes") else "No") if is_fd else "",
                msg.name, msg.dlc, transmitters, ", ".join(receivers),
                R("BO_", "GenMsgSendType", A), R("BO_", "GenMsgCycleTime", A),
                R("BO_", "GenMsgCycleTimeFast", A), R("BO_", "GenMsgStartDelayTime", A),
                R("BO_", "GenMsgDelayTime", A), R("BO_", "GenMsgNrOfRepetition", A),
                R("BO_", "MsgType", A), len(msg.signals),
                "Yes" if any(s.mux for s in msg.signals) else "No",
                ", ".join(crc), ", ".join(bz), used, msg.dlc * 8 - used, msg.comment]))
            for c in msg_attr_cols:
                row[f"attr:{c}"] = R("BO_", c, A)
            msg_rows.append(row)

            for s in sorted(msg.signals, key=lambda x: (x.start_bit if x.byte_order == "Intel"
                                                        else x.start_bit, x.name)):
                SA = s.attributes
                rmin, rmax = _raw_range(s)
                init = R("SG_", "GenSigStartValue", SA)
                vt = "; ".join(f"{k}: {v}" for k, v in s.values.items())
                row = OrderedDict(zip(COLS_SIGNAL, [
                    net.name, _hex_id(msg), msg.name, transmitters, s.name,
                    s.mux.replace("M", " (Switch)").strip() if s.mux == "M" else s.mux,
                    s.start_bit, s.start_bit // 8, s.length, s.byte_order, s.value_type,
                    "Signed" if s.is_signed else "Unsigned", s.factor, s.offset,
                    s.minimum, s.maximum, rmin, rmax, s.unit, init,
                    _phys(init, s.factor, s.offset) if isinstance(init, (int, float)) else None,
                    R("SG_", "Fehlerwert", SA), R("SG_", "GenSigInactiveValue", SA),
                    R("SG_", "GenSigFuncType", SA), R("SG_", "GenSigSendType", SA),
                    ", ".join(s.receivers), vt[:32000], s.comment]))
                for c in sig_attr_cols:
                    row[f"attr:{c}"] = R("SG_", c, SA)
                if "_MuxSwitch" in SA:
                    row["Multiplex"] = f"{row['Multiplex']} [{SA['_MuxSwitch']}: {SA['_MuxRanges']}]"
                sig_rows.append(row)

                for raw, desc in s.values.items():
                    val_rows.append(OrderedDict(zip(COLS_VALUES, [
                        net.name, _hex_id(msg), msg.name, s.name, raw,
                        f"0x{raw:X}" if isinstance(raw, int) and raw >= 0 else "", desc])))

        # ---- Attribute definitions
        for (obj, nm), ad in net.attr_defs.items():
            def_rows.append(OrderedDict(zip(COLS_ATTRDEF, [
                net.name, _OBJ_LABEL.get(obj, obj), nm, ad.value_type, ad.minimum, ad.maximum,
                ", ".join(ad.enum_values) if ad.enum_values else "", ad.default])))

    return net_rows, node_rows, msg_rows, sig_rows, val_rows, def_rows


# --------------------------------------------------------------------------- #
#  Écriture Excel
# --------------------------------------------------------------------------- #
FONT = "Arial"
HDR_FILL = PatternFill("solid", start_color="1F3864")
ATTR_FILL = PatternFill("solid", start_color="7F7F7F")
HDR_FONT = Font(name=FONT, bold=True, color="FFFFFF", size=10)
BODY_FONT = Font(name=FONT, size=10)
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(bottom=THIN)


def _clean(v):
    if isinstance(v, str):
        v = ILLEGAL_CHARACTERS_RE.sub("", v)
        if len(v) > 32700:
            v = v[:32700] + "…"
    return v


def write_sheet(wb: Workbook, title: str, rows: list[dict], base_cols: list[str]):
    ws = wb.create_sheet(title)
    cols = list(base_cols)
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    for j, c in enumerate(cols, 1):
        cell = ws.cell(row=1, column=j, value=c.replace("attr:", ""))
        cell.font = HDR_FONT
        cell.fill = ATTR_FILL if c.startswith("attr:") else HDR_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for i, r in enumerate(rows, 2):
        for j, c in enumerate(cols, 1):
            cell = ws.cell(row=i, column=j, value=_clean(r.get(c)))
            cell.font = BODY_FONT
            cell.border = BORDER
    # largeurs
    for j, c in enumerate(cols, 1):
        sample = [len(str(r.get(c, "") or "")) for r in rows[:500]]
        w = max([len(c.replace("attr:", ""))] + sample) if sample else len(c)
        ws.column_dimensions[get_column_letter(j)].width = min(max(10, w + 2), 60)
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "B2" if title != "Info" else None
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(rows) + 1}"
    return ws


def write_workbook(nets: list[Network], out: str):
    net_rows, node_rows, msg_rows, sig_rows, val_rows, def_rows = build_rows(nets)
    wb = Workbook()
    info = wb.active
    info.title = "Info"
    lines = [
        ("CAN Database Export", None),
        ("Generated", _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("Generator", "dbc_to_excel.py"),
        (None, None),
        ("Networks", len(nets)),
        ("Nodes", len(node_rows)),
        ("Messages", len(msg_rows)),
        ("Signals", len(sig_rows)),
        ("Value table entries", len(val_rows)),
        ("Attribute definitions", len(def_rows)),
        (None, None),
        ("Source files", None),
    ] + [(n.name, n.source_file) for n in nets]
    warns = [w for n in nets for w in (f"[{n.name}] {x}" for x in n.warnings)]
    if warns:
        lines += [(None, None), ("Parser warnings", len(warns))] + [(None, w) for w in warns[:200]]
    lines += [(None, None), ("Legend", None),
              ("Colonnes bleues", "champs CAN normalisés (utilisés par le script KMatrix)"),
              ("Colonnes grises", "attributs bruts du DBC (valeur résolue : défaut + énumération)")]
    for i, (a, b) in enumerate(lines, 1):
        ca, cb = info.cell(row=i, column=1, value=a), info.cell(row=i, column=2, value=_clean(b))
        ca.font = Font(name=FONT, bold=True, size=14 if i == 1 else 10)
        cb.font = BODY_FONT
    info.column_dimensions["A"].width = 26
    info.column_dimensions["B"].width = 90

    write_sheet(wb, "Networks", net_rows, COLS_NETWORK)
    write_sheet(wb, "Nodes", node_rows, COLS_NODE)
    write_sheet(wb, "Messages", msg_rows, COLS_MESSAGE)
    write_sheet(wb, "Signals", sig_rows, COLS_SIGNAL)
    write_sheet(wb, "ValueTables", val_rows, COLS_VALUES)
    write_sheet(wb, "AttributeDefs", def_rows, COLS_ATTRDEF)
    wb.save(out)
    return len(msg_rows), len(sig_rows)


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def _collect(inputs: list[str]) -> list[str]:
    files = []
    for p in inputs:
        if os.path.isdir(p):
            for f in sorted(os.listdir(p)):
                if f.lower().endswith((".dbc", ".txt")):
                    files.append(os.path.join(p, f))
        elif os.path.isfile(p):
            files.append(p)
        else:
            print(f"[!] introuvable : {p}", file=sys.stderr)
    return files


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fichier(s) de transmission CAN (DBC) -> Excel")
    ap.add_argument("inputs", nargs="+", help="fichier(s) DBC/.txt ou dossier(s)")
    ap.add_argument("-o", "--output", default="can_database.xlsx", help="fichier Excel de sortie")
    ap.add_argument("--network-name", action="append",
                    help="nom du réseau (une fois par fichier, dans l'ordre). Défaut : DBName ou nom du fichier")
    a = ap.parse_args(argv)

    files = _collect(a.inputs)
    if not files:
        sys.exit("Aucun fichier d'entrée.")
    nets = []
    for i, f in enumerate(files):
        name = a.network_name[i] if a.network_name and i < len(a.network_name) else None
        net = parse_dbc(f, name)
        if not name and isinstance(net.attributes.get("DBName"), str) and net.attributes["DBName"]:
            net.name = net.attributes["DBName"]
        n_sig = sum(len(m.signals) for m in net.messages.values())
        print(f"[+] {os.path.basename(f)} -> réseau '{net.name}' : {len(net.nodes)} nœuds, "
              f"{len(net.messages)} messages, {n_sig} signaux, {len(net.warnings)} avertissements")
        nets.append(net)
    m, s = write_workbook(nets, a.output)
    print(f"[OK] {a.output} écrit ({m} messages, {s} signaux)")


if __name__ == "__main__":
    main()
