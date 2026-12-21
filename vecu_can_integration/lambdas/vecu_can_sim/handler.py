"""
Lambda vecu-can-sim — « Simuler et montrer ».

Routes :
  POST /projects/{id}/can/simulate   {mode, dut, messages, duration_s, title}
       mode "emulated" (défaut) : tous les nœuds émulés depuis le DBC, exécuté ici (quelques secondes)
       mode "firmware"          : le DUT est le vrai firmware -> tâche ECS Fargate (conteneur can-sim)
       mode "test"              : « Run tests » unifié {dut, scenarios:[{name,test_vector}], vehicle?} : vidéo + test vector
                                  -> restbus (CAN) -> firmware -> sorties CAN comparées aux expected_* (tâche ECS)
  POST /projects/{id}/can/dashboard  {messages?, duration_s?, title?}
       -> génère le dashboard (page interactive) À PARTIR DE LA KMATRIX du projet
  GET  /projects/{id}/can/dashboard  -> dernier dashboard généré (lien)
  GET  /projects/{id}/can/runs                 -> liste des exécutions
  GET  /projects/{id}/can/runs/{run}           -> statut, verdict, URLs (page HTML, trace.asc, summary.json)
"""
import json
import os
import tempfile
import traceback

import boto3

from common import (BUCKET, body_of, check_access, exists, get_json, k_dash, k_dbc, k_kmatrix, pick_source, k_run,
                    k_runs_prefix, k_scenario, new_run_id, presign_get, project_id, put_json, resp, s3,
                    update_project)

ECS_CLUSTER = os.environ.get("ECS_CLUSTER", "")
ECS_TASK_DEF = os.environ.get("ECS_TASK_DEF", "")
ECS_SUBNETS = [x for x in os.environ.get("ECS_SUBNETS", "").split(",") if x]
ECS_SG = [x for x in os.environ.get("ECS_SECURITY_GROUPS", "").split(",") if x]
ECS_CONTAINER = os.environ.get("ECS_CONTAINER", "can-sim")
ECS_PUBLIC_IP = "ENABLED" if os.environ.get("ECS_ASSIGN_PUBLIC_IP", "false").lower() == "true" else "DISABLED"
MAX_LAMBDA_DURATION_S = float(os.environ.get("MAX_LAMBDA_SIM_S", "30"))


def handler(event, context):
    try:
        method = event.get("httpMethod", "GET")
        if method == "OPTIONS":
            return resp(200, {})
        pid = project_id(event)
        denied = check_access(event, pid)
        if denied:
            return denied
        path = event.get("resource") or event.get("path", "")
        run = (event.get("pathParameters") or {}).get("run")
        if path.endswith("/can/dashboard") and method == "POST":
            return make_dashboard(pid, body_of(event))
        if path.endswith("/can/dashboard") and method == "GET":
            return last_dashboard(pid)
        if path.endswith("/can/simulate") and method == "POST":
            return simulate(pid, body_of(event), context)
        if path.endswith("/can/runs") and method == "GET":
            return list_runs(pid)
        if run and method == "GET":
            return get_run(pid, run)
        return resp(404, {"error": f"Route inconnue : {method} {path}"})
    except ValueError as e:
        return resp(400, {"error": str(e)})
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return resp(500, {"error": f"Erreur interne : {e}"})


def _status(pid, rid, **kw):
    key = k_run(pid, rid, "status.json")
    cur = get_json(key) if exists(key) else {}
    cur.update(kw)
    put_json(key, cur)
    return cur


