"""
simulator.py — Moteur de simulation restbus.

Le testeur fournit : un DBC + le nom du calculateur testé (DUT) + un scénario.
Le moteur :
  1. construit le modèle de communication (model.py) ;
  2. émet tous les messages des nœuds simulés à leur cycle, avec valeurs initiales,
     compteur et CRC E2E, en respectant l'arbitrage CAN (priorité par ID) ;
  3. applique le scénario : changer / faire varier des signaux, activer des messages,
     envoyer des requêtes, injecter des défauts (arrêt, mauvais CRC, compteur figé) ;
  4. surveille ce que le DUT émet : décodage, contrôle E2E, timeouts ;
  5. produit : trace.asc (CANoe/CANalyzer), signals.csv, events.json, summary.json.
"""
from __future__ import annotations

import csv
import datetime as _dt
import heapq
import itertools
import json
import os
import time
from collections import defaultdict

from .bridges import Bridge, Frame, VirtualBridge
from .e2e import compute_crc
from .model import ROLE_DUT_TX, ROLE_SIMULATED, CommunicationModel, MessageSpec

_FD_DLC = {12: 9, 16: 10, 20: 11, 24: 12, 32: 13, 48: 14, 64: 15}


# --------------------------------------------------------------------------- #
#  Scénario
# --------------------------------------------------------------------------- #
def load_scenario(path: str | None) -> dict:
    """JSON : {"duration_s": 10, "steps": [{"t": 0, "set": {...}}, ...]}
    CSV  : colonnes t,action,target,value[,duration]  (une action par ligne)."""
    if not path:
        return {"steps": []}
    if path.lower().endswith(".csv"):
        steps = []
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                a, tgt, val = row["action"].strip(), row.get("target", "").strip(), row.get("value", "").strip()
                st = {"t": float(row["t"])}
                if a in ("set",):
                    st["set"] = {tgt: _auto(val)}
                elif a == "ramp":
                    v0, v1 = (x.strip() for x in val.split(";"))
                    st["ramp"] = {tgt: [float(v0), float(v1)]}
                    st["duration"] = float(row.get("duration") or 1)
                elif a in ("activate", "deactivate"):
                    st[a] = tgt
                elif a == "send":
                    st["send"] = tgt
                    if val:
                        st["data"] = val
                elif a == "fault":
                    st["fault"] = {tgt: val}
                steps.append(st)
        return {"steps": steps}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _auto(v: str):
    try:
        return float(v) if "." in v else int(v, 0)
    except ValueError:
        return v


# --------------------------------------------------------------------------- #
#  État d'un message émis
# --------------------------------------------------------------------------- #
class TxState:
    def __init__(self, spec: MessageSpec):
        self.spec = spec
        self.raw = dict(spec.codec.init_raw)
        self.counter = 0
        self.active = spec.send_type != "IfActive"
        self.scheduled = False
        self.stopped = False
        self.bad_crc = False
        self.freeze_counter = False
        self.mux_fixed = False
        self.mux_idx = 0
        self.ramps: dict[str, tuple] = {}
        self.sent = 0


