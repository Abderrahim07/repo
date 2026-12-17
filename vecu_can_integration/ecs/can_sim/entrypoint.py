#!/usr/bin/env python3
"""
Conteneur ECS « can-sim » — simulation avec le VRAI firmware (mode firmware).
Lancé par la Lambda vecu-can-sim avec PROJECT_ID et RUN_ID.

  1. lit la demande  s3://<bucket>/projects/<pid>/can/runs/<rid>/request.json
  2. télécharge le firmware compilé (écran Firmware Build) : FIRMWARE_KEY (modèle avec {pid})
  3. simule : la plateforme joue les autres nœuds, le firmware joue le DUT via stdin/stdout
  4. dépose page HTML, trace.asc, signals.csv, summary.json, firmware.log et met à jour les statuts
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

try:
    params = get_json(k_run(pid, rid, "request.json"))
    fw = "/tmp/firmware_can_wrapper"
    s3.download_file(BUCKET, fw_key, fw)
    os.chmod(fw, os.stat(fw).st_mode | stat.S_IEXEC)
    print(f"[can-sim] projet {pid}, run {rid}, DUT {params['dut']}, firmware s3://{BUCKET}/{fw_key}", flush=True)
    r = run_and_upload(pid, rid, params, fw_cmd=fw_cmd_tpl.format(fw=fw))
    print(f"[can-sim] terminé : {r['frames']} trames, verdict {r['run']['verdict_communication']}", flush=True)
except Exception as e:  # noqa: BLE001
    traceback.print_exc()
    _status(pid, rid, state="FAILED", error=str(e))
    update_project(pid, can_last_run=rid, can_status="FAILED")
    sys.exit(1)