def simulate(pid, body, context):
    if not pick_source(pid, None):
        return resp(400, {"error": "No DBC or KMatrix for this project"})
    mode = body.get("mode", "emulated")
    dut = body.get("dut") or []
    dut = [dut] if isinstance(dut, str) else dut
    if mode == "test":
        return simulate_tests(pid, body, dut)
    messages = body.get("messages") or None
    if messages and len(messages) > 300:
        raise ValueError("300 messages maximum par visualisation")
    scenario = body.get("scenario")
    if scenario is None and exists(k_scenario(pid)):
        scenario = get_json(k_scenario(pid))
    scenario = scenario or {"steps": []}
    duration = float(body.get("duration_s") or scenario.get("duration_s") or 5)
    if not 0 < duration <= 600:
        raise ValueError("duration_s must be between 0 and 600 seconds")
    rid = new_run_id()
    params = {"mode": mode, "dut": dut, "messages": messages, "duration_s": duration,
              "title": body.get("title"), "scenario": scenario}
    put_json(k_run(pid, rid, "request.json"), params)

    if mode == "firmware":
        if not dut:
            raise ValueError("Firmware mode requires 'dut' (node played by the firmware, e.g. KECU)")
        if not (ECS_CLUSTER and ECS_TASK_DEF):
            return resp(501, {"error": "Firmware execution not configured (ECS_CLUSTER / ECS_TASK_DEF)"})
        r = boto3.client("ecs").run_task(
            cluster=ECS_CLUSTER, taskDefinition=ECS_TASK_DEF, launchType="FARGATE", count=1,
            networkConfiguration={"awsvpcConfiguration": {"subnets": ECS_SUBNETS, "securityGroups": ECS_SG,
                                                          "assignPublicIp": ECS_PUBLIC_IP}},
            overrides={"containerOverrides": [{"name": ECS_CONTAINER, "environment": [
                {"name": "PROJECT_ID", "value": pid}, {"name": "RUN_ID", "value": rid}]}]})
        if r.get("failures"):
            _status(pid, rid, state="FAILED", error=str(r["failures"]))
            return resp(502, {"error": "ECS launch rejected", "details": r["failures"]})
        _status(pid, rid, state="RUNNING", mode=mode, task=r["tasks"][0]["taskArn"])
        update_project(pid, can_last_run=rid, can_status="RUNNING")
        return resp(202, {"run_id": rid, "state": "RUNNING"})

    # mode émulé : exécution directe dans la Lambda
    if duration > MAX_LAMBDA_DURATION_S:
        raise ValueError(f"In emulated mode, {MAX_LAMBDA_DURATION_S:.0f} s maximum (use firmware/ECS mode)")
    _status(pid, rid, state="RUNNING", mode=mode)
    try:
        result = run_and_upload(pid, rid, params)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _status(pid, rid, state="FAILED", error=str(e))
        update_project(pid, can_last_run=rid, can_status="FAILED")
        return resp(500, {"run_id": rid, "error": f"Simulation impossible : {e}"})
    return resp(200, get_run_payload(pid, rid))


PREVIEW_LAMBDA = os.environ.get("PREVIEW_LAMBDA", "")


def _vehicle_profiles(pid, rid, scenarios, body_vehicle):
    """Profils de vitesse OCD par scénario (même logique que /run). Retourne (clé S3 | '', note)."""
    if not PREVIEW_LAMBDA:
        return "", "vehicle dynamics not applied (PREVIEW_LAMBDA not configured)"
    vehicle = None
    try:
        vehicle = json.loads(s3.get_object(Bucket=BUCKET, Key=f"projects/{pid}/vehicle.json")["Body"].read())
    except Exception:  # noqa: BLE001
        if isinstance(body_vehicle, dict) and len(json.dumps(body_vehicle)) < 20000:
            vehicle = body_vehicle
    if not isinstance(vehicle, dict) or vehicle.get("enabled") is False:
        return "", ""
    from concurrent.futures import ThreadPoolExecutor
    lam = boto3.client("lambda")

    def one(sc):
        try:
            out = json.loads(lam.invoke(FunctionName=PREVIEW_LAMBDA, InvocationType="RequestResponse", Payload=json.dumps(
                {"action": "profile", "vehicle": vehicle, "test_case": sc.get("test_vector", {})}).encode())["Payload"].read())
            return sc["name"], (out["profile"] if out.get("ok") else {"error": out.get("error", "unknown error")})
        except Exception as e:  # noqa: BLE001
            return sc["name"], {"error": f"{type(e).__name__}: {e}"}

    with ThreadPoolExecutor(max_workers=10) as ex:
        profiles = dict(ex.map(one, scenarios))
    key = k_run(pid, rid, "vehicle_profiles.json")
    put_json(key, profiles)
    ok = sum(1 for v in profiles.values() if "error" not in v)
    return key, f"vehicle dynamics: {ok}/{len(profiles)} profile(s) computed"


