#!/usr/bin/env python3
"""unified_runner.py — « Run tests » unifié : vidéo + test vector -> restbus (CAN) -> logiciel -> sorties CAN -> expected_*.

Pour chaque scénario :
  * le test vector devient des `set` du scénario restbus : les entrées du logiciel arrivent par CAN, émises par le restbus ;
  * chaque image de la vidéo est annoncée au firmware ({"cam": fichier}) à l'instant de la frame (l'image ne passe pas par le CAN) ;
  * le firmware (compilé -DVECU_CAN, un seul process par scénario, NVM neuve) répond par ses trames CAN ;
  * les sorties du logiciel sont relues sur le bus, échantillonnées à chaque frame, et comparées aux `expected_*`.

Le rapport par scénario a le même format que celui de video_runner_dma.py (passed, reason, expected, actual, frames_detail...)
avec en plus `communication` (verdict du restbus : cycles, timeouts, E2E...).

    python3 unified_runner.py --dbc input.dbc --firmware ./firmware_can_wrapper --videos inputs/ \
        --scenarios scenarios.json --out results/ --dut KECU
"""
import argparse, csv, json, os, sys, tempfile, time
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
for cand in (os.path.join(HERE, "..", "vendor"), os.path.join(HERE, "vendor"), "/app/vendor"):
    if os.path.isdir(os.path.join(cand, "restbus")):
        sys.path.insert(0, cand)
        break
from restbus.bridges import StdioBridge  # noqa: E402
from restbus.model import CommunicationModel  # noqa: E402
from restbus.simulator import Simulator  # noqa: E402

CAM_W, CAM_H, CAM_C = 320, 240, 3
META_KEYS = {"scenario", "name", "id", "test_category", "description", "_description", "requirement", "st_id", "type"}
TAIL_S = 0.2                      # temps simulé après la dernière frame, pour recevoir la réponse à cette frame


# ----------------------------------------------------------------------------- images
def frame_to_cam_bytes(frame, layout="matlab"):
    """Frame OpenCV (BGR uint8) -> float32 0..1 au format attendu par CamIf (identique à video_runner_dma, layout MATLAB)."""
    import cv2
    import numpy as np
    r = cv2.resize(frame, (CAM_W, CAM_H))
    r = cv2.cvtColor(r, cv2.COLOR_BGR2RGB)
    a = (r.astype("<f4") / 255.0).astype("<f4")                  # (H, W, C)
    if layout == "rowmajor":
        return a.tobytes()
    return np.ascontiguousarray(a.transpose(2, 1, 0)).tobytes()  # index = c*W*H + x*H + y


class VideoBridge(StdioBridge):
    """StdioBridge dont les images viennent de la vidéo : {"cam":"frame:K"} est remplacé par un fichier temporaire (image K)."""

    def __init__(self, command, video_path, tmp_dir, layout="matlab", **kw):
        super().__init__(command, **kw)
        import cv2
        self.cap = cv2.VideoCapture(video_path)
        self.tmp = os.path.join(tmp_dir, "cam_frame.f32")
        self.layout = layout
        self.next_k = 0

    def send_cam(self, ref: str):
        k = int(str(ref).split(":")[1]) if str(ref).startswith("frame:") else self.next_k
        while self.next_k <= k:                                   # lecture séquentielle de la vidéo
            ok, frame = self.cap.read()
            if not ok:
                return
            self.next_k += 1
        with open(self.tmp, "wb") as f:
            f.write(frame_to_cam_bytes(frame, self.layout))
        super().send_cam(self.tmp)

    def close(self):
        super().close()
        self.cap.release()


def find_video(videos_dir, scenario_name):
    for ext in (".mp4", ".avi", ".mov"):
        p = os.path.join(videos_dir, scenario_name + ext)
        if os.path.exists(p):
            return p
    if os.path.isdir(videos_dir):
        for f in sorted(os.listdir(videos_dir)):
            if f.lower().endswith((".mp4", ".avi", ".mov")):
                return os.path.join(videos_dir, f)
    return None


# ----------------------------------------------------------------------------- vitesse OCD (facultatif)
def profile_speed_at(profile, t_s, unit=""):
    import bisect
    ts, vs = profile["t"], profile["speed_kmh"]
    if t_s <= ts[0]:
        v = vs[0]
    elif t_s >= ts[-1]:
        v = vs[-1]
    else:
        i = bisect.bisect_right(ts, t_s)
        t0, t1, v0, v1 = ts[i - 1], ts[i], vs[i - 1], vs[i]
        v = v0 + (v1 - v0) * ((t_s - t0) / (t1 - t0) if t1 > t0 else 0.0)
    u = (unit or "").lower().replace(" ", "")
    return v / 3.6 if u in ("m/s", "mps") else (v / 1.609344 if u == "mph" else v)


# ----------------------------------------------------------------------------- comparaison
def _num(v):
    s = str(v).strip().lower()
    if s == "true":
        return 1.0
    if s == "false":
        return 0.0
    try:
        return float(s) if s != "" else None
    except ValueError:
        return None


