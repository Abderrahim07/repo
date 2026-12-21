#!/usr/bin/env bash
# Construit les 2 zips Lambda et le contexte Docker du conteneur ECS.
#   ./build_lambdas.sh ../vecu_restbus          (chemin du dossier vecu_restbus)
# Sorties : build/vecu_can_model.zip, build/vecu_can_sim.zip, build/ecs/ (docker build build/ecs)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
RB="$(cd "${1:-$HERE/../vecu_restbus}" && pwd)"
OUT="$HERE/build"
rm -rf "$OUT" && mkdir -p "$OUT"

common_files() {   # $1 = dossier de destination
  cp -r "$RB/restbus" "$1/restbus"
  cp "$RB/visualize_communication.py" "$RB/dbc_to_excel.py" "$RB/excel_to_kmatrix.py" "$1/"
  cp "$HERE/lambdas/common.py" "$HERE/lambdas/fast_openpyxl.py" "$1/"
  find "$1" -name "__pycache__" -type d -prune -exec rm -rf {} +
}

for fn in vecu_can_model vecu_can_sim; do
  d="$OUT/$fn"; mkdir -p "$d"
  common_files "$d"
  cp "$HERE/lambdas/$fn/handler.py" "$d/"
  # openpyxl (pur Python) : KMatrix + lecture .xlsx. boto3 est déjà fourni par le runtime Lambda.
  pip install --quiet --target "$d" openpyxl==3.1.5 >/dev/null
  (cd "$d" && zip -qr "$OUT/$fn.zip" .)
  echo "[OK] $OUT/$fn.zip ($(du -h "$OUT/$fn.zip" | cut -f1))"
done

# Contexte Docker du conteneur ECS
E="$OUT/ecs/app"; mkdir -p "$E/vecu_can_sim"
common_files "$E"
cp "$HERE/lambdas/vecu_can_sim/handler.py" "$E/vecu_can_sim/handler.py"
touch "$E/vecu_can_sim/__init__.py"
cp "$HERE/ecs/can_sim/entrypoint.py" "$HERE/ecs/can_sim/unified_runner.py" "$E/"
cp "$HERE/ecs/can_sim/Dockerfile" "$OUT/ecs/"
echo "[OK] contexte Docker : $OUT/ecs  (docker build -t vecu-can-sim $OUT/ecs)"