def simulate_tests(pid, body, dut):
    """« Run tests » unifié : une tâche ECS exécute tous les scénarios (vidéo + test vector) via restbus + firmware CAN."""
    if not dut:
        raise ValueError("Test mode requires 'dut' (node played by the firmware, e.g. KECU)")
    scenarios = body.get("scenarios") or []
    if not isinstance(scenarios, list) or not scenarios or len(scenarios) > 200:
        raise ValueError("'scenarios' must be a list of 1 to 200 items {name, test_vector}")
    for sc in scenarios:
        n = str(sc.get("name", ""))
        if not n or "/" in n or ".." in n or not isinstance(sc.get("test_vector", {}), dict):
            raise ValueError(f"Invalid scenario: {n!r}")
    if not (ECS_CLUSTER and ECS_TASK_DEF):
        return resp(501, {"error": "Firmware execution not configured (ECS_CLUSTER / ECS_TASK_DEF)"})
    rid = new_run_id()
    scenarios = [{"name": s["name"], "test_vector": s.get("test_vector", {})} for s in scenarios]
    try:
        profiles_key, note = _vehicle_profiles(pid, rid, scenarios, body.get("vehicle"))
    except Exception as e:  # noqa: BLE001
        profiles_key, note = "", f"vehicle dynamics not applied ({e})"
    put_json(k_run(pid, rid, "request.json"), {"mode": "test", "dut": dut, "scenarios": scenarios,
                                               "profiles_key": profiles_key})
    r = boto3.client("ecs").run_task(
        cluster=ECS_CLUSTER, taskDefinition=ECS_TASK_DEF, launchType="FARGATE", count=1,
        networkConfiguration={"awsvpcConfiguration": {"subnets": ECS_SUBNETS, "securityGroups": ECS_SG,
                                                      "assignPublicIp": ECS_PUBLIC_IP}},
        overrides={"containerOverrides": [{"name": ECS_CONTAINER, "environment": [
            {"name": "PROJECT_ID", "value": pid}, {"name": "RUN_ID", "value": rid}]}]})
    if r.get("failures"):
        _status(pid, rid, state="FAILED", mode="test", error=str(r["failures"]))
        return resp(502, {"error": "ECS launch rejected", "details": r["failures"]})
    _status(pid, rid, state="RUNNING", mode="test", task=r["tasks"][0]["taskArn"], scenarios=len(scenarios), note=note)
    update_project(pid, can_last_run=rid, can_status="RUNNING")
    return resp(202, {"run_id": rid, "state": "RUNNING", "scenarios": len(scenarios), "note": note})


def run_and_upload(pid, rid, params, fw_cmd=None):
    """Partagé avec le conteneur ECS : simule, écrit la page et les fichiers, met à jour les statuts."""
    from visualize_communication import generate

    tmp = tempfile.mkdtemp()
    # source du projet : DBC d'origine, ou KMatrix normalisée (import direct d'une KMatrix)
    from common import get_project
    from_km = (get_project(pid) or {}).get("can_source") == "KMATRIX"
    dbc = os.path.join(tmp, "input.xlsx" if from_km else "input.dbc")
    s3.download_file(BUCKET, k_kmatrix(pid) if from_km else k_dbc(pid), dbc)
    html = os.path.join(tmp, "communication.html")
    r = generate(dbc, html, scenario=params["scenario"], duration=params["duration_s"],
                 messages=params.get("messages"), dut=params["dut"] if fw_cmd else [], fw_cmd=fw_cmd,
                 title=params.get("title"), source_label="KMatrix du projet" if from_km else "DBC du projet")
    s3.upload_file(html, BUCKET, k_run(pid, rid, "communication.html"),
                   ExtraArgs={"ContentType": "text/html; charset=utf-8"})
    for name, ctype in (("trace.asc", "text/plain"), ("signals.csv", "text/csv"), ("events.json", "application/json")):
        f = os.path.join(r["work_dir"], name)
        if os.path.exists(f):
            s3.upload_file(f, BUCKET, k_run(pid, rid, name), ExtraArgs={"ContentType": ctype})
    fw_log = os.path.join(r["work_dir"], "firmware.log")
    if os.path.exists(fw_log):
        s3.upload_file(fw_log, BUCKET, k_run(pid, rid, "firmware.log"), ExtraArgs={"ContentType": "text/plain"})
    summary = {"run": r["run"], "model": r["model"], "frames": r["frames"], "messages": r["messages"]}
    put_json(k_run(pid, rid, "summary.json"), summary)
    verdict = r["run"]["verdict_communication"]
    _status(pid, rid, state="DONE", verdict=verdict, frames=r["frames"], duration_s=r["duration_s"])
    update_project(pid, can_last_run=rid, can_status="DONE", can_verdict=verdict)
    return r


