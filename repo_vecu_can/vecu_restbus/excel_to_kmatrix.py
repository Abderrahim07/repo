#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
excel_to_kmatrix.py — Génère une KMatrix (matrice de communication CAN) à partir du
classeur produit par dbc_to_excel.py.

Feuilles générées :
  Cover           : réseau, bus, débits, statistiques, légende
  KMatrix         : une ligne par signal (champs message + signal) et une colonne par nœud
                    (S = Sender/émetteur, E = Empfänger/récepteur)
  Messages        : une ligne par message + colonnes nœuds S/E + charge bus du message
  CommMatrix      : nœud émetteur × nœud récepteur (nombre de messages / signaux)
  BusLoad         : charge bus par message, par nœud et totale (CAN / CAN FD avec BRS)
  Layout          : cartographie bit à bit de chaque message (octets × bits 7..0)
  Checks          : contrôles de cohérence (chevauchements, dépassement DLC, sans récepteur…)

Usage :
  python excel_to_kmatrix.py can_database.xlsx -o KMatrix.xlsx
  python excel_to_kmatrix.py can_database.xlsx -o KMatrix_KECU.xlsx --node KECU
  python excel_to_kmatrix.py can_database.xlsx --network FASCANFD2 --no-layout

Dépendance : openpyxl
"""

from __future__ import annotations

import argparse
import datetime as _dt
import math
import sys
from collections import OrderedDict, defaultdict

try:
    from openpyxl import Workbook, load_workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.comments import Comment
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
except ImportError:  # pragma: no cover
    sys.exit("openpyxl est requis : pip install openpyxl")


# --------------------------------------------------------------------------- #
#  Lecture du classeur produit par dbc_to_excel.py
# --------------------------------------------------------------------------- #
def read_sheet(wb, name: str) -> list[dict]:
    if name not in wb.sheetnames:
        sys.exit(f"Feuille '{name}' absente : le fichier n'a pas été généré par dbc_to_excel.py ?")
    rows = wb[name].iter_rows(values_only=True)
    header = [str(h) if h is not None else "" for h in next(rows)]
    out = []
    for r in rows:
        if r is None or all(v is None for v in r):
            continue
        out.append(dict(zip(header, r)))
    return out


def load_database(path: str):
    wb = load_workbook(path, read_only=True, data_only=True)
    db = {s: read_sheet(wb, s) for s in ("Networks", "Nodes", "Messages", "Signals")}
    wb.close()
    return db


# --------------------------------------------------------------------------- #
#  Outils
# --------------------------------------------------------------------------- #
def split_list(v) -> list[str]:
    if v is None:
        return []
    return [x.strip() for x in str(v).split(",") if x.strip()]


def to_int(v, default=0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def signal_bits(start: int, length: int, order: str) -> list[int]:
    """Positions de bits (numérotation DBC : octet*8 + bit) occupées par un signal."""
    if order == "Intel":
        return list(range(start, start + length))
    bits, b = [], start           # Motorola : on part du MSB et on « descend »
    for _ in range(length):
        bits.append(b)
        b = b - 1 if b % 8 else b + 15
    return bits


def mux_key(m) -> str | None:
    """'m3' -> '3', 'M'/'(Switch)' -> None (switch présent dans toutes les variantes)."""
    if not m:
        return None
    s = str(m).strip()
    if s.startswith("m"):
        return s[1:].rstrip("M").split()[0]
    return None


def frame_time_us(dlc: int, extended: bool, is_fd: bool, brs: bool,
                  nominal: int, data_rate: int, stuffing: bool) -> float:
    """Durée d'une trame en µs (sans bits de stuffing dynamiques si stuffing=False)."""
    if not is_fd:
        bits = (67 if extended else 47) + 8 * dlc
        if stuffing:  # pire cas : 1 bit tous les 4 sur la zone stuffable
            stuffable = (54 if extended else 34) + 8 * dlc
            bits += (stuffable - 1) // 4
        return bits / nominal * 1e6
    arb = 36 if extended else 17          # SOF..BRS
    tail = 13                             # CRC del, ACK, ACK del, EOF, IFS
    crc = 21 if dlc > 16 else 17
    data = 1 + 4 + 8 * dlc + 4 + crc + math.ceil((crc + 4) / 4)   # ESI DLC DATA SBC CRC + fixed stuff
    if stuffing:
        arb += (arb - 1) // 4
        data += (5 + 8 * dlc) // 4
    if brs:
        return arb / nominal * 1e6 + data / data_rate * 1e6 + tail / nominal * 1e6
    return (arb + data + tail) / nominal * 1e6


