#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
visualize_communication.py — Simule la communication et produit une page HTML interactive
pour la VOIR (au lieu d'un fichier Excel) :

  • vue du bus : les deux calculateurs, CAN_H / CAN_L, les trames qui circulent dans les deux sens
  • trace : dernière trame de chaque message (octets, compteur, CRC, cycle mesuré) ;
    un clic déplie les signaux : brut, physique, décodé, facteur, offset, min, max,
    signal send type, value table (valeur courante surlignée), état
  • courbes des signaux choisis, curseur synchronisé
  • événements du scénario (défauts en rouge), lecture / pause / vitesse / barre de temps

Entrée : une KMatrix (.xlsx produite par excel_to_kmatrix.py) ou directement un DBC.

Usage :
  python visualize_communication.py KMatrix_demo.xlsx --scenario scenario_visu_demo.json -o communication.html
  python visualize_communication.py KMatrix.xlsx --messages LWI_01,RCTA_01 --duration 3
  python visualize_communication.py CAN_transmission.txt --messages LWI_01,ESP_21,RCTA_01
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from restbus import CommunicationModel, Simulator, StdioBridge, VirtualBridge, load_scenario  # noqa: E402
from restbus.dbc_parser import parse_dbc  # noqa: E402
from restbus.e2e import compute_crc  # noqa: E402
from restbus.codec import bit_positions  # noqa: E402

TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "restbus", "viewer_template.html")
MAX_FRAMES = 250_000


def load_network(path: str):
    if path.lower().endswith((".xlsx", ".xlsm")):
        from restbus.kmatrix_loader import load_kmatrix
        return load_kmatrix(path), "KMatrix"
    net = parse_dbc(path)
    if isinstance(net.attributes.get("DBName"), str) and net.attributes["DBName"]:
        net.name = net.attributes["DBName"]
    return net, "DBC"


def keep_messages(net, names: list[str]):  # conservé pour compatibilité
    known = {m.name: rid for rid, m in net.messages.items()}
    unknown = [n for n in names if n not in known]
    if unknown:
        sys.exit(f"Message(s) inconnu(s) : {unknown}")
    net.messages = type(net.messages)((known[n], net.messages[known[n]]) for n in names)


def event_text(e: dict) -> tuple[str, str]:
    k = e["type"]
    if k == "set":
        return "set", f"{e['signal']} ← {e['value']}"
    if k == "ramp":
        return "ramp", f"{e['signal']} : rampe {e['start']} → {e['end']} en {e['duration_s']} s"
    if k == "fault":
        mode = {"stop": "arrêt de l'émission", "resume": "reprise normale", "ok": "reprise normale",
                "bad_crc": "CRC volontairement faux", "freeze_counter": "compteur bloqué"}.get(e["mode"], e["mode"])
        return "fault" if e["mode"] not in ("resume", "ok") else "set", f"{e['target']} : {mode}"
    if k in ("activate", "deactivate"):
        return "set", f"{e['message']} : {'activé' if k == 'activate' else 'désactivé'}"
    if k == "send":
        return "set", f"envoi de {e['message']}" + (f" ({e['data']})" if e.get("data") else "")
    if k.startswith("rx_"):
        return "fault", f"{k.replace('rx_', 'réception : ')} {e.get('message', '')}"
    return "error" if k == "error" else "set", e.get("text", k)


