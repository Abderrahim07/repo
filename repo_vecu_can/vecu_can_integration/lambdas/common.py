"""
common.py — Utilitaires partagés par les Lambdas CAN (copié dans chaque zip par build_lambdas.sh).
"""
import base64
import json
import os
import re
import time

import boto3

REGION = os.environ.get("AWS_REGION", "eu-west-3")
BUCKET = os.environ.get("RESULTS_BUCKET", "vecu-results-535534157017")
PROJECTS_TABLE = os.environ.get("PROJECTS_TABLE", "vecu-projects")
PROJECTS_PK = os.environ.get("PROJECTS_PK", "project_id")
SIGNALS_TABLE = os.environ.get("SIGNALS_TABLE", "")            # vide = ne pas écrire dans vecu-signals
URL_TTL = int(os.environ.get("URL_TTL_S", "3600"))

s3 = boto3.client("s3", region_name=REGION)
ddb = boto3.resource("dynamodb", region_name=REGION)

CORS = {
    "Access-Control-Allow-Origin": os.environ.get("CORS_ORIGIN", "*"),
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,PUT,OPTIONS",
}


# ---------- clés S3 (une seule convention, utilisée partout) ----------
def k_dbc(pid):            return f"projects/{pid}/can/input.dbc"
def k_kmatrix_in(pid):     return f"projects/{pid}/can/input_kmatrix.xlsx"   # KMatrix importée par le testeur
def k_model(pid):          return f"projects/{pid}/can/model/communication_model.json"
def k_catalog(pid):        return f"projects/{pid}/can/model/catalog.json"
def k_kmatrix(pid):        return f"projects/{pid}/can/model/KMatrix.xlsx"
def k_scenario(pid):       return f"projects/{pid}/can/scenario.json"
def k_run(pid, rid, name): return f"projects/{pid}/can/runs/{rid}/{name}"
def k_runs_prefix(pid):    return f"projects/{pid}/can/runs/"
def k_preview(pid):        return f"projects/{pid}/can/model/kmatrix_preview.json"
def k_dash(pid, did, name): return f"projects/{pid}/can/dashboards/{did}/{name}"
def k_dash_prefix(pid):    return f"projects/{pid}/can/dashboards/"


def resp(code, body):
    return {"statusCode": code, "headers": {**CORS, "Content-Type": "application/json"},
            "body": json.dumps(body, ensure_ascii=False, default=str)}


def body_of(event):
    b = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        b = base64.b64decode(b).decode("utf-8")
    try:
        return json.loads(b) if isinstance(b, str) else b
    except json.JSONDecodeError:
        raise ValueError("The request body is not valid JSON")


def project_id(event):
    pid = (event.get("pathParameters") or {}).get("id")
    if not pid or not re.fullmatch(r"[A-Za-z0-9_\-]{1,100}", pid):
        raise ValueError("Identifiant de projet manquant ou invalide")
    return pid


def user_team(event):
    """Équipe de l'utilisateur Cognito (attribut custom:team_id si présent)."""
    claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}
    return claims.get("custom:team_id") or claims.get("team_id")


def get_project(pid):
    return ddb.Table(PROJECTS_TABLE).get_item(Key={PROJECTS_PK: pid}).get("Item")


def check_access(event, pid):
    """Refuse si le projet n'existe pas ou appartient à une autre équipe."""
    item = get_project(pid)
    if not item:
        return resp(404, {"error": f"Projet {pid} introuvable"})
    team = user_team(event)
    if team and item.get("team_id") and item["team_id"] != team:
        return resp(403, {"error": "This project belongs to another team"})
    return None


def update_project(pid, **fields):
    if not fields:
        return
    names = {f"#k{i}": k for i, k in enumerate(fields)}
    values = {f":v{i}": v for i, v in enumerate(fields.values())}
    expr = "SET " + ", ".join(f"#k{i} = :v{i}" for i in range(len(fields)))
    ddb.Table(PROJECTS_TABLE).update_item(Key={PROJECTS_PK: pid}, UpdateExpression=expr,
                                          ExpressionAttributeNames=names, ExpressionAttributeValues=values)


def presign_get(key, content_type=None):
    p = {"Bucket": BUCKET, "Key": key}
    if content_type:
        p["ResponseContentType"] = content_type
    return s3.generate_presigned_url("get_object", Params=p, ExpiresIn=URL_TTL)


def put_json(key, obj):
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                  ContentType="application/json")


def get_json(key):
    return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())


def exists(key):
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except s3.exceptions.ClientError:
        return False


def new_run_id():
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + f"-{int(time.time() * 1000) % 1000:03d}"


def last_modified(key):
    try:
        return s3.head_object(Bucket=BUCKET, Key=key)["LastModified"]
    except s3.exceptions.ClientError:
        return None


def pick_source(pid, wanted=None):
    """'dbc' ou 'kmatrix' : la source demandée, sinon le fichier déposé en dernier."""
    d, k = last_modified(k_dbc(pid)), last_modified(k_kmatrix_in(pid))
    if wanted in ("dbc", "kmatrix"):
        return wanted if (d if wanted == "dbc" else k) else None
    if d and k:
        return "dbc" if d >= k else "kmatrix"
    return "dbc" if d else "kmatrix" if k else None