def e2e_ids(m: dict) -> str | None:
    """Data ID(s) E2E : GenMsgPDUConstants (1 valeur par valeur du compteur) sinon GenMsgChkConstant."""
    if not m.get("E2E CRC Signal"):
        return None
    pdu = m.get("GenMsgPDUConstants")
    if isinstance(pdu, str) and pdu.strip():
        return pdu.replace(" ", "")
    chk = m.get("GenMsgChkConstant")
    return str(chk) if chk not in (None, "", 0, "0x0") else None


# --------------------------------------------------------------------------- #
#  Styles
# --------------------------------------------------------------------------- #
FONT = "Arial"
F_BODY = Font(name=FONT, size=9)
F_BOLD = Font(name=FONT, size=9, bold=True)
F_HDR = Font(name=FONT, size=9, bold=True, color="FFFFFF")
F_TITLE = Font(name=FONT, size=16, bold=True, color="1F3864")
FILL_MSG_HDR = PatternFill("solid", start_color="1F3864")
FILL_SIG_HDR = PatternFill("solid", start_color="2E75B6")
FILL_NODE_HDR = PatternFill("solid", start_color="7F6000")
FILL_BAND = PatternFill("solid", start_color="DDEBF7")
FILL_S = PatternFill("solid", start_color="C6EFCE")
FILL_E = PatternFill("solid", start_color="FFEB9C")
FILL_WARN = PatternFill("solid", start_color="FFC7CE")
FILL_FREE = PatternFill("solid", start_color="F2F2F2")
THIN = Side(style="thin", color="BFBFBF")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center")
WRAP_HDR = Alignment(horizontal="center", vertical="center", wrap_text=True, text_rotation=0)
ROT_HDR = Alignment(horizontal="center", vertical="bottom", text_rotation=90)
PALETTE = ["BDD7EE", "C6E0B4", "FFE699", "F8CBAD", "D9D2E9", "B4C6E7", "FCE4D6",
           "E2EFDA", "FFF2CC", "DEEBF7", "EDEDED", "D0CECE"]


def clean(v):
    if isinstance(v, str):
        v = ILLEGAL_CHARACTERS_RE.sub("", v)
        return v[:32000]
    return v


def header_row(ws, row: int, cols: list[tuple[str, PatternFill]], rotate_from: int | None = None):
    for j, (name, fill) in enumerate(cols, 1):
        c = ws.cell(row=row, column=j, value=name)
        c.font, c.fill, c.border = F_HDR, fill, BOX
        c.alignment = ROT_HDR if rotate_from and j >= rotate_from else WRAP_HDR


def set_widths(ws, widths: dict[int, float]):
    for j, w in widths.items():
        ws.column_dimensions[get_column_letter(j)].width = w