def get_run_payload(pid, rid):
    st = get_json(k_run(pid, rid, "status.json")) if exists(k_run(pid, rid, "status.json")) else {}
    out = {"run_id": rid, **st}
    if st.get("state") == "DONE" and st.get("mode") == "test":
        out["report_url"] = presign_get(k_run(pid, rid, "test/global_report.json"), "application/json")
        req = get_json(k_run(pid, rid, "request.json"))
        out["scenario_files"] = {   # traces CAN de chaque scénario (liens temporaires)
            s["name"]: {"trace_url": presign_get(k_run(pid, rid, f"test/{s['name']}/trace.asc")),
                        "signals_url": presign_get(k_run(pid, rid, f"test/{s['name']}/signals.csv")),
                        "firmware_log_url": presign_get(k_run(pid, rid, f"test/{s['name']}/firmware.log"))}
            for s in req.get("scenarios", [])}
    elif st.get("state") == "DONE":
        out["viewer_url"] = presign_get(k_run(pid, rid, "communication.html"), "text/html; charset=utf-8")
        out["summary_url"] = presign_get(k_run(pid, rid, "summary.json"))
        for name, field in (("trace.asc", "trace_url"), ("signals.csv", "signals_url"), ("firmware.log", "firmware_log_url")):
            if exists(k_run(pid, rid, name)):
                out[field] = presign_get(k_run(pid, rid, name))
    return out


def get_run(pid, rid):
    if not exists(k_run(pid, rid, "request.json")):
        return resp(404, {"error": f"Run {rid} not found"})
    return resp(200, get_run_payload(pid, rid))


def list_runs(pid):
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=k_runs_prefix(pid), Delimiter="/")
    runs = sorted({p["Prefix"].rstrip("/").split("/")[-1] for page in pages for p in page.get("CommonPrefixes", [])},
                  reverse=True)[:50]
    out = []
    for rid in runs:
        st = get_json(k_run(pid, rid, "status.json")) if exists(k_run(pid, rid, "status.json")) else {}
        out.append({"run_id": rid, "state": st.get("state"), "verdict": st.get("verdict"), "mode": st.get("mode")})
    return resp(200, {"runs": out})


# --------------------------------------------------------------------------- #
#  Dashboard : KMatrix -> simulation (émulation, sans scénario) -> page interactive
# --------------------------------------------------------------------------- #
def make_dashboard(pid, body):
    from visualize_communication import generate

    if not exists(k_kmatrix(pid)):
        return resp(400, {"error": "No KMatrix for this project: upload a DBC or a KMatrix and run the analysis first"})
    messages = body.get("messages") or None
    if messages is not None and (not isinstance(messages, list) or len(messages) > 400):
        raise ValueError("'messages' must be a list (400 names maximum)")
    duration = float(body.get("duration_s") or 5)
    if not 0 < duration <= 60:
        raise ValueError("duration_s must be between 0 and 60 seconds")
    tmp = tempfile.mkdtemp()
    km = os.path.join(tmp, "KMatrix.xlsx")
    s3.download_file(BUCKET, k_kmatrix(pid), km)
    did = new_run_id()
    html = os.path.join(tmp, "dashboard.html")
    r = generate(km, html, scenario={"steps": []}, duration=duration, messages=messages,
                 title=body.get("title") or None, source_label="KMatrix du projet", include_frames=False)
    s3.upload_file(html, BUCKET, k_dash(pid, did, "dashboard.html"), ExtraArgs={"ContentType": "text/html; charset=utf-8"})
    info = {"dashboard_id": did, "messages": r["messages"], "frames": r["frames"], "duration_s": r["duration_s"],
            "bus_load_pct": r["run"]["measured_bus_load_pct"], "selection": messages}
    put_json(k_dash(pid, did, "info.json"), info)
    update_project(pid, can_last_dashboard=did, can_status="DASHBOARD_READY")
    return resp(200, {**info, "dashboard_url": presign_get(k_dash(pid, did, "dashboard.html"), "text/html; charset=utf-8")})


def last_dashboard(pid):
    from common import get_project
    did = (get_project(pid) or {}).get("can_last_dashboard")
    if not did or not exists(k_dash(pid, did, "dashboard.html")):
        return resp(404, {"error": "No dashboard generated for this project"})
    info = get_json(k_dash(pid, did, "info.json")) if exists(k_dash(pid, did, "info.json")) else {}
    return resp(200, {**info, "dashboard_url": presign_get(k_dash(pid, did, "dashboard.html"), "text/html; charset=utf-8")})
