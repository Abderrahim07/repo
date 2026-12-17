"""
kmatrix_loader.py — Reconstruit le modèle réseau (mêmes objets que le parseur DBC)
à partir de la KMatrix Excel produite par excel_to_kmatrix.py.

Ainsi la chaîne complète est :  DBC -> Excel -> KMatrix -> Simulation
et la simulation peut partir d'une KMatrix éditée à la main par le testeur
(modifier un cycle, un facteur, une valeur initiale… puis relancer).
"""
from __future__ import annotations

import re
from collections import OrderedDict

from openpyxl import load_workbook

from .dbc_parser import Message, Network, Node, Signal

_MSG_FIELDS = ("Message Name", "Message ID (hex)", "Signal Name", "Start Bit", "Length [bit]", "Factor", "Offset")


def _num(v, default=0):
    if v is None or v == "":
        return default
    if isinstance(v, (int, float)):
        return v
    try:
        s = str(v).strip()
        return int(s, 0) if re.fullmatch(r"[-+]?(0x[0-9a-fA-F]+|\d+)", s) else float(s)
    except ValueError:
        return default


def _parse_value_table(text) -> "OrderedDict[int, str]":
    """'0: Init; 1: Aktiv; 8191: Fehler' -> {0: 'Init', 1: 'Aktiv', 8191: 'Fehler'}"""
    out = OrderedDict()
    if not text:
        return out
    for m in re.finditer(r"(-?\d+)\s*:\s*(.*?)(?=;\s*-?\d+\s*:|$)", str(text), re.S):
        out[int(m.group(1))] = m.group(2).strip()
    return out


def _bitrate(text, default):
    digits = re.sub(r"[^\d]", "", str(text or ""))
    return int(digits) if digits else default


def load_kmatrix(path: str) -> Network:
    wb = load_workbook(path, read_only=True, data_only=True)
    if "KMatrix" not in wb.sheetnames:
        raise ValueError(f"{path} : feuille 'KMatrix' absente (fichier produit par excel_to_kmatrix.py ?)")

    cover = {}
    if "Cover" in wb.sheetnames:
        for row in wb["Cover"].iter_rows(values_only=True):
            vals = [v for v in row if v is not None]
            if len(vals) >= 2:
                cover[str(vals[0])] = vals[1]

    rows = wb["KMatrix"].iter_rows(values_only=True)
    header = [str(h) if h is not None else "" for h in next(rows)]
    missing = [f for f in _MSG_FIELDS if f not in header]
    if missing:
        raise ValueError(f"Colonnes manquantes dans la KMatrix : {missing}")
    idx = {h: i for i, h in enumerate(header)}
    # colonnes nœuds = tout ce qui suit 'Signal Comment' (S / E)
    node_cols = header[idx["Signal Comment"] + 1:] if "Signal Comment" in idx else []

    net = Network(name=str(cover.get("Network") or "KMatrix"), source_file=path)
    net.attributes.update({
        "BusType": cover.get("Bus type", "CAN FD"),
        "Baudrate": _bitrate(cover.get("Baudrate (arbitration)"), 500000),
        "BaudrateCANFD": _bitrate(cover.get("Baudrate (data, CAN FD)"), 2000000),
        "DBName": str(cover.get("Network") or ""),
    })
    for n in node_cols:
        net.nodes[n] = Node(n)

    msgs: dict[str, Message] = {}
    for r in rows:
        if r is None or r[idx["Message Name"]] is None:
            continue
        g = lambda col, d=None: r[idx[col]] if col in idx and r[idx[col]] is not None else d  # noqa: E731
        mname = str(g("Message Name"))
        roles = {n: str(r[idx[n]] or "").strip().upper() for n in node_cols}
        if mname not in msgs:
            cid = int(str(g("Message ID (hex)")), 16)
            ext = str(g("ID Format", "")).startswith("Ext")
            tx = [n for n, v in roles.items() if v == "S"]
            msg = Message(raw_id=(cid | 0x80000000) if ext else cid, name=mname,
                          dlc=int(_num(g("DLC [byte]"), 8)), transmitter=tx[0] if tx else "Vector__XXX",
                          extra_transmitters=tx[1:], comment=str(g("Message Comment", "")))
            msg.attributes.update({
                "VFrameFormat": str(g("Frame Format", "")),
                "CANFD_BRS": "Yes" if str(g("BRS", "")) == "Yes" else "No",
                "GenMsgSendType": str(g("Send Type", "Cyclic")),
                "GenMsgCycleTime": int(_num(g("Cycle Time [ms]"))),
                "GenMsgCycleTimeFast": int(_num(g("Cycle Time Fast [ms]"))),
                "GenMsgNrOfRepetition": int(_num(g("Nr Of Repetition"))),
                "GenMsgDelayTime": int(_num(g("Delay Time [ms]"))),
                "GenMsgStartDelayTime": int(_num(g("Start Delay [ms]"))),
            })
            ids = g("E2E Data IDs")
            if ids:
                ids = str(ids)
                if "," in ids:
                    msg.attributes["GenMsgPDUConstants"] = ids
                else:
                    msg.attributes["GenMsgChkConstant"] = int(_num(ids))
            msgs[mname] = msg
            net.messages[msg.raw_id] = msg
        msg = msgs[mname]
        if g("Signal Name") is None:
            continue
        mux = str(g("Multiplex", "") or "").split("[")[0].strip()
        mux = "M" if mux.lower().startswith("(switch") else mux
        sig = Signal(
            name=str(g("Signal Name")), start_bit=int(_num(g("Start Bit"))), length=int(_num(g("Length [bit]"))),
            byte_order="Motorola" if str(g("Byte Order", "Intel")).startswith("Moto") else "Intel",
            is_signed=str(g("Signed", "Unsigned")).lower().startswith("signed"),
            factor=_num(g("Factor"), 1), offset=_num(g("Offset"), 0),
            minimum=_num(g("Min (phys)"), 0), maximum=_num(g("Max (phys)"), 0),
            unit=str(g("Unit", "") or ""), receivers=[n for n, v in roles.items() if v == "E"],
            mux=mux, value_type=str(g("Value Type", "Integer") or "Integer"),
            comment=str(g("Signal Comment", "") or ""), values=_parse_value_table(g("Value Table")),
        )
        ft = str(g("Function Type", "") or "")
        if sig.name == g("E2E CRC Signal"):
            ft = ft if ft.upper().startswith("CRC") else "CRC-8"
        if sig.name == g("E2E Counter Signal"):
            ft = "MsgCounter"
        sig.attributes.update({"GenSigFuncType": ft, "GenSigSendType": str(g("Signal Send Type", "") or "")})
        init = g("Initial Value (raw)")
        if isinstance(init, (int, float)):
            sig.attributes["GenSigStartValue"] = int(init)
        msg.signals.append(sig)
    wb.close()
    return net