def values_match(exp, act, factor=0.0):
    if act is None:
        return False
    e, a = _num(exp), _num(act)
    if e is not None and a is not None:
        tol = max(0.5 * (factor or 0.0), 1e-9) + 1e-9           # la valeur a été quantifiée par le DBC (facteur)
        return abs(e - a) <= tol
    return str(exp).strip().lower() == str(act).strip().lower()


def to_float(v):
    if isinstance(v, str):
        n = _num(v)
        return 0.0 if n is None else n
    return float(v)


# ----------------------------------------------------------------------------- un scénario
def run_scenario(name, tv, video, dbc, fw_cmd, out_dir, dut, profile=None, speed_ref=None, layout="matlab",
                 comm_gates_verdict=True):
    import cv2
    os.makedirs(out_dir, exist_ok=True)
    try:   # NVM neuve pour chaque scénario : sinon les DTC et compteurs du scénario précédent sont restaurés au démarrage
        os.remove("/tmp/nvm_store.bin")
    except OSError:
        pass
    cap = cv2.VideoCapture(video)
    if not cap.isOpened():
        return fail_report(name, tv, f"Vidéo illisible : {video}")
    nframes = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    cap.release()
    if nframes <= 0:
        return fail_report(name, tv, f"Vidéo vide : {video}")

    model = CommunicationModel.from_dbc(dbc, dut=dut if isinstance(dut, list) else [dut])

    # --- entrées : le test vector -> `set` à t=0 (signaux du DBC) ---
    sets, unmapped = {}, []
    for k, v in tv.items():
        if k.startswith("expected_") or k in META_KEYS or k.startswith("_"):
            continue
        try:
            model.resolve_signal(k)
        except KeyError:
            unmapped.append(k)
            continue
        sets[k] = to_float(v)
    steps = [{"t": 0.0, "set": sets}] if sets else []

    # --- vitesse dynamique (OCD) : une valeur par frame ---
    spd = None
    if profile and "error" not in profile:
        spd = speed_ref or next((k for k in sets if "speed" in k.lower()), None)
        if spd:
            for k in range(nframes):
                steps.append({"t": round(k / fps, 6), "set": {spd: round(profile_speed_at(profile, k / fps), 3)}})

    # --- une image par frame vidéo ---
    for k in range(nframes):
        steps.append({"t": round(k / fps, 6), "cam": f"frame:{k}"})
    duration = nframes / fps + TAIL_S

    with tempfile.TemporaryDirectory(prefix="cam_") as tmp:
        bridge = VideoBridge(fw_cmd, video, tmp, layout=layout, tick_timeout_s=20)
        sim = Simulator(model, bridge, {"duration_s": duration, "steps": steps}, out_dir)
        t0 = time.time()
        summary = sim.run(duration)
        wall = time.time() - t0

    comm = summary.get("run", {}).get("verdict_communication")
    fw_log = "\n".join(getattr(bridge, "fw_log", []))

    # --- sorties du logiciel : historique des signaux reçus du DUT ---
    hist, factor = {}, {}
    with open(os.path.join(out_dir, "signals.csv"), encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["dir"] == "Rx":
                hist.setdefault(r["signal"], []).append((float(r["time_s"]), r["physical"]))
    for sp in model.messages.values():
        for sn, c in sp.codec.signals.items():
            factor.setdefault(sn, getattr(c.sig, "factor", 0.0))

    def _fl(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    series_out = {s: [[round(ts, 4), _fl(v)] for ts, v in pts if _fl(v) is not None] for s, pts in hist.items()}

    def value_at(sig, t):
        v = None
        for ts, val in hist.get(sig, []):
            if ts <= t:
                v = val
            else:
                break
        return v

    expected = {k[len("expected_"):]: v for k, v in tv.items() if k.startswith("expected_")}
    frames_detail, per_sig = [], {s: [] for s in hist}
    for k in range(nframes):
        t_k = k / fps
        t_s = t_k + 1.0 / fps                                    # état en fin de frame : la réponse à l'image k est arrivée
        outs = {}
        for s in hist:
            v = value_at(s, t_s)
            outs[s] = None if v is None else (float(v) if _num(v) is not None else v)
            if v is not None:
                per_sig[s].append(str(float(v)) if _num(v) is not None else str(v))
        mism = [n for n, e in expected.items() if not values_match(e, outs.get(n), factor.get(n, 0.0))]
        d = {"t_s": round(t_k, 3), "frame": k + 1, "outputs": outs, "match": not mism, "mismatches": mism}
        if spd and profile:
            d["speed_input"] = round(profile_speed_at(profile, t_k), 3)
        frames_detail.append(d)

    actual = {s: Counter(v).most_common(1)[0][0] for s, v in per_sig.items() if v}
    mismatches = []
    for n, e in expected.items():
        a = actual.get(n)
        if not values_match(e, a, factor.get(n, 0.0)):
            mismatches.append(f"{n}: expected={e} actual={a}")
    expected_ok = not mismatches
    comm_ok = (comm == "PASS")
    passed = expected_ok and (comm_ok or not comm_gates_verdict)
    reasons = list(mismatches)
    if not comm_ok:
        reasons.append(f"communication CAN: {comm}")
    if not expected:
        reasons.insert(0, "aucune sortie attendue (expected_*) dans ce test vector")
    report = {
        "scenario_name": name, "total_frames": nframes, "passed": passed,
        "reason": "PASS" if passed else " | ".join(reasons),
        "expected": expected, "actual": actual,
        "test_vector": {k: v for k, v in tv.items() if not k.startswith("expected_")},
        "description": tv.get("_description") or tv.get("description") or "",
        "frames_detail": frames_detail, "status": "DONE",
        "mode": "can_unified",
        "communication": communication_block(summary, model, sets, sim.cam_count, wall, unmapped, spd, series_out),
        "firmware_log_tail": fw_log[-1500:],
    }
    return report


def communication_block(summary, model, sets, cam_images, wall, unmapped, speed_signal=None, series=None):
    """Ce que la plateforme affiche pour montrer la communication restbus <-> logiciel."""
    run, mod = summary.get("run", {}), summary.get("model", {})
    return {
        "verdict": run.get("verdict_communication"),
        "from_nodes": mod.get("simulated_nodes", []), "dut": mod.get("dut", []),
        "frames_tx": run.get("frames_tx"), "frames_rx": run.get("frames_rx"),
        "tx_count": summary.get("tx_count", {}), "rx_count": summary.get("rx_count", {}),
        "inputs_sent": sets, "speed_signal_dynamic": speed_signal,
        "cam_images": cam_images, "duration_s": round(run.get("duration_s") or 0, 2),
        "bus_load_pct": run.get("measured_bus_load_pct"), "wall_s": round(wall, 1),
        "dut_cyclic_expected": run.get("dut_cyclic_messages_expected"),
        "dut_cyclic_received": run.get("dut_cyclic_messages_received"),
        "timeouts": run.get("dut_in_timeout_at_end", []), "e2e_errors": run.get("e2e_errors", {}),
        "unknown_ids": run.get("unknown_ids_rx", {}), "warnings": [w.get("text") for w in run.get("warnings", [])],
        "unmapped_inputs": unmapped,
        "series": series or {},     # sorties du logiciel dans le temps : {signal: [[t_s, valeur], ...]} (changements de valeur)
    }


def fail_report(name, tv, reason):
    return {"scenario_name": name, "total_frames": 0, "passed": False, "reason": reason,
            "expected": {k[9:]: v for k, v in tv.items() if k.startswith("expected_")}, "actual": {},
            "frames_detail": [], "status": "DONE", "mode": "can_unified"}


def run_all(dbc, firmware, videos, scenarios, out, dut="KECU", profiles=None, layout="matlab", on_result=None):
    """Exécute tous les scénarios (un firmware neuf par scénario). Retourne {nom: rapport}."""
    profiles = profiles or {}
    results = {}
    for i, sc in enumerate(scenarios):
        name = sc.get("name", f"scenario_{i}")
        tv = sc.get("test_vector", {})
        video = find_video(videos, name)
        if not video:
            results[name] = fail_report(name, tv, "Vidéo introuvable")
        else:
            try:
                results[name] = run_scenario(name, tv, video, dbc, [os.path.abspath(firmware)], os.path.join(out, name),
                                             dut, profiles.get(name), layout=layout)
            except Exception as e:  # un scénario en erreur ne doit pas faire perdre les autres
                import traceback
                traceback.print_exc()
                results[name] = fail_report(name, tv, f"Exception runtime : {type(e).__name__}: {e}")
        r = results[name]
        print(f"[{'PASS' if r['passed'] else 'FAIL'}] {name} — {r['reason']}", flush=True)
        if on_result:
            on_result(name, r)
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dbc", required=True)
    ap.add_argument("--firmware", required=True)
    ap.add_argument("--videos", required=True)
    ap.add_argument("--scenarios", required=True, help='JSON : {"scenarios":[{"name":..,"test_vector":{..}}]} ou liste')
    ap.add_argument("--out", required=True)
    ap.add_argument("--dut", default="KECU")
    ap.add_argument("--profiles", help="JSON {scenario: {t:[..], speed_kmh:[..]}} (dynamique véhicule OCD)")
    ap.add_argument("--layout", default=os.environ.get("IMAGE_LAYOUT", "matlab"))
    a = ap.parse_args()

    data = json.load(open(a.scenarios, encoding="utf-8"))
    scenarios = data.get("scenarios", data) if isinstance(data, dict) else data
    profiles = json.load(open(a.profiles, encoding="utf-8")) if a.profiles else {}
    os.makedirs(a.out, exist_ok=True)

    def save(name, r):
        json.dump(r, open(os.path.join(a.out, name + ".json"), "w", encoding="utf-8"), indent=2, ensure_ascii=False)

    results = run_all(a.dbc, a.firmware, a.videos, scenarios, a.out, a.dut, profiles, a.layout, on_result=save)
    json.dump({"scenarios": results, "mode": "can_unified"}, open(os.path.join(a.out, "global_report.json"), "w", encoding="utf-8"),
              indent=2, ensure_ascii=False)
    return 0 if all(r["passed"] for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
