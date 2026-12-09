# --------------------------------------------------------------------------- #
#  vECU — module « Communication CAN » (DBC / KMatrix -> modèle -> dashboard)
#  Variante : les 2 Lambdas utilisent le rôle IAM EXISTANT « lambda-vecu-role ».
#  Aucun rôle IAM, ECR ni ECS n'est créé ici (le mode firmware ECS n'est pas déployé).
#  À poser à côté de providers.tf / s3.tf / dynamodb.tf / cognito.tf / iam.tf.
# --------------------------------------------------------------------------- #

variable "can_rest_api_id" {
  type        = string
  description = "API REST existante (celle de .../prod)"
}
variable "can_project_id_resource_id" {
  type        = string
  description = "Id de la ressource /projects/{id}"
}
variable "can_authorizer_id" {
  type        = string
  description = "Id de l'autorisateur Cognito existant"
}
variable "can_stage_name" {
  type    = string
  default = "prod"
}
variable "can_build_dir" {
  type        = string
  default     = "../build"
  description = "Dossier contenant vecu_can_model.zip et vecu_can_sim.zip"
}

# Rôle existant
variable "can_lambda_role_name" {
  type    = string
  default = "lambda-vecu-role"
}
variable "can_lambda_role_arn" {
  type        = string
  default     = ""
  description = "Si renseigné, utilisé tel quel (évite le besoin de iam:GetRole)"
}
variable "can_attach_role_policy" {
  type        = bool
  default     = false
  description = "true = ajoute au rôle existant une policy S3/DynamoDB limitée aux chemins CAN (nécessite iam:PutRolePolicy)"
}

variable "can_results_bucket" {
  type    = string
  default = "vecu-results-535534157017"
}
variable "can_projects_table" {
  type    = string
  default = "vecu-projects"
}
variable "can_projects_pk" {
  type    = string
  default = "project_id"
}

data "aws_caller_identity" "can" {}
data "aws_region" "can" {}

data "aws_iam_role" "can_lambda" {
  count = var.can_lambda_role_arn == "" ? 1 : 0
  name  = var.can_lambda_role_name
}

locals {
  can_role_arn   = var.can_lambda_role_arn != "" ? var.can_lambda_role_arn : data.aws_iam_role.can_lambda[0].arn
  can_role_name  = element(split("/", local.can_role_arn), length(split("/", local.can_role_arn)) - 1)
  can_bucket_arn = "arn:aws:s3:::${var.can_results_bucket}"
  can_table_arn  = "arn:aws:dynamodb:${data.aws_region.can.name}:${data.aws_caller_identity.can.account_id}:table/${var.can_projects_table}"
  can_env = {
    RESULTS_BUCKET = var.can_results_bucket
    PROJECTS_TABLE = var.can_projects_table
    PROJECTS_PK    = var.can_projects_pk
  }
}

