"""
Lambda vecu-can-model — « Lire et comprendre » le fichier de communication CAN.

Routes (API Gateway REST, autorisateur Cognito) :
  POST /projects/{id}/can/upload-url   -> URL présignée pour déposer le DBC ({"kind":"dbc"}) ou une KMatrix .xlsx ({"kind":"kmatrix"})
  POST /projects/{id}/can/parse        -> lit le DBC (génère la KMatrix) ou la KMatrix importée ; aperçu, modèle, catalogue
  GET  /projects/{id}/can/kmatrix      -> KMatrix : lien de téléchargement + aperçu (JSON) pour l'afficher
  GET  /projects/{id}/can/model        -> résumé + catalogue des signaux (pour l'éditeur de scénario)
  PUT  /projects/{id}/can/scenario     -> enregistre le scénario (validé contre le modèle)
  GET  /projects/{id}/can/scenario     -> relit le scénario
"""
import json
import os
import tempfile
import traceback

import fast_openpyxl  # noqa: F401  (écriture Excel ~40 % plus rapide : parse < 29 s, limite d'API Gateway)
from common import (BUCKET, SIGNALS_TABLE, body_of, check_access, ddb, exists, get_json, k_catalog, k_dbc,
                    k_kmatrix, k_kmatrix_in, pick_source, k_model, k_preview, k_scenario, presign_get, project_id, put_json, resp, s3,
                    update_project)
from restbus import CommunicationModel
from restbus.dbc_parser import parse_dbc
from restbus.kmatrix_loader import load_kmatrix

MAX_DBC_MB = int(os.environ.get("MAX_DBC_MB", "20"))
VALID_ACTIONS = {"set", "ramp", "fault", "activate", "deactivate", "send"}
VALID_FAULTS = {"stop", "resume", "ok", "bad_crc", "freeze_counter"}


def handler(event, context):
    try:
        method = event.get("httpMethod", "GET")
        path = event.get("resource") or event.get("path", "")
        if method == "OPTIONS":
            return resp(200, {})
        pid = project_id(event)
        denied = check_access(event, pid)
        if denied:
            return denied
        if path.endswith("/can/upload-url") and method == "POST":
            return upload_url(pid, body_of(event))
        if path.endswith("/can/parse") and method == "POST":
            return parse(pid, body_of(event))
        if path.endswith("/can/model") and method == "GET":
            return get_model(pid)
        if path.endswith("/can/kmatrix") and method == "GET":
            return get_kmatrix(pid)
        if path.endswith("/can/scenario") and method == "PUT":
            return save_scenario(pid, body_of(event))
        if path.endswith("/can/scenario") and method == "GET":
            if not exists(k_scenario(pid)):
                return resp(404, {"error": "No scenario saved for this project"})
            return resp(200, get_json(k_scenario(pid)))
        return resp(404, {"error": f"Route inconnue : {method} {path}"})
    except ValueError as e:
        return resp(400, {"error": str(e)})
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return resp(500, {"error": f"Erreur interne : {e}"})


# --------------------------------------------------------------------------- #
def upload_url(pid, body=None):
    kind = (body or {}).get("kind", "dbc")
    if kind not in ("dbc", "kmatrix"):
        raise ValueError("'kind' doit valoir 'dbc' ou 'kmatrix'")
    key = k_kmatrix_in(pid) if kind == "kmatrix" else k_dbc(pid)
    url = s3.generate_presigned_post(
        Bucket=BUCKET, Key=key,
        Conditions=[["content-length-range", 1, MAX_DBC_MB * 1024 * 1024]], ExpiresIn=900)
    return resp(200, {"upload": url, "key": key, "kind": kind, "max_mb": MAX_DBC_MB})


def _load_model(pid, dut):
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "input.dbc")
    s3.download_file(BUCKET, k_dbc(pid), path)
    net = parse_dbc(path)
    if isinstance(net.attributes.get("DBName"), str) and net.attributes["DBName"]:
        net.name = net.attributes["DBName"]
    return net, CommunicationModel(net, dut=dut), path, tmp


def _load_kmatrix_input(pid):
    """KMatrix importée : on la relit avec le même chargeur que la simulation. Toute erreur -> 400 lisible."""
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "KMatrix.xlsx")
    s3.download_file(BUCKET, k_kmatrix_in(pid), path)
    with open(path, "rb") as fh:
        if fh.read(2) != b"PK":        # un .xlsx est une archive zip
            raise ValueError("The imported file is not an Excel workbook (.xlsx)")
    try:
        net = load_kmatrix(path)
    except ValueError as e:
        raise ValueError(str(e).replace(path, "KMatrix")) from e
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"KMatrix illisible : {e}") from e
    if not net.messages:
        raise ValueError("La KMatrix ne contient aucun message")
    if not net.nodes:
        raise ValueError("The KMatrix has no node column (S / E) after 'Signal Comment'")
    bad = [m.name for m in net.messages.values() if not m.signals]
    warn = [f"Message sans signal : {n}" for n in bad[:20]]
    return net, path, tmp, warn