def generate(source: str, output: str = "communication.html", scenario=None, duration=None, messages=None,
             dut=None, fw_cmd=None, open_messages=None, start_at=None, title=None, e2e_profile="vw",
             source_label=None, work_dir=None, include_frames=True) -> dict:
    """API pour la plateforme (Lambda / ECS) : simule et écrit la page HTML.
    scenario : chemin JSON/CSV, ou dict déjà chargé ; messages : 'A,B' ou liste."""
    if isinstance(messages, (list, tuple)):
        messages = ",".join(messages)
    a = SimpleNamespace(source=source, output=output, scenario=scenario, duration=duration, messages=messages,
                        dut=list(dut or []), fw_cmd=fw_cmd, open=open_messages, start_at=start_at, title=title,
                        e2e_profile=e2e_profile, source_label=source_label,
                        work_dir=work_dir or tempfile.mkdtemp(prefix="visu_"), include_frames=include_frames)
    net, kind = load_network(a.source)
    # le filtre --messages ne concerne QUE l'affichage : tout le réseau est simulé, sinon le DUT
    # verrait disparaître les autres messages (timeouts, défauts) et le test serait faussé
    shown = None
    if a.messages:
        shown = [x.strip() for x in a.messages.split(",") if x.strip()]
        unknown = [n for n in shown if n not in {m.name for m in net.messages.values()}]
        if unknown:
            raise ValueError(f"Message(s) inconnu(s) : {unknown}")
    model = CommunicationModel(net, dut=a.dut)
    scenario = a.scenario if isinstance(a.scenario, dict) else load_scenario(a.scenario)
    duration = float(a.duration or scenario.get("duration_s") or 5.0)
    if a.dut and not a.fw_cmd:
        raise ValueError("fw_cmd est requis quand dut est renseigné")

    specs = sorted((sp for sp in model.messages.values() if shown is None or sp.name in shown),
                   key=lambda s: s.can_id)
    index = {sp.name: i for i, sp in enumerate(specs)}
    frames = []

    def hook(fr, sp):
        if sp is None or sp.name not in index or len(frames) >= MAX_FRAMES:
            return
        raw = sp.codec.decode(fr.data)
        cfg = sp.e2e
        ctr = raw.get(cfg.counter_signal.name) if cfg.counter_signal else None
        ok = None
        if cfg.enabled:
            probe = dict(raw)
            probe[cfg.crc_signal.name] = 0
            ok = int(compute_crc(a.e2e_profile, cfg, bytearray(sp.codec.encode(probe)), ctr or 0)
                     == raw[cfg.crc_signal.name])
        vals = [raw.get(s.name, 0) for s in sp.msg.signals]
        vals = [round(v, 6) if isinstance(v, float) else v for v in vals]
        frames.append([round(fr.t, 6), index[sp.name], fr.data.hex().upper(), vals, ctr, ok])

    sim = Simulator(model, StdioBridge(a.fw_cmd) if a.dut else VirtualBridge(), scenario,
                    a.work_dir, e2e_profile=a.e2e_profile, log_signals="changes")
    sim.frame_hooks.append(hook)
    summary = sim.run(duration)
    frames.sort(key=lambda f: f[0])

    messages = []
    for sp in specs:
        e2e = {s.name for s in (sp.e2e.crc_signal, sp.e2e.counter_signal) if s}
        messages.append({
            "name": sp.name, "id": sp.can_id, "ext": sp.extended, "dlc": sp.msg.dlc,
            "tx": ", ".join(sp.transmitters), "rx": ", ".join(sp.receivers),
            "cycle": sp.cycle_ms, "ft": round(sp.frame_time_us, 2),
            "sigs": [{"n": s.name, "f": s.factor, "o": s.offset, "min": s.minimum, "max": s.maximum,
                      "u": s.unit, "st": s.attributes.get("GenSigSendType") or "",
                      "vt": {str(k): v for k, v in s.values.items()},
                      "flt": s.value_type != "Integer", "e2e": s.name in e2e,
                      "role": ("CRC" if sp.e2e.crc_signal is s else "Compteur" if sp.e2e.counter_signal is s else ""),
                      "bits": bit_positions(s), "sb": s.start_bit, "len": s.length,
                      "bo": s.byte_order, "sg": s.is_signed, "mx": s.mux} for s in sp.msg.signals],
        })

    events, ramps, sets = [], [], []
    for e in sim.events:
        if e["type"] == "warning":
            continue
        k, txt = event_text(e)
        events.append({"t": e["t"], "kind": k, "text": txt})
        sig = e.get("signal")
        if sig and e["type"] == "ramp" and sig.split(".", 1) not in ramps:
            ramps.append(sig.split(".", 1))
        elif sig and e["type"] == "set" and e["t"] > 0 and sig.split(".", 1) not in sets:
            sets.append(sig.split(".", 1))
    plot = (ramps + [x for x in sets if x not in ramps])[:4]       # d'abord ce qui varie
    # ouvrir un message par sens (Gateway -> ECU et ECU -> Gateway) parmi ceux qui varient
    opened, seen_tx = [], set()
    for mname, _ in plot:
        tx = model.by_name[mname].transmitters[0]
        if mname not in opened and tx not in seen_tx:
            opened.append(mname)
            seen_tx.add(tx)
    if a.open:
        opened = [x.strip() for x in a.open.split(",")]
    opened = opened[:2]
    nodes = model.nodes if len(model.nodes) >= 2 else model.nodes + ["—"]
    data = {
        "meta": {
            "title": a.title or f"Trace {model.net.name}", "network": model.net.name,
            "bus": model.bus_type, "baud": f"{model.nominal // 1000} k / {model.data_rate // 1000} k bit/s",
            "source": f"{kind} {a.source_label or os.path.basename(a.source)}", "nodes": nodes, "dut": a.dut,
            "duration": duration, "open": opened, "plot": plot,
            "start_at": a.start_at if a.start_at is not None else round(min(duration, duration * 0.52), 3),
            "verdict": summary["run"]["verdict_communication"],
            "total_messages": len(model.messages), "busload": summary["run"]["measured_bus_load_pct"],
        },
        "messages": messages, "events": events,
        # nombre de trames par message (toujours) ; détail des trames seulement si demandé
        "counts": [sum(1 for f in frames if f[1] == i) for i in range(len(messages))],
        "frames": frames if a.include_frames else [],
    }
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    with open(TEMPLATE, encoding="utf-8") as f:
        html = f.read()
    title = data["meta"]["title"]
    html = html.replace("__TITLE__", title).replace("__DATA__", payload)
    with open(a.output, "w", encoding="utf-8") as f:
        f.write(html)
    size = os.path.getsize(a.output) / 1e6
    print(f"[OK] {a.output} : {len(messages)} messages, {len(frames)} trames, {duration} s, {size:.1f} Mo"
          + (" (trames tronquées)" if len(frames) >= MAX_FRAMES else ""))
    return {"output": a.output, "messages": len(messages), "frames": len(frames), "duration_s": duration,
            "size_mb": round(size, 2), "run": summary["run"], "model": summary["model"],
            "work_dir": a.work_dir}     # trace.asc, signals.csv, events.json, summary.json


def main(argv=None):
    ap = argparse.ArgumentParser(description="Simulation CAN -> page HTML interactive")
    ap.add_argument("source", help="KMatrix (.xlsx) ou DBC")
    ap.add_argument("-o", "--output", default="communication.html")
    ap.add_argument("--scenario", help="scénario JSON/CSV")
    ap.add_argument("--duration", type=float, help="durée simulée (s) ; défaut : scénario ou 5 s")
    ap.add_argument("--messages", help="ne garder que ces messages (séparés par des virgules)")
    ap.add_argument("--dut", action="append", default=[], help="nœud joué par le vrai firmware")
    ap.add_argument("--fw-cmd", help="commande du firmware (avec --dut)")
    ap.add_argument("--open", help="messages ouverts à l'affichage (défaut : ceux pilotés par le scénario)")
    ap.add_argument("--start-at", type=float, help="instant affiché à l'ouverture (s)")
    ap.add_argument("--title", help="titre de la page")
    ap.add_argument("--e2e-profile", default="vw")
    a = ap.parse_args(argv)
    generate(a.source, a.output, a.scenario, a.duration, a.messages, a.dut, a.fw_cmd, a.open, a.start_at,
             a.title, a.e2e_profile)

if __name__ == "__main__":
    main()