# ---------------------------- Droits du rôle existant (optionnel) ---------------------------- #
# À activer seulement si « lambda-vecu-role » n'a pas déjà accès à ces chemins S3 et à la table.
data "aws_iam_policy_document" "can_common" {
  statement {
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${local.can_bucket_arn}/projects/*/can/*"]
  }
  statement {
    actions   = ["s3:ListBucket"]
    resources = [local.can_bucket_arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["projects/*/can/*"]
    }
  }
  statement {
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [local.can_table_arn]
  }
  statement {
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:*:*:*"]
  }
}

resource "aws_iam_role_policy" "can_common" {
  count  = var.can_attach_role_policy ? 1 : 0
  name   = "vecu-can-access"
  role   = local.can_role_name
  policy = data.aws_iam_policy_document.can_common.json
}

# ---------------------------- Lambdas ---------------------------- #
resource "aws_lambda_function" "can_model" {
  function_name    = "vecu-can-model"
  filename         = "${var.can_build_dir}/vecu_can_model.zip"
  source_code_hash = filebase64sha256("${var.can_build_dir}/vecu_can_model.zip")
  handler          = "handler.handler"
  runtime          = "python3.12"
  role             = local.can_role_arn
  timeout          = 120
  memory_size      = 2048   # >= 1769 Mo = 1 vCPU complet (Python est mono-thread). Mesuré : 47 s à 1024 Mo ; API Gateway coupe à 29 s
  environment { variables = local.can_env }
}

resource "aws_lambda_function" "can_sim" {
  function_name    = "vecu-can-sim"
  filename         = "${var.can_build_dir}/vecu_can_sim.zip"
  source_code_hash = filebase64sha256("${var.can_build_dir}/vecu_can_sim.zip")
  handler          = "handler.handler"
  runtime          = "python3.12"
  role             = local.can_role_arn
  timeout          = 300
  memory_size      = 2048
  environment {
    variables = merge(local.can_env, { MAX_LAMBDA_SIM_S = "30" }, local.can_ecs_env) # can_ecs_env : voir can_firmware.tf
  }
}

# ---------------------------- API Gateway ---------------------------- #
#   /projects/{id}/can
#     /upload-url (POST)  /parse (POST)  /kmatrix (GET)  /model (GET)  /scenario (GET, PUT) -> vecu-can-model
#     /dashboard (POST, GET)  /simulate (POST)  /runs (GET)  /runs/{run} (GET)             -> vecu-can-sim
resource "aws_api_gateway_resource" "can" {
  rest_api_id = var.can_rest_api_id
  parent_id   = var.can_project_id_resource_id
  path_part   = "can"
}

locals {
  can_fn = {
    can_model = aws_lambda_function.can_model
    can_sim   = aws_lambda_function.can_sim
  }
  can_leaves = {
    "upload-url" = "can_model"
    "parse"      = "can_model"
    "model"      = "can_model"
    "scenario"   = "can_model"
    "kmatrix"    = "can_model"
    "dashboard"  = "can_sim"
    "simulate"   = "can_sim"
    "runs"       = "can_sim"
  }
  can_routes = {
    "upload-url-POST" = { leaf = "upload-url", method = "POST" }
    "parse-POST"      = { leaf = "parse", method = "POST" }
    "model-GET"       = { leaf = "model", method = "GET" }
    "scenario-GET"    = { leaf = "scenario", method = "GET" }
    "scenario-PUT"    = { leaf = "scenario", method = "PUT" }
    "kmatrix-GET"     = { leaf = "kmatrix", method = "GET" }
    "dashboard-POST"  = { leaf = "dashboard", method = "POST" }
    "dashboard-GET"   = { leaf = "dashboard", method = "GET" }
    "simulate-POST"   = { leaf = "simulate", method = "POST" }
    "runs-GET"        = { leaf = "runs", method = "GET" }
  }
}

resource "aws_api_gateway_resource" "can_leaf" {
  for_each    = local.can_leaves
  rest_api_id = var.can_rest_api_id
  parent_id   = aws_api_gateway_resource.can.id
  path_part   = each.key
}

resource "aws_api_gateway_resource" "can_run" {
  rest_api_id = var.can_rest_api_id
  parent_id   = aws_api_gateway_resource.can_leaf["runs"].id
  path_part   = "{run}"
}

resource "aws_api_gateway_method" "can" {
  for_each      = local.can_routes
  rest_api_id   = var.can_rest_api_id
  resource_id   = aws_api_gateway_resource.can_leaf[each.value.leaf].id
  http_method   = each.value.method
  authorization = "COGNITO_USER_POOLS"
  authorizer_id = var.can_authorizer_id
}

resource "aws_api_gateway_integration" "can" {
  for_each                = local.can_routes
  rest_api_id             = var.can_rest_api_id
  resource_id             = aws_api_gateway_resource.can_leaf[each.value.leaf].id
  http_method             = aws_api_gateway_method.can[each.key].http_method
  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = local.can_fn[local.can_leaves[each.value.leaf]].invoke_arn
}

resource "aws_api_gateway_method" "can_run_get" {
  rest_api_id   = var.can_rest_api_id
  resource_id   = aws_api_gateway_resource.can_run.id
  http_method   = "GET"
  authorization = "COGNITO_USER_POOLS"
  authorizer_id = var.can_authorizer_id
}
resource "aws_api_gateway_integration" "can_run_get" {
  rest_api_id             = var.can_rest_api_id
  resource_id             = aws_api_gateway_resource.can_run.id
  http_method             = "GET"
  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = aws_lambda_function.can_sim.invoke_arn
  depends_on              = [aws_api_gateway_method.can_run_get]
}

# CORS : OPTIONS sans authentification, la Lambda répond 200 avec les en-têtes
locals {
  can_cors_resources = merge(
    { for k, r in aws_api_gateway_resource.can_leaf : k => { id = r.id, fn = local.can_leaves[k] } },
    { "run" = { id = aws_api_gateway_resource.can_run.id, fn = "can_sim" } }
  )
}
resource "aws_api_gateway_method" "can_options" {
  for_each      = local.can_cors_resources
  rest_api_id   = var.can_rest_api_id
  resource_id   = each.value.id
  http_method   = "OPTIONS"
  authorization = "NONE"
}
resource "aws_api_gateway_integration" "can_options" {
  for_each                = local.can_cors_resources
  rest_api_id             = var.can_rest_api_id
  resource_id             = each.value.id
  http_method             = "OPTIONS"
  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = local.can_fn[each.value.fn].invoke_arn
  depends_on              = [aws_api_gateway_method.can_options]
}

resource "aws_lambda_permission" "can" {
  for_each      = local.can_fn
  statement_id  = "AllowApiGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = each.value.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "arn:aws:execute-api:${data.aws_region.can.name}:${data.aws_caller_identity.can.account_id}:${var.can_rest_api_id}/*/*/projects/*/can/*"
}

# En-têtes CORS aussi sur les erreurs générées par API Gateway lui-même (401/403/5xx).
# Sans eux, le navigateur affiche « blocked by CORS policy » et masque la vraie erreur.
variable "can_gateway_cors_responses" {
  type    = bool
  default = true
}
resource "aws_api_gateway_gateway_response" "can_4xx" {
  count         = var.can_gateway_cors_responses ? 1 : 0
  rest_api_id   = var.can_rest_api_id
  response_type = "DEFAULT_4XX"
  response_parameters = {
    "gatewayresponse.header.Access-Control-Allow-Origin"  = "'*'"
    "gatewayresponse.header.Access-Control-Allow-Headers" = "'Content-Type,Authorization'"
    "gatewayresponse.header.Access-Control-Allow-Methods" = "'GET,POST,PUT,OPTIONS'"
  }
}
resource "aws_api_gateway_gateway_response" "can_5xx" {
  count         = var.can_gateway_cors_responses ? 1 : 0
  rest_api_id   = var.can_rest_api_id
  response_type = "DEFAULT_5XX"
  response_parameters = {
    "gatewayresponse.header.Access-Control-Allow-Origin"  = "'*'"
    "gatewayresponse.header.Access-Control-Allow-Headers" = "'Content-Type,Authorization'"
    "gatewayresponse.header.Access-Control-Allow-Methods" = "'GET,POST,PUT,OPTIONS'"
  }
}

# Nouveau déploiement de l'API (sans lui, les routes n'existent pas sur /prod)
resource "aws_api_gateway_deployment" "can" {
  rest_api_id = var.can_rest_api_id
  triggers = {
    redeploy = sha1(jsonencode([
      aws_api_gateway_integration.can, aws_api_gateway_integration.can_run_get,
      aws_api_gateway_integration.can_options, aws_api_gateway_method.can,
      "cors-v2"
    ]))
  }
  lifecycle { create_before_destroy = true }
}

# Le stage « prod » existe déjà : on ne le recrée pas, on le pointe vers ce déploiement
# avec la commande affichée en sortie (ou : console API Gateway -> Deploy API -> prod).
output "can_deploy_command" {
  value = "aws apigateway update-stage --rest-api-id ${var.can_rest_api_id} --stage-name ${var.can_stage_name} --patch-operations op=replace,path=/deploymentId,value=${aws_api_gateway_deployment.can.id} --region ${data.aws_region.can.name}"
}
output "can_lambda_role_used" {
  value = local.can_role_arn
}