def parse(pid, body):
    source = pick_source(pid, body.get("source"))
    if not source:
        return resp(400, {"error": "No file uploaded (DBC or KMatrix): call /can/upload-url first"})
    dut = body.get("dut") or []
    dut = [dut] if isinstance(dut, str) else dut
    extra_warn = []
    if source == "dbc":
        net, model, path, tmp = _load_model(pid, [])
    else:
        net, path, tmp, extra_warn = _load_kmatrix_input(pid)
        model = CommunicationModel(net, dut=[])
    nodes = list(net.nodes)
    bad = [d for d in dut if d not in nodes]
    if bad:
        return resp(400, {"error": f"Nœud(s) inconnu(s) : {bad}", "nodes": nodes})
    if dut:
        model = CommunicationModel(net, dut=dut)

    full = model.to_dict()
    put_json(k_model(pid), full)
    catalog = build_catalog(model)
    put_json(k_catalog(pid), catalog)

    if source == "dbc":
        km_path = make_kmatrix(path, tmp, pid)
        if not km_path:
            return resp(500, {"error": "The KMatrix could not be generated from this DBC (see logs)"})
    else:
        km_path = path
        s3.upload_file(km_path, BUCKET, k_kmatrix(pid), ExtraArgs={
            "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})
        if not any(m["e2e"]["crc"] for m in full["messages"]):
            extra_warn.append("No E2E protection (CRC / counter) detected in this KMatrix: "
                              "frames will be sent without CRC or counter")
        if not any(m["cycle_ms"] for m in full["messages"]):
            extra_warn.append("No transmission cycle defined: 'Cycle Time [ms]' column is empty")
    preview = build_preview(km_path)
    put_json(k_preview(pid), preview)
    warnings = (extra_warn + [w for w in net.warnings])[:50]
    if SIGNALS_TABLE:
        write_signals(pid, model, "DBC" if source == "dbc" else "KMATRIX")

    s = full["summary"]
    update_project(pid, can_network=s["network"], can_nodes=nodes, can_dut=dut, can_source=source.upper(),
                   can_messages=str(s["messages_total"]), can_signals=str(s["signals_total"]), can_status="MODEL_READY")
    return resp(200, {
        "summary": s, "source": source, "nodes": nodes, "warnings": warnings,
        "messages": [{"name": m["name"], "id_hex": m["id_hex"], "tx": m["transmitters"], "rx": m["receivers"],
                      "cycle_ms": m["cycle_ms"], "dlc": m["dlc"], "signals": len(m["signals"]),
                      "e2e": bool(m["e2e"]["crc"])} for m in full["messages"]],
        "kmatrix_url": presign_get(k_kmatrix(pid)),
        "kmatrix_preview_url": presign_get(k_preview(pid)),
        "checks": preview.get("checks", []),
    })


def build_catalog(model):
    """Liste compacte des signaux pour l'éditeur de scénario (autocomplétion, unités, libellés)."""
    out = []
    for sp in sorted(model.messages.values(), key=lambda x: x.can_id):
        e2e = {x.name for x in (sp.e2e.crc_signal, sp.e2e.counter_signal) if x}
        for s in sp.msg.signals:
            if s.name in e2e:
                continue
            out.append({"m": sp.name, "s": s.name, "tx": sp.transmitters[0] if sp.transmitters else "",
                        "u": s.unit, "min": s.minimum, "max": s.maximum, "f": s.factor, "o": s.offset,
                        "vt": list(s.values.values())[:40]})
    return {"network": model.net.name, "nodes": list(model.net.nodes), "signals": out}


def make_kmatrix(dbc_path, tmp, pid):
    """DBC -> Excel (script 1) -> KMatrix (script 2). Retourne le chemin local de la KMatrix, ou None."""
    try:
        import dbc_to_excel
        import excel_to_kmatrix
        db_x = os.path.join(tmp, "db.xlsx")
        km = os.path.join(tmp, "KMatrix.xlsx")
        dbc_to_excel.main([dbc_path, "-o", db_x])
        excel_to_kmatrix.main([db_x, "-o", km, "--no-layout"])
        s3.upload_file(km, BUCKET, k_kmatrix(pid), ExtraArgs={
            "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})
        return km
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return None


def build_preview(km_path):
    """Relit la KMatrix générée (porte B) et en fait un aperçu JSON affichable dans la plateforme."""
    from openpyxl import load_workbook
    from restbus.kmatrix_loader import load_kmatrix
    net = load_kmatrix(km_path)
    model = CommunicationModel(net)
    msgs = []
    for sp in sorted(model.messages.values(), key=lambda x: x.can_id):
        crc = sp.e2e.crc_signal.name if sp.e2e.crc_signal else None
        ctr = sp.e2e.counter_signal.name if sp.e2e.counter_signal else None
        msgs.append({
            "name": sp.name, "id_hex": f"0x{sp.can_id:X}", "dlc": sp.msg.dlc, "tx": sp.transmitters,
            "rx": sp.receivers, "cycle_ms": sp.cycle_ms, "send_type": sp.send_type,
            "signals": [{"n": s.name, "start": s.start_bit, "len": s.length, "order": s.byte_order,
                         "signed": s.is_signed, "factor": s.factor, "offset": s.offset, "min": s.minimum,
                         "max": s.maximum, "unit": s.unit, "send_type": s.attributes.get("GenSigSendType", ""),
                         "values": {str(k): v for k, v in s.values.items()},
                         "role": "CRC" if s.name == crc else "Compteur" if s.name == ctr else ""}
                        for s in sp.msg.signals]})
    checks = []
    try:
        wb = load_workbook(km_path, read_only=True, data_only=True)
        if "Checks" in wb.sheetnames:
            rows = wb["Checks"].iter_rows(values_only=True)
            head = next(rows)
            checks = [dict(zip(head, r)) for r in rows if r and r[0] in ("Error", "Warning")][:200]
        wb.close()
    except Exception:  # noqa: BLE001
        pass
    return {"network": net.name, "nodes": list(net.nodes), "messages": msgs, "checks": checks,
            "signals_total": sum(len(m["signals"]) for m in msgs)}


def get_kmatrix(pid):
    if not exists(k_kmatrix(pid)):
        return resp(404, {"error": "KMatrix not found: upload a DBC or a KMatrix, then call /can/parse"})
    return resp(200, {"kmatrix_url": presign_get(k_kmatrix(pid)),
                      "kmatrix_preview_url": presign_get(k_preview(pid)) if exists(k_preview(pid)) else None})


def write_signals(pid, model, source="DBC"):
    """Optionnel : alimente vecu-signals (même table que parse-arxml) — adapter les clés au schéma."""
    table = ddb.Table(SIGNALS_TABLE)
    with table.batch_writer(overwrite_by_pkeys=["project_id", "signal_key"]) as bw:
        for sp in model.messages.values():
            for s in sp.msg.signals:
                bw.put_item(Item={"project_id": pid, "signal_key": f"CAN#{sp.name}#{s.name}", "source": source,
                                  "message": sp.name, "signal": s.name, "unit": s.unit,
                                  "factor": str(s.factor), "offset": str(s.offset),
                                  "min": str(s.minimum), "max": str(s.maximum),
                                  "transmitter": ",".join(sp.transmitters), "receivers": ",".join(sp.receivers)})


def get_model(pid):
    if not exists(k_model(pid)):
        return resp(404, {"error": "Model not found: call /can/parse after uploading the DBC"})
    model = get_json(k_model(pid))
    return resp(200, {"summary": model["summary"], "catalog_url": presign_get(k_catalog(pid)),
                      "kmatrix_url": presign_get(k_kmatrix(pid)) if exists(k_kmatrix(pid)) else None})


def save_scenario(pid, sc):
    """Valide la forme du scénario et les noms de signaux avant de l'enregistrer."""
    if not isinstance(sc, dict) or not isinstance(sc.get("steps"), list):
        raise ValueError('Format attendu : {"duration_s": 5, "steps": [{"t": 0, "set": {...}}, ...]}')
    if len(sc["steps"]) > 2000:
        raise ValueError("Scenario too long (2000 steps maximum)")
    dur = float(sc.get("duration_s", 5))
    if not 0 < dur <= 600:
        raise ValueError("duration_s must be between 0 and 600 seconds")
    names, ambiguous = set(), {}
    if exists(k_catalog(pid)):
        cat = get_json(k_catalog(pid))
        names = {c["s"] for c in cat["signals"]} | {f"{c['m']}.{c['s']}" for c in cat["signals"]} | \
                {c["m"] for c in cat["signals"]}
        where = {}
        for c in cat["signals"]:
            where.setdefault(c["s"], []).append(c["m"])
        ambiguous = {k: v for k, v in where.items() if len(v) > 1}
    errors = []
    for i, st in enumerate(sc["steps"]):
        try:
            t = float(st.get("t"))
        except (TypeError, ValueError):
            errors.append(f"step {i + 1}: 't' time missing or invalid")
            continue
        if t < 0 or t > dur:
            errors.append(f"step {i + 1}: t={t} outside [0, {dur}]")
        acts = [k for k in st if k in VALID_ACTIONS]
        if not acts:
            errors.append(f"step {i + 1}: no action ({', '.join(sorted(VALID_ACTIONS))})")
        for k in ("set", "ramp"):
            for ref in (st.get(k) or {}):
                if names and ref not in names:
                    errors.append(f"step {i + 1}: unknown signal '{ref}'")
                elif ref in ambiguous:
                    errors.append(f"step {i + 1}: '{ref}' exists in {ambiguous[ref]} — write Message.{ref}")
        for ref, mode in (st.get("fault") or {}).items():
            if mode not in VALID_FAULTS:
                errors.append(f"step {i + 1}: unknown fault '{mode}' ({', '.join(sorted(VALID_FAULTS))})")
            if names and ref != "*" and ref not in names:
                errors.append(f"step {i + 1}: unknown message '{ref}'")
    if errors:
        return resp(400, {"error": "Invalid scenario", "details": errors[:50]})
    put_json(k_scenario(pid), sc)
    return resp(200, {"saved": True, "steps": len(sc["steps"]), "duration_s": dur})
