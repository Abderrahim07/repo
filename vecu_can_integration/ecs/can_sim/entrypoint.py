#!/usr/bin/env python3
"""
Conteneur ECS « can-sim » — simulation avec le VRAI firmware (mode firmware).
Lancé par la Lambda vecu-can-sim avec PROJECT_ID et RUN_ID.

  1. lit la demande  s3://<bucket>/projects/<pid>/can/runs/<rid>/request.json
  2. télécharge le firmware compilé (écran Firmware Build) : FIRMWARE_KEY (modèle avec {pid})
  3. simule : la plateforme joue les autres nœuds, le firmware joue le DUT via stdin/stdout
  4. dépose page HTML, trace.asc, signals.csv, summary.json, firmware.log et met à jour les statuts

Mode "test" (« Run tests » unifié) : vidéo + test vector -> restbus (CAN) -> firmware -> sorties CAN -> expected_*
  (voir unified_runner.py) ; résultats dans can/runs/<rid>/test/ (global_report.json + un rapport par scénario).
"""
import os
import stat
import sys
import traceback

sys.path.insert(0, "/app")
from common import BUCKET, get_json, k_run, s3, update_project  # noqa: E402
from vecu_can_sim.handler import _status, run_and_upload  # noqa: E402

pid, rid = os.environ["PROJECT_ID"], os.environ["RUN_ID"]
fw_key = os.environ.get("FIRMWARE_KEY", "projects/{pid}/build/firmware_can_wrapper").format(pid=pid)
fw_cmd_tpl = os.environ.get("FIRMWARE_CMD", "{fw}")

def run_tests(params, fw):
    """Mode test : exécute tous les scénarios (vidéo + test vector) et dépose les rapports."""
    import json
    from common import k_dbc
    from unified_runner import run_all

    work = "/tmp/unified"
    os.makedirs(f"{work}/inputs", exist_ok=True)
    dbc = f"{work}/input.dbc"
    s3.download_file(BUCKET, k_dbc(pid), dbc)
    n_vid = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"projects/{pid}/inputs/"):
        for o in page.get("Contents", []):
            if o["Key"].lower().endswith((".mp4", ".avi", ".mov")):
                s3.download_file(BUCKET, o["Key"], f"{work}/inputs/{os.path.basename(o['Key'])}")
                n_vid += 1
    print(f"[can-sim] {n_vid} vidéo(s) téléchargée(s)", flush=True)
    profiles = {}
    if params.get("profiles_key"):
        try:
            profiles = json.loads(s3.get_object(Bucket=BUCKET, Key=params["profiles_key"])["Body"].read())
        except Exception as e:  # noqa: BLE001
            print(f"[can-sim] profils véhicule illisibles ({e}) : vitesse du test vector", flush=True)
    base = k_run(pid, rid, "test/")

    def upload_one(name, rep):
        s3.put_object(Bucket=BUCKET, Key=base + name + ".json", ContentType="application/json",
                      Body=json.dumps(rep, ensure_ascii=False))
        for f, ctype in (("trace.asc", "text/plain"), ("signals.csv", "text/csv"), ("events.json", "application/json"),
                         ("firmware.log", "text/plain")):
            fp = f"{work}/out/{name}/{f}"
            if os.path.exists(fp):
                s3.upload_file(fp, BUCKET, f"{base}{name}/{f}", ExtraArgs={"ContentType": ctype})

    results = run_all(dbc, fw, f"{work}/inputs", params["scenarios"], f"{work}/out", params["dut"][0],
                      profiles, os.environ.get("IMAGE_LAYOUT", "matlab"), on_result=upload_one)
    s3.put_object(Bucket=BUCKET, Key=base + "global_report.json", ContentType="application/json",
                  Body=json.dumps({"scenarios": results, "mode": "can_unified"}, ensure_ascii=False))
    n_pass = sum(1 for r in results.values() if r.get("passed"))
    verdict = "PASS" if n_pass == len(results) else "FAIL"
    _status(pid, rid, state="DONE", mode="test", verdict=verdict, scenarios=len(results), passed=n_pass)
    update_project(pid, can_last_run=rid, can_status="DONE", can_verdict=verdict)
    print(f"[can-sim] tests terminés : {n_pass}/{len(results)} PASS", flush=True)


try:
    params = get_json(k_run(pid, rid, "request.json"))
    fw = "/tmp/firmware_can_wrapper"
    s3.download_file(BUCKET, fw_key, fw)
    os.chmod(fw, os.stat(fw).st_mode | stat.S_IEXEC)
    print(f"[can-sim] projet {pid}, run {rid}, mode {params.get('mode')}, DUT {params['dut']}, firmware s3://{BUCKET}/{fw_key}", flush=True)
    if params.get("mode") == "test":
        run_tests(params, fw)
    else:
        r = run_and_upload(pid, rid, params, fw_cmd=fw_cmd_tpl.format(fw=fw))
        print(f"[can-sim] terminé : {r['frames']} trames, verdict {r['run']['verdict_communication']}", flush=True)
except Exception as e:  # noqa: BLE001
    traceback.print_exc()
    _status(pid, rid, state="FAILED", error=str(e))
    update_project(pid, can_last_run=rid, can_status="FAILED")
    sys.exit(1)