# --------------------------------------------------------------------------- #
#  Simulateur
# --------------------------------------------------------------------------- #
class Simulator:
    def __init__(self, model: CommunicationModel, bridge: Bridge | None = None, scenario: dict | None = None,
                 out_dir: str = "sim_out", tick_ms: float = 1.0, timeout_factor: float = 3.0,
                 e2e_profile: str = "vw", log_signals: str = "changes", monitor_dut: bool | None = None):
        self.m = model
        self.bridge = bridge or VirtualBridge()
        self.scenario = scenario or {"steps": []}
        self.out_dir = out_dir
        self.tick = tick_ms / 1000.0
        self.timeout_factor = timeout_factor
        self.e2e_profile = e2e_profile
        self.log_signals = log_signals
        self.monitor_dut = monitor_dut if monitor_dut is not None else not (
            isinstance(self.bridge, VirtualBridge) and self.bridge.responder is None)
        self.tx = {sp.name: TxState(sp) for sp in model.messages.values() if sp.role == ROLE_SIMULATED}
        self.events: list[dict] = []
        self._heap: list = []
        self._seq = itertools.count()
        self._pending: list = []
        self.bus_free = 0.0
        self.busy_time = 0.0
        self.stats_tx = defaultdict(int)
        self.stats_rx = defaultdict(int)
        self.rx_last: dict[str, float] = {}
        self.rx_counter: dict[str, int] = {}
        self.rx_timeout: set[str] = set()
        self.e2e_errors = defaultdict(lambda: {"crc": 0, "counter": 0})
        self.unknown_rx = defaultdict(int)
        self._last_logged: dict[tuple, object] = {}
        self.cam_count = 0
        self.frame_hooks: list = []      # callbacks f(frame, spec_or_None) appelés à chaque trame Tx/Rx

    # ---------------- utilitaires ----------------
    _PRIO = {"scenario": 0, "cyclic": 1, "repeat": 1, "tick": 2, "end": 3}

    def _push(self, t: float, kind: str, data=None):
        # à instant égal : scénario d'abord, puis émissions, puis échange avec le DUT
        heapq.heappush(self._heap, (round(t, 9), self._PRIO[kind], next(self._seq), kind, data))

    def _event(self, t: float, kind: str, **kw):
        self.events.append({"t": round(t, 6), "type": kind, **kw})

    # ---------------- encodage d'une trame ----------------
    def _build_frame(self, st: TxState, t: float) -> bytes:
        sp, codec = st.spec, st.spec.codec
        raw = dict(st.raw)
        for sig, (t0, t1, v0, v1) in list(st.ramps.items()):
            if t >= t1:
                st.raw[sig] = raw[sig] = codec.signals[sig].phys_to_raw(v1)
                del st.ramps[sig]
            elif t >= t0:
                raw[sig] = codec.signals[sig].phys_to_raw(v0 + (v1 - v0) * (t - t0) / (t1 - t0))
        if codec.mux_switch and codec.mux_values and not st.mux_fixed:
            raw[codec.mux_switch] = codec.mux_values[st.mux_idx % len(codec.mux_values)]
            st.mux_idx += 1
        cfg = sp.e2e
        if cfg.counter_signal:
            raw[cfg.counter_signal.name] = st.counter
        if cfg.enabled:
            raw[cfg.crc_signal.name] = 0
            data = bytearray(codec.encode(raw))
            crc = compute_crc(self.e2e_profile, cfg, data, st.counter)
            raw[cfg.crc_signal.name] = crc ^ 0xFF if st.bad_crc else crc
        data = codec.encode(raw)
        if cfg.counter_signal and not st.freeze_counter:
            st.counter = (st.counter + 1) % (cfg.counter_max + 1)
        self._log_signals(t, "Tx", sp, raw)
        return data

    def _queue(self, st: TxState, t: float, data: bytes | None = None):
        if st.stopped:
            return
        if data is None:
            data = self._build_frame(st, t)
        sp = st.spec
        heapq.heappush(self._pending, (t, sp.arbitration_key, next(self._seq), sp, data))

    # ---------------- modèle de bus (arbitrage + occupation) ----------------
    def _flush_bus(self, until: float):
        realtime = self.bridge.realtime
        while self._pending:
            earliest = self._pending[0][0]
            start = earliest if realtime else max(self.bus_free, earliest)
            if start >= until:
                return
            ready = []
            while self._pending and self._pending[0][0] <= start:
                ready.append(heapq.heappop(self._pending))
            ready.sort(key=lambda x: (x[1], x[2]))         # plus petit ID = gagne l'arbitrage
            win, losers = ready[0], ready[1:]
            for lo in losers:
                heapq.heappush(self._pending, lo)
            _, _, _, sp, data = win
            fr = Frame(t=start, can_id=sp.can_id, data=data, extended=sp.extended, fd=sp.is_fd,
                       brs=sp.brs, direction="Tx")
            self.bridge.send(fr)
            self._asc(fr, sp.name)
            for h in self.frame_hooks:
                h(fr, sp)
            self.stats_tx[sp.name] += 1
            self.busy_time += sp.frame_time_us / 1e6
            self.bus_free = start + sp.frame_time_us / 1e6

    # ---------------- réception (trames du DUT) ----------------
    def _on_rx(self, fr: Frame):
        sp = self.m.messages.get(fr.can_id)
        self._asc(fr, sp.name if sp else "")
        for h in self.frame_hooks:
            h(fr, sp)
        if sp is None:
            self.unknown_rx[f"0x{fr.can_id:X}"] += 1
            return
        name = sp.name
        self.stats_rx[name] += 1
        raw = sp.codec.decode(fr.data)
        cfg = sp.e2e
        if cfg.enabled:
            ctr = raw.get(cfg.counter_signal.name) if cfg.counter_signal else 0
            probe = dict(raw)
            probe[cfg.crc_signal.name] = 0
            exp = compute_crc(self.e2e_profile, cfg, bytearray(sp.codec.encode(probe)), ctr)
            if exp != raw[cfg.crc_signal.name]:
                self.e2e_errors[name]["crc"] += 1
                if self.e2e_errors[name]["crc"] <= 3:
                    self._event(fr.t, "rx_crc_error", message=name,
                                expected=f"0x{exp:02X}", received=f"0x{raw[cfg.crc_signal.name]:02X}")
            if cfg.counter_signal:
                prev = self.rx_counter.get(name)
                if prev is not None and ctr != (prev + 1) % (cfg.counter_max + 1):
                    self.e2e_errors[name]["counter"] += 1
                    if self.e2e_errors[name]["counter"] <= 3:
                        self._event(fr.t, "rx_counter_error", message=name, previous=prev, received=ctr)
                self.rx_counter[name] = ctr
        if name in self.rx_timeout:
            self.rx_timeout.discard(name)
            self._event(fr.t, "rx_recovered", message=name)
        self.rx_last[name] = fr.t
        self._log_signals(fr.t, "Rx", sp, raw)

    def _check_timeouts(self, t: float):
        if not self.monitor_dut:
            return
        for sp in self.m.messages.values():
            if sp.role != ROLE_DUT_TX or not sp.periodic or sp.send_type == "IfActive":
                continue
            limit = self.timeout_factor * sp.cycle_ms / 1000.0
            last = self.rx_last.get(sp.name, sp.start_delay_ms / 1000.0)
            if t - last > limit and sp.name not in self.rx_timeout:
                self.rx_timeout.add(sp.name)
                self._event(t, "rx_timeout" if sp.name in self.rx_last else "rx_never_received",
                            message=sp.name, cycle_ms=sp.cycle_ms)

    # ---------------- scénario ----------------
    def _apply(self, step: dict, t: float):
        for ref, val in (step.get("set") or {}).items():
            st, sig = self._tx_signal(ref, t)
            if not st:
                continue
            c = st.spec.codec.signals[sig]
            new = c.phys_to_raw(val)
            changed = st.raw.get(sig) != new
            st.raw[sig] = new
            st.ramps.pop(sig, None)
            if sig == st.spec.codec.mux_switch:
                st.mux_fixed = True
            self._event(t, "set", signal=f"{st.spec.name}.{sig}", value=val, raw=new)
            if changed and sig in st.spec.onchange_signals and (st.active or not st.spec.periodic):
                self._push(t, "repeat", (st, st.spec.repetitions))
        for ref, (v0, v1) in (step.get("ramp") or {}).items():
            st, sig = self._tx_signal(ref, t)
            if st:
                d = float(step.get("duration", 1.0))
                st.ramps[sig] = (t, t + d, float(v0), float(v1))
                self._event(t, "ramp", signal=f"{st.spec.name}.{sig}", start=v0, end=v1, duration_s=d)
        for key, flag in (("activate", True), ("deactivate", False)):
            for ref in _as_list(step.get(key)):
                st = self._tx_message(ref, t)
                if st:
                    st.active = flag
                    if flag and st.spec.periodic and not st.scheduled:
                        st.scheduled = True
                        self._push(t, "cyclic", st)
                    self._event(t, key, message=st.spec.name)
        if step.get("cam"):                       # image caméra (frame vidéo) transmise au DUT, hors CAN
            self.bridge.send_cam(str(step["cam"]))
            self.cam_count += 1
        if step.get("send"):
            st = self._tx_message(step["send"], t)
            if st:
                for ref, val in (step.get("signals") or {}).items():
                    st.raw[ref] = st.spec.codec.signals[ref].phys_to_raw(val)
                n = int(step.get("repeat", st.spec.repetitions)) + 1
                if step.get("data"):
                    raw = bytes.fromhex(str(step["data"]).replace(" ", ""))
                    data = raw.ljust(st.spec.msg.dlc, b"\xAA" if st.spec.msg.dlc <= 8 else b"\x00")[: st.spec.msg.dlc]
                    self._queue(st, t, data)
                else:
                    self._push(t, "repeat", (st, n - 1))
                self._event(t, "send", message=st.spec.name, data=step.get("data"))
        for ref, mode in (step.get("fault") or {}).items():
            targets = list(self.tx.values()) if ref == "*" else [self._tx_message(ref, t)]
            for st in filter(None, targets):
                mode = str(mode)
                if mode == "stop":
                    st.stopped = True
                elif mode in ("resume", "ok"):
                    st.stopped = st.bad_crc = st.freeze_counter = False
                elif mode == "bad_crc":
                    st.bad_crc = True
                elif mode == "freeze_counter":
                    st.freeze_counter = True
                else:
                    self._event(t, "warning", text=f"défaut inconnu '{mode}' (stop|resume|bad_crc|freeze_counter)")
                    continue
            self._event(t, "fault", target=ref, mode=mode)

    def _tx_signal(self, ref: str, t: float):
        try:
            sp, sig = self.m.resolve_signal(ref)
        except KeyError as e:
            self._event(t, "error", text=str(e))
            return None, None
        st = self.tx.get(sp.name)
        if not st:
            self._event(t, "warning", text=f"{sp.name} est émis par {sp.transmitters} (non simulé) : '{ref}' ignoré")
            return None, None
        return st, sig

    def _tx_message(self, ref: str, t: float):
        try:
            sp = self.m.resolve_message(ref)
        except KeyError as e:
            self._event(t, "error", text=str(e))
            return None
        st = self.tx.get(sp.name)
        if not st:
            self._event(t, "warning", text=f"{sp.name} n'est pas émis par un nœud simulé : ignoré")
        return st

    # ---------------- journalisation ----------------
    def _log_signals(self, t: float, direction: str, sp: MessageSpec, raw: dict):
        if self.log_signals == "none":
            return
        for sig, r in raw.items():
            key = (direction, sp.name, sig)
            if self.log_signals == "changes" and self._last_logged.get(key) == r:
                continue
            self._last_logged[key] = r
            c = sp.codec.signals[sig]
            self._csv.writerow([f"{t:.6f}", direction, sp.name, sig, r, c.raw_to_phys(r), c.sig.unit,
                                c.label(r) or ""])

    def _asc(self, fr: Frame, name: str):
        idh = f"{fr.can_id:X}" + ("x" if fr.extended else "")
        data = " ".join(f"{b:02X}" for b in fr.data)
        if fr.fd:
            n = len(fr.data)
            dlc = n if n <= 8 else _FD_DLC.get(n, 15)
            self._asc_f.write(f"{fr.t:11.6f} CANFD   1 {fr.direction:<4} {idh:>9}  {name:<32} "
                              f"{int(fr.brs)} 0 {dlc:x} {n:2d} {data} 0 0 1000 0 0 0 0 0\n")
        else:
            self._asc_f.write(f"{fr.t:11.6f} 1  {idh:<15} {fr.direction:<4} d {len(fr.data)} {data}\n")

    # ---------------- boucle principale ----------------
    def run(self, duration_s: float | None = None) -> dict:
        duration = float(duration_s or self.scenario.get("duration_s") or 10.0)
        os.makedirs(self.out_dir, exist_ok=True)
        now = _dt.datetime.now()
        stamp = now.strftime("%a %b %d %I:%M:%S.000 ") + now.strftime("%p").lower() + now.strftime(" %Y")
        self._asc_f = open(os.path.join(self.out_dir, "trace.asc"), "w", encoding="utf-8")
        self._asc_f.write(f"date {stamp}\nbase hex  timestamps absolute\ninternal events logged\n"
                          f"// version 13.0.0\nBegin Triggerblock {stamp}\n   0.000000 Start of measurement\n")
        csv_f = open(os.path.join(self.out_dir, "signals.csv"), "w", newline="", encoding="utf-8")
        self._csv = csv.writer(csv_f)
        self._csv.writerow(["time_s", "dir", "message", "signal", "raw", "physical", "unit", "label"])

        for st in self.tx.values():
            if st.spec.periodic and st.active:
                st.scheduled = True
                self._push(st.spec.start_delay_ms / 1000.0, "cyclic", st)
        for step in self.scenario.get("steps", []):
            self._push(float(step.get("t", 0)), "scenario", step)
        k = 0
        while k * self.tick <= duration:
            self._push(k * self.tick, "tick")
            k += 1
        self._push(duration, "end")

        self.bridge.open()
        wall0 = time.monotonic()
        try:
            while self._heap:
                t, _, _, kind, data = heapq.heappop(self._heap)
                if self.bridge.realtime:
                    delay = t - (time.monotonic() - wall0)
                    if delay > 0:
                        time.sleep(delay)
                self._flush_bus(t)
                if kind == "end":
                    break
                if kind == "cyclic":
                    st = data
                    if st.active:
                        self._queue(st, t)
                        st.sent += 1
                        self._push(t + st.spec.cycle_ms / 1000.0, "cyclic", st)
                    else:
                        st.scheduled = False
                elif kind == "repeat":
                    st, remaining = data
                    self._queue(st, t)
                    if remaining > 0:
                        gap = (st.spec.fast_cycle_ms or st.spec.cycle_ms or 10) / 1000.0
                        self._push(t + gap, "repeat", (st, remaining - 1))
                elif kind == "scenario":
                    self._apply(data, t)
                elif kind == "tick":
                    for fr in self.bridge.step(t):
                        self._on_rx(fr)
                    self._check_timeouts(t)
            self._flush_bus(duration + 1e-9)
        finally:
            self.bridge.close()
            self._asc_f.write("End TriggerBlock\n")
            self._asc_f.close()
            csv_f.close()

        summary = self._summary(duration)
        with open(os.path.join(self.out_dir, "events.json"), "w", encoding="utf-8") as f:
            json.dump(self.events, f, indent=2, ensure_ascii=False)
        with open(os.path.join(self.out_dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2, ensure_ascii=False)
        with open(os.path.join(self.out_dir, "communication_model.json"), "w", encoding="utf-8") as f:
            json.dump(self.m.to_dict(), f, indent=2, ensure_ascii=False)
        if getattr(self.bridge, "fw_log", None):
            with open(os.path.join(self.out_dir, "firmware.log"), "w", encoding="utf-8") as f:
                f.write("\n".join(self.bridge.fw_log))
        return summary

    def _summary(self, duration: float) -> dict:
        dut_msgs = [sp.name for sp in self.m.messages.values()
                    if sp.role == ROLE_DUT_TX and sp.periodic and sp.send_type != "IfActive"]
        errors = [e for e in self.events if e["type"] in ("error",)]
        verdict = "PASS"
        if errors or any(v["crc"] or v["counter"] for v in self.e2e_errors.values()) or self.rx_timeout:
            verdict = "FAIL"
        return {
            "model": self.m.summary(),
            "run": {
                "duration_s": duration, "bridge": type(self.bridge).__name__, "e2e_profile": self.e2e_profile,
                "frames_tx": sum(self.stats_tx.values()), "frames_rx": sum(self.stats_rx.values()),
                "messages_simulated": len(self.tx),
                "messages_sent": len(self.stats_tx),
                "measured_bus_load_pct": round(self.busy_time / duration * 100, 2) if duration else 0,
                "dut_monitored": self.monitor_dut,
                "dut_cyclic_messages_expected": len(dut_msgs),
                "dut_cyclic_messages_received": sum(1 for n in dut_msgs if self.stats_rx.get(n)),
                "dut_in_timeout_at_end": sorted(self.rx_timeout),
                "e2e_errors": {k: v for k, v in self.e2e_errors.items() if v["crc"] or v["counter"]},
                "unknown_ids_rx": dict(self.unknown_rx),
                "scenario_errors": errors,
                "warnings": [e for e in self.events if e["type"] == "warning"],
                "verdict_communication": verdict,
            },
            "tx_count": dict(sorted(self.stats_tx.items())),
            "rx_count": dict(sorted(self.stats_rx.items())),
        }


def _as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def run_simulation(dbc_path: str, dut: list[str] | str | None, scenario: dict | str | None = None,
                   out_dir: str = "sim_out", duration_s: float | None = None, bridge: Bridge | None = None,
                   **kw) -> dict:
    """Point d'entrée unique pour la plateforme (Lambda / ECS / API)."""
    if isinstance(dut, str):
        dut = [dut]
    sc = load_scenario(scenario) if isinstance(scenario, str) or scenario is None else scenario
    model = CommunicationModel.from_dbc(dbc_path, dut=dut or [])
    return Simulator(model, bridge, sc, out_dir, **kw).run(duration_s)