# --------------------------------------------------------------------------- #
#  Construction
# --------------------------------------------------------------------------- #
class KMatrixBuilder:
    def __init__(self, db: dict, network: str | None, node_filter: list[str] | None,
                 msg_filter: list[str] | None = None):
        nets = [n["Network"] for n in db["Networks"]]
        if network and network not in nets:
            sys.exit(f"Réseau '{network}' introuvable. Disponibles : {', '.join(nets)}")
        self.network = network or nets[0]
        if len(nets) > 1 and not network:
            print(f"[i] plusieurs réseaux trouvés, utilisation de '{self.network}' (--network pour choisir)")
        self.net = next(n for n in db["Networks"] if n["Network"] == self.network)
        self.nodes = [n["Node"] for n in db["Nodes"] if n["Network"] == self.network]
        msgs = [m for m in db["Messages"] if m["Network"] == self.network]
        sigs = [s for s in db["Signals"] if s["Network"] == self.network]

        self.sig_by_msg: dict[str, list[dict]] = defaultdict(list)
        for s in sigs:
            self.sig_by_msg[s["Message Name"]].append(s)
        for lst in self.sig_by_msg.values():
            lst.sort(key=lambda s: (to_int(s["Start Bit"]) if s["Byte Order"] == "Intel"
                                    else min(signal_bits(to_int(s["Start Bit"]), to_int(s["Length [bit]"]), "Motorola")),
                                    str(s["Signal Name"])))

        # rôles S/E par message et par signal
        self.msg_tx: dict[str, list[str]] = {}
        self.msg_rx: dict[str, list[str]] = {}
        for m in msgs:
            name = m["Message Name"]
            self.msg_tx[name] = split_list(m["Transmitter"])
            rx = set()
            for s in self.sig_by_msg[name]:
                rx.update(r for r in split_list(s["Receivers"]) if r != "Vector__XXX")
            self.msg_rx[name] = sorted(rx)

        if node_filter:
            unknown = [n for n in node_filter if n not in self.nodes]
            if unknown:
                sys.exit(f"Nœud(s) inconnu(s) : {unknown}. Disponibles : {self.nodes}")
            msgs = [m for m in msgs if set(node_filter) & (set(self.msg_tx[m["Message Name"]]) |
                                                            set(self.msg_rx[m["Message Name"]]))]
        self.node_filter = node_filter
        if msg_filter:
            known = {m["Message Name"] for m in msgs}
            unknown = [x for x in msg_filter if x not in known]
            if unknown:
                sys.exit(f"Message(s) inconnu(s) : {unknown}")
            msgs = [m for m in msgs if m["Message Name"] in msg_filter]
        self.msgs = sorted(msgs, key=lambda m: (to_int(m["Message ID (dec)"]), m["Message Name"]))

        self.nominal = to_int(self.net.get("Baudrate [bit/s]"), 500000) or 500000
        self.data_rate = to_int(self.net.get("Baudrate CAN FD [bit/s]"), 0) or self.nominal
        self._compute_load()

    # ---------------- charge bus ----------------
    def _compute_load(self):
        self.load = {}
        for m in self.msgs:
            cyc = to_int(m.get("Cycle Time [ms]"))
            ext = str(m.get("ID Format", "")).startswith("Ext")
            fd = m.get("CAN FD") == "Yes"
            brs = m.get("BRS") == "Yes"
            dlc = to_int(m.get("DLC [byte]"))
            t_nom = frame_time_us(dlc, ext, fd, brs, self.nominal, self.data_rate, False)
            t_wc = frame_time_us(dlc, ext, fd, brs, self.nominal, self.data_rate, True)
            periodic = cyc > 0            # tout message ayant un cycle défini
            self.load[m["Message Name"]] = {
                "t_nom": t_nom, "t_wc": t_wc, "cycle": cyc, "periodic": periodic,
                "load_nom": (t_nom / (cyc * 1000) * 100) if periodic else 0.0,
                "load_wc": (t_wc / (cyc * 1000) * 100) if periodic else 0.0,
            }

    def role(self, msg_name: str, node: str, sig: dict | None = None) -> str:
        if node in self.msg_tx.get(msg_name, []):
            return "S"
        if sig is not None:
            return "E" if node in split_list(sig["Receivers"]) else ""
        return "E" if node in self.msg_rx.get(msg_name, []) else ""

    # ---------------- feuilles ----------------
    def sheet_cover(self, wb: Workbook, source: str):
        ws = wb.active
        ws.title = "Cover"
        n_sig = sum(len(self.sig_by_msg[m["Message Name"]]) for m in self.msgs)
        tot_nom = sum(v["load_nom"] for v in self.load.values())
        tot_wc = sum(v["load_wc"] for v in self.load.values())
        rows = [
            ("K-Matrix", None),
            (None, None),
            ("Network", self.network),
            ("Bus type", self.net.get("Bus Type")),
            ("Baudrate (arbitration)", f"{self.nominal:,} bit/s".replace(",", " ")),
            ("Baudrate (data, CAN FD)", f"{self.data_rate:,} bit/s".replace(",", " ")),
            ("Source database", source),
            ("Source DBC", self.net.get("Source File")),
            ("Node filter", ", ".join(self.node_filter) if self.node_filter else "(all nodes)"),
            ("Generated", _dt.datetime.now().strftime("%Y-%m-%d %H:%M")),
            (None, None),
            ("Nodes", len(self.nodes)),
            ("Messages", len(self.msgs)),
            ("Signals", n_sig),
            ("Bus load (nominal, cyclic msgs)", f"{tot_nom:.1f} %"),
            ("Bus load (worst-case stuffing)", f"{tot_wc:.1f} %"),
            (None, None),
            ("Legend", None),
            ("S", "Sender — le nœud émet le message / signal"),
            ("E", "Empfänger — le nœud reçoit le message / signal"),
            ("(vide)", "le nœud n'utilise pas le message / signal"),
            ("Bus load", "Estimation théorique : trame × fréquence. Hors trames événementielles, "
                         "diagnostic et BAP (cycle = 0)."),
        ]
        for i, (a, b) in enumerate(rows, 1):
            ca = ws.cell(row=i, column=2, value=a)
            cb = ws.cell(row=i, column=3, value=clean(b))
            ca.font = F_TITLE if i == 1 else F_BOLD
            cb.font = F_BODY
            if a == "S":
                ca.fill = FILL_S
            if a == "E":
                ca.fill = FILL_E
        ws.column_dimensions["A"].width = 3
        ws.column_dimensions["B"].width = 32
        ws.column_dimensions["C"].width = 90

    def sheet_kmatrix(self, wb: Workbook):
        ws = wb.create_sheet("KMatrix")
        msg_cols = ["Message Name", "Message ID (hex)", "ID Format", "Frame Format", "BRS",
                    "DLC [byte]", "Send Type", "Cycle Time [ms]", "Cycle Time Fast [ms]",
                    "Nr Of Repetition", "Delay Time [ms]", "Start Delay [ms]", "E2E CRC Signal",
                    "E2E Counter Signal", "E2E Data IDs", "Message Comment"]
        sig_cols = ["Signal Name", "Multiplex", "Start Byte", "Start Bit", "Length [bit]",
                    "Byte Order", "Value Type", "Signed", "Factor", "Offset", "Min (phys)",
                    "Max (phys)", "Unit", "Min (raw)", "Max (raw)", "Initial Value (raw)",
                    "Initial Value (phys)", "Invalid/Error Value", "Inactive Value",
                    "Function Type", "Signal Send Type", "Value Table", "Signal Comment"]
        cols = [(c, FILL_MSG_HDR) for c in msg_cols] + [(c, FILL_SIG_HDR) for c in sig_cols] + \
               [(n, FILL_NODE_HDR) for n in self.nodes]
        node_start = len(msg_cols) + len(sig_cols) + 1
        header_row(ws, 1, cols, rotate_from=node_start)
        ws.row_dimensions[1].height = 90

        r = 2
        for k, m in enumerate(self.msgs):
            name = m["Message Name"]
            band = FILL_BAND if k % 2 else None
            sigs = self.sig_by_msg[name] or [None]
            for s in sigs:
                vals = [name, m["Message ID (hex)"], m["ID Format"], m["Frame Format"], m["BRS"],
                        m["DLC [byte]"], m["Send Type"], m["Cycle Time [ms]"], m["Cycle Time Fast [ms]"],
                        m["Nr Of Repetition"], m["Delay Time [ms]"], m.get("Start Delay [ms]"),
                        m["E2E CRC Signal"], m["E2E Counter Signal"], e2e_ids(m), m["Comment"]]
                if s:
                    vals += [s["Signal Name"], s["Multiplex"], s["Start Byte"], s["Start Bit"],
                             s["Length [bit]"], s["Byte Order"], s["Value Type"], s["Signed"],
                             s["Factor"], s["Offset"], s["Min (phys)"], s["Max (phys)"], s["Unit"],
                             s["Min (raw)"], s["Max (raw)"], s["Initial Value (raw)"],
                             s["Initial Value (phys)"], s["Invalid/Error Value"], s["Inactive Value"],
                             s["Function Type"], s["Signal Send Type"], s["Value Table"], s["Comment"]]
                else:
                    vals += [None] * len(sig_cols)
                vals += [self.role(name, n, s) for n in self.nodes]
                for j, v in enumerate(vals, 1):
                    c = ws.cell(row=r, column=j, value=clean(v))
                    c.font = F_BOLD if j == 1 else F_BODY
                    c.border = BOX
                    if j >= node_start:
                        c.alignment = CENTER
                        if v == "S":
                            c.fill = FILL_S
                        elif v == "E":
                            c.fill = FILL_E
                        elif band:
                            c.fill = band
                    elif band:
                        c.fill = band
                r += 1
        named = {"Message Name": 26, "Message ID (hex)": 12, "ID Format": 15, "Frame Format": 15,
                 "Send Type": 13, "E2E CRC Signal": 18, "E2E Counter Signal": 18, "E2E Data IDs": 22,
                 "Message Comment": 30, "Signal Name": 34, "Unit": 16, "Function Type": 13,
                 "Signal Send Type": 16, "Value Table": 40, "Signal Comment": 50}
        widths = {j: named.get(c, 9) for j, (c, _) in enumerate(cols, 1)}
        widths.update({node_start + i: 5 for i in range(len(self.nodes))})
        set_widths(ws, widths)
        ws.freeze_panes = ws.cell(row=2, column=len(msg_cols) + 2)
        ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{r - 1}"
        for col in (14, 36, 37):  # commentaires / tables : pas de retour à la ligne (lisibilité)
            pass

    def sheet_messages(self, wb: Workbook):
        ws = wb.create_sheet("Messages")
        base = ["Message Name", "Message ID (hex)", "Message ID (dec)", "ID Format", "Frame Format",
                "CAN FD", "BRS", "DLC [byte]", "Msg Type", "Send Type", "Cycle Time [ms]",
                "Nb Signals", "Payload Used [bit]", "Payload Free [bit]", "Multiplexed",
                "E2E CRC Signal", "E2E Counter Signal", "Frame Time [µs]", "Bus Load [%]",
                "Bus Load worst [%]", "Transmitter", "Receivers", "Comment"]
        cols = [(c, FILL_MSG_HDR) for c in base] + [(n, FILL_NODE_HDR) for n in self.nodes]
        node_start = len(base) + 1
        header_row(ws, 1, cols, rotate_from=node_start)
        ws.row_dimensions[1].height = 90
        for i, m in enumerate(self.msgs, 2):
            L = self.load[m["Message Name"]]
            vals = [m["Message Name"], m["Message ID (hex)"], m["Message ID (dec)"], m["ID Format"],
                    m["Frame Format"], m["CAN FD"], m["BRS"], m["DLC [byte]"], m["Msg Type"],
                    m["Send Type"], m["Cycle Time [ms]"], m["Nb Signals"], m["Payload Used [bit]"],
                    m["Payload Free [bit]"], m["Multiplexed"], m["E2E CRC Signal"],
                    m["E2E Counter Signal"], round(L["t_nom"], 1),
                    round(L["load_nom"], 3) if L["periodic"] else None,
                    round(L["load_wc"], 3) if L["periodic"] else None,
                    m["Transmitter"], ", ".join(self.msg_rx[m["Message Name"]]), m["Comment"]]
            vals += [self.role(m["Message Name"], n) for n in self.nodes]
            for j, v in enumerate(vals, 1):
                c = ws.cell(row=i, column=j, value=clean(v))
                c.font = F_BOLD if j == 1 else F_BODY
                c.border = BOX
                if j >= node_start:
                    c.alignment = CENTER
                    c.fill = FILL_S if v == "S" else FILL_E if v == "E" else PatternFill()
        set_widths(ws, {1: 28, 2: 12, 3: 11, 4: 15, 5: 16, 6: 6, 7: 5, 8: 6, 9: 11, 10: 14, 11: 8,
                        12: 7, 13: 8, 14: 8, 15: 8, 16: 20, 17: 20, 18: 9, 19: 9, 20: 9, 21: 14,
                        22: 24, 23: 40, **{node_start + k: 5 for k in range(len(self.nodes))}})
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(self.msgs) + 1}"

    def sheet_commmatrix(self, wb: Workbook):
        ws = wb.create_sheet("CommMatrix")
        n_msg = defaultdict(int)
        n_sig = defaultdict(int)
        for m in self.msgs:
            name = m["Message Name"]
            for tx in self.msg_tx[name]:
                for rx in self.msg_rx[name]:
                    n_msg[(tx, rx)] += 1
                for s in self.sig_by_msg[name]:
                    for rx in split_list(s["Receivers"]):
                        if rx != "Vector__XXX":
                            n_sig[(tx, rx)] += 1
        no_rx = [m["Message Name"] for m in self.msgs if not self.msg_rx[m["Message Name"]]]

        def block(top: int, title: str, data: dict):
            ws.cell(row=top, column=1, value=title).font = Font(name=FONT, size=11, bold=True)
            ws.cell(row=top + 1, column=1, value="Sender \\ Receiver").font = F_HDR
            ws.cell(row=top + 1, column=1).fill = FILL_MSG_HDR
            for j, n in enumerate(self.nodes, 2):
                c = ws.cell(row=top + 1, column=j, value=n)
                c.font, c.fill, c.alignment, c.border = F_HDR, FILL_NODE_HDR, CENTER, BOX
            for i, tx in enumerate(self.nodes, top + 2):
                c = ws.cell(row=i, column=1, value=tx)
                c.font, c.fill, c.border = F_HDR, FILL_NODE_HDR, BOX
                for j, rx in enumerate(self.nodes, 2):
                    v = data.get((tx, rx), 0)
                    c = ws.cell(row=i, column=j, value=v if v else None)
                    c.font, c.alignment, c.border = F_BODY, CENTER, BOX
                    if v:
                        c.fill = FILL_S
            return top + len(self.nodes) + 3

        nxt = block(1, "Messages échangés (émetteur → récepteur)", n_msg)
        nxt = block(nxt, "Signaux échangés (émetteur → récepteur)", n_sig)
        ws.cell(row=nxt, column=1, value=f"Messages sans aucun récepteur déclaré ({len(no_rx)})").font = \
            Font(name=FONT, size=11, bold=True)
        for k, n in enumerate(no_rx, nxt + 1):
            ws.cell(row=k, column=1, value=n).font = F_BODY
        set_widths(ws, {1: 30, **{j: 16 for j in range(2, len(self.nodes) + 2)}})

    def sheet_busload(self, wb: Workbook):
        ws = wb.create_sheet("BusLoad")
        cols = ["Message Name", "Message ID (hex)", "Transmitter", "Frame Format", "BRS", "DLC [byte]",
                "Cycle Time [ms]", "Frames/s", "Frame Time [µs]", "Frame Time worst [µs]",
                "Bus Load [%]", "Bus Load worst [%]"]
        header_row(ws, 1, [(c, FILL_MSG_HDR) for c in cols])
        ws.row_dimensions[1].height = 30
        per = sorted((m for m in self.msgs if self.load[m["Message Name"]]["periodic"]),
                     key=lambda m: -self.load[m["Message Name"]]["load_nom"])
        r = 2
        for m in per:
            L = self.load[m["Message Name"]]
            vals = [m["Message Name"], m["Message ID (hex)"], m["Transmitter"], m["Frame Format"],
                    m["BRS"], m["DLC [byte]"], L["cycle"], None, round(L["t_nom"], 1),
                    round(L["t_wc"], 1), None, None]
            for j, v in enumerate(vals, 1):
                c = ws.cell(row=r, column=j, value=clean(v))
                c.font, c.border = F_BODY, BOX
            # formules : la charge se recalcule si on modifie un cycle
            ws.cell(row=r, column=8, value=f"=IF(G{r}>0,1000/G{r},0)")
            ws.cell(row=r, column=11, value=f"=IF(G{r}>0,I{r}/(G{r}*1000)*100,0)")
            ws.cell(row=r, column=12, value=f"=IF(G{r}>0,J{r}/(G{r}*1000)*100,0)")
            for j in (8, 11, 12):
                ws.cell(row=r, column=j).number_format = "0.000"
                ws.cell(row=r, column=j).font, ws.cell(row=r, column=j).border = F_BODY, BOX
            r += 1
        last = r - 1
        ws.cell(row=r, column=1, value="TOTAL").font = F_BOLD
        for j, col in ((8, "H"), (11, "K"), (12, "L")):
            c = ws.cell(row=r, column=j, value=f"=SUM({col}2:{col}{last})")
            c.font, c.number_format, c.border = F_BOLD, "0.00", BOX
        ws.conditional_formatting.add(f"K2:K{last}", CellIsRule(operator="greaterThan",
                                                                 formula=["2"], fill=FILL_WARN))
        # par nœud
        r += 2
        ws.cell(row=r, column=1, value="Charge par nœud émetteur").font = Font(name=FONT, size=11, bold=True)
        r += 1
        header_row(ws, r, [("Node", FILL_NODE_HDR), ("Cyclic Messages", FILL_NODE_HDR),
                           ("Bus Load [%]", FILL_NODE_HDR), ("Bus Load worst [%]", FILL_NODE_HDR)])
        for n in self.nodes:
            r += 1
            ws.cell(row=r, column=1, value=n).font = F_BOLD
            ws.cell(row=r, column=2, value=f'=COUNTIF(C2:C{last},"{n}")')
            ws.cell(row=r, column=3, value=f'=SUMIF(C2:C{last},"{n}",K2:K{last})')
            ws.cell(row=r, column=4, value=f'=SUMIF(C2:C{last},"{n}",L2:L{last})')
            for j in (2, 3, 4):
                c = ws.cell(row=r, column=j)
                c.font, c.border = F_BODY, BOX
                c.number_format = "0" if j == 2 else "0.00"
        r += 2
        note = ws.cell(row=r, column=1, value=(
            "Hypothèses : arbitrage à {} bit/s, données à {} bit/s si BRS=Yes ; trame CAN FD ISO "
            "(stuff count + bits de stuffing fixes du CRC). « worst » ajoute le pire cas de bit "
            "stuffing dynamique. Messages événementiels/diagnostic (cycle = 0) exclus. "
            "Valeurs calculées par excel_to_kmatrix.py à partir de la base CAN.").format(
                self.nominal, self.data_rate))
        note.font = Font(name=FONT, size=9, italic=True)
        set_widths(ws, {1: 30, 2: 13, 3: 14, 4: 16, 5: 5, 6: 6, 7: 9, 8: 9, 9: 10, 10: 11, 11: 10, 12: 11})
        ws.freeze_panes = "B2"

    def sheet_layout(self, wb: Workbook):
        ws = wb.create_sheet("Layout")
        ws.column_dimensions["A"].width = 8
        for j in range(2, 10):
            ws.column_dimensions[get_column_letter(j)].width = 15
        ws.column_dimensions["J"].width = 4
        ws.column_dimensions["K"].width = 34
        ws.column_dimensions["L"].width = 8
        ws.column_dimensions["M"].width = 8
        r = 1
        for m in self.msgs:
            name = m["Message Name"]
            dlc = to_int(m["DLC [byte]"])
            sigs = self.sig_by_msg[name]
            title = ws.cell(row=r, column=1,
                            value=f"{name}   {m['Message ID (hex)']}   DLC {dlc}   "
                                  f"{m['Frame Format']}   cycle {m['Cycle Time [ms]']} ms   "
                                  f"TX {m['Transmitter']}")
            title.font = Font(name=FONT, size=10, bold=True, color="FFFFFF")
            for j in range(1, 14):
                ws.cell(row=r, column=j).fill = FILL_MSG_HDR
            r += 1
            ws.cell(row=r, column=1, value="Byte").font = F_BOLD
            for b in range(8):
                c = ws.cell(row=r, column=2 + b, value=f"bit {7 - b}")
                c.font, c.alignment = F_BOLD, CENTER
            for j, h in ((11, "Signal"), (12, "Start"), (13, "Len")):
                ws.cell(row=r, column=j, value=h).font = F_BOLD
            r += 1
            # occupation
            occ: dict[int, list[int]] = defaultdict(list)
            for k, s in enumerate(sigs):
                for b in signal_bits(to_int(s["Start Bit"]), to_int(s["Length [bit]"]), s["Byte Order"]):
                    occ[b].append(k)
            top = r
            for byte in range(dlc):
                ws.cell(row=r, column=1, value=byte).font = F_BOLD
                for bit in range(8):
                    pos = byte * 8 + (7 - bit)
                    c = ws.cell(row=r, column=2 + bit)
                    c.border, c.alignment = BOX, CENTER
                    c.font = Font(name=FONT, size=7)
                    owners = occ.get(pos, [])
                    if not owners:
                        c.fill = FILL_FREE
                    elif len(owners) == 1 or all(mux_key(sigs[o]["Multiplex"]) for o in owners):
                        o = owners[0]
                        c.fill = PatternFill("solid", start_color=PALETTE[o % len(PALETTE)])
                        c.value = str(sigs[o]["Signal Name"])[:14] if len(owners) == 1 else f"MUX×{len(owners)}"
                    else:
                        c.fill = FILL_WARN
                        c.value = "OVERLAP"
                r += 1
            # légende des signaux
            for k, s in enumerate(sigs):
                rr = top + k
                c = ws.cell(row=rr, column=11, value=s["Signal Name"])
                c.font = F_BODY
                c.fill = PatternFill("solid", start_color=PALETTE[k % len(PALETTE)])
                ws.cell(row=rr, column=12, value=s["Start Bit"]).font = F_BODY
                ws.cell(row=rr, column=13, value=s["Length [bit]"]).font = F_BODY
            r = max(r, top + len(sigs)) + 1
        ws.freeze_panes = "B1"

    def sheet_checks(self, wb: Workbook):
        ws = wb.create_sheet("Checks")
        issues = []
        seen_ids = defaultdict(list)
        for m in self.msgs:
            name = m["Message Name"]
            seen_ids[m["Message ID (hex)"]].append(name)
            dlc_bits = to_int(m["DLC [byte]"]) * 8
            sigs = self.sig_by_msg[name]
            if not self.msg_rx[name]:
                issues.append(("Warning", name, "", "Aucun récepteur déclaré (Vector__XXX)"))
            if not sigs:
                issues.append(("Info", name, "", "Message sans signal"))
            if m["Send Type"] == "Cyclic" and not to_int(m["Cycle Time [ms]"]):
                issues.append(("Error", name, "", "Envoi cyclique mais cycle = 0"))
            occ = defaultdict(list)
            for s in sigs:
                bits = signal_bits(to_int(s["Start Bit"]), to_int(s["Length [bit]"]), s["Byte Order"])
                if max(bits) >= dlc_bits or min(bits) < 0:
                    issues.append(("Error", name, s["Signal Name"],
                                   f"Signal hors DLC (bits {min(bits)}–{max(bits)}, DLC {dlc_bits} bits)"))
                for b in bits:
                    occ[b].append(s)
                ini = s.get("Initial Value (raw)")
                if isinstance(ini, (int, float)) and s.get("Max (raw)") is not None:
                    if not (to_int(s["Min (raw)"]) <= ini <= to_int(s["Max (raw)"])):
                        issues.append(("Error", name, s["Signal Name"],
                                       f"Valeur initiale brute {ini} hors plage codable"))
                fmin, fmax = s.get("Min (phys)"), s.get("Max (phys)")
                if isinstance(fmin, (int, float)) and isinstance(fmax, (int, float)) and \
                        isinstance(s.get("Factor"), (int, float)) and s.get("Max (raw)") is not None:
                    pmax = to_int(s["Max (raw)"]) * s["Factor"] + (s["Offset"] or 0)
                    pmin = to_int(s["Min (raw)"]) * s["Factor"] + (s["Offset"] or 0)
                    lo, hi = min(pmin, pmax), max(pmin, pmax)
                    tol = 1e-6 + 1e-9 * max(abs(lo), abs(hi))
                    if fmax > hi + tol or fmin < lo - tol:
                        issues.append(("Warning", name, s["Signal Name"],
                                       f"Plage phys [{fmin}|{fmax}] non codable sur {s['Length [bit]']} bits "
                                       f"(max codable [{round(lo, 6)}|{round(hi, 6)}])"))
                if not [r for r in split_list(s["Receivers"]) if r != "Vector__XXX"]:
                    pass  # couvert au niveau message si aucun signal reçu
            reported = set()
            for b, owners in occ.items():
                if len(owners) < 2:
                    continue
                keys = [mux_key(o["Multiplex"]) for o in owners]
                if all(k is not None for k in keys) and len(set(keys)) == len(keys):
                    continue  # variantes de multiplexage différentes : normal
                pair = tuple(sorted(str(o["Signal Name"]) for o in owners))
                if pair not in reported:
                    reported.add(pair)
                    issues.append(("Error", name, " / ".join(pair), f"Chevauchement de bits (bit {b})"))
        for hid, names in seen_ids.items():
            if len(names) > 1:
                issues.append(("Error", ", ".join(names), "", f"ID {hid} dupliqué"))

        header_row(ws, 1, [(c, FILL_MSG_HDR) for c in ("Severity", "Message", "Signal", "Description")])
        sev_fill = {"Error": FILL_WARN, "Warning": FILL_E, "Info": FILL_FREE}
        order = {"Error": 0, "Warning": 1, "Info": 2}
        for i, (sev, msg, sig, desc) in enumerate(sorted(issues, key=lambda x: (order[x[0]], x[1])), 2):
            for j, v in enumerate((sev, msg, sig, desc), 1):
                c = ws.cell(row=i, column=j, value=clean(v))
                c.font, c.border = F_BODY, BOX
            ws.cell(row=i, column=1).fill = sev_fill[sev]
        if not issues:
            ws.cell(row=2, column=1, value="Aucune anomalie détectée").font = F_BOLD
        set_widths(ws, {1: 10, 2: 30, 3: 45, 4: 80})
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:D{max(2, len(issues) + 1)}"
        return issues


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(description="Base CAN (Excel de dbc_to_excel.py) -> KMatrix Excel")
    ap.add_argument("database", help="classeur produit par dbc_to_excel.py")
    ap.add_argument("-o", "--output", default="KMatrix.xlsx")
    ap.add_argument("--network", help="réseau à traiter (si plusieurs dans la base)")
    ap.add_argument("--node", action="append",
                    help="ne garder que les messages émis/reçus par ce nœud (répétable)")
    ap.add_argument("--no-layout", action="store_true", help="ne pas générer la feuille Layout")
    ap.add_argument("--messages", help="KMatrix réduite : liste de messages séparés par des virgules")
    a = ap.parse_args(argv)

    db = load_database(a.database)
    kb = KMatrixBuilder(db, a.network, a.node,
                        [x.strip() for x in a.messages.split(",")] if a.messages else None)
    wb = Workbook()
    kb.sheet_cover(wb, a.database)
    kb.sheet_kmatrix(wb)
    kb.sheet_messages(wb)
    kb.sheet_commmatrix(wb)
    kb.sheet_busload(wb)
    if not a.no_layout:
        kb.sheet_layout(wb)
    issues = kb.sheet_checks(wb)
    wb.save(a.output)
    n_sig = sum(len(kb.sig_by_msg[m["Message Name"]]) for m in kb.msgs)
    err = sum(1 for i in issues if i[0] == "Error")
    warn = sum(1 for i in issues if i[0] == "Warning")
    print(f"[OK] {a.output} : réseau {kb.network}, {len(kb.nodes)} nœuds, {len(kb.msgs)} messages, "
          f"{n_sig} signaux, charge bus ≈ {sum(v['load_nom'] for v in kb.load.values()):.1f} % "
          f"| contrôles : {err} erreurs, {warn} avertissements")


if __name__ == "__main__":
    main()
