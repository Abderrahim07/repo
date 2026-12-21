# CodeBuild : construit l'image Docker du conteneur CAN (restbus + entrypoint) depuis GitHub
# et la pousse dans ECR (aws_ecr_repository.can_sim, défini dans can_firmware.tf).
#
# Après le 1er "terraform apply" :
#   1. Console AWS > Developer Tools > Settings > Connections : ouvrir la connexion "vecu-github"
#      (statut PENDING) puis "Update pending connection" et autoriser GitHub. Étape manuelle obligatoire.
#   2. Lancer le build : aws codebuild start-build --project-name vecu-can-image --region eu-west-3

variable "can_github_repo_url" {
  description = "URL HTTPS du dépôt GitHub, ex. https://github.com/<org>/<repo>.git"
  type        = string
}

variable "can_github_branch" {
  type    = string
  default = "main"
}

variable "can_github_connection_arn" {
  description = "ARN d'une connexion GitHub (CodeConnections) déjà autorisée. Vide = en créer une (à autoriser à la main)."
  type        = string
  default     = ""
}

variable "can_codebuild_role_arn" {
  description = "Rôle de service CodeBuild existant. Vide = en créer un."
  type        = string
  default     = ""
}

variable "can_codebuild_enable_webhook" {
  description = "true = un push sur la branche lance le build automatiquement (connexion autorisée requise)."
  type        = bool
  default     = false
}

variable "can_codebuild_create_source_credential" {
  description = "Enregistrer la connexion comme identifiant GitHub de CodeBuild (un seul par région et par compte). Mettre false s'il existe déjà."
  type        = bool
  default     = true
}

data "aws_caller_identity" "can_cb" {}

locals {
  can_cb_create_connection = var.can_github_connection_arn == ""
  can_cb_create_role       = var.can_codebuild_role_arn == ""
  can_cb_connection_arn    = local.can_cb_create_connection ? aws_codestarconnections_connection.github[0].arn : var.can_github_connection_arn
  can_cb_role_arn          = local.can_cb_create_role ? aws_iam_role.can_codebuild[0].arn : var.can_codebuild_role_arn
}

# ---------- Connexion GitHub ----------
resource "aws_codestarconnections_connection" "github" {
  count         = local.can_cb_create_connection ? 1 : 0
  name          = "vecu-github"
  provider_type = "GitHub"
}

resource "aws_codebuild_source_credential" "github" {
  count       = var.can_codebuild_create_source_credential ? 1 : 0
  auth_type   = "CODECONNECTIONS"
  server_type = "GITHUB"
  token       = local.can_cb_connection_arn
}

# ---------- Rôle de service ----------
data "aws_iam_policy_document" "can_codebuild_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["codebuild.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "can_codebuild" {
  count                = local.can_cb_create_role ? 1 : 0
  name                 = "vecu-can-codebuild"
  assume_role_policy   = data.aws_iam_policy_document.can_codebuild_assume.json
  permissions_boundary = var.can_permissions_boundary_arn != "" ? var.can_permissions_boundary_arn : null
}

data "aws_iam_policy_document" "can_codebuild" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:*:${data.aws_caller_identity.can_cb.account_id}:log-group:/aws/codebuild/vecu-can-image*"]
  }
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid = "EcrPush"
    actions = [
      "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
      "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
    ]
    resources = [aws_ecr_repository.can_sim.arn]
  }
  statement {
    sid = "GithubConnection"
    actions = [
      "codeconnections:GetConnectionToken", "codeconnections:GetConnection", "codeconnections:UseConnection",
      "codestar-connections:GetConnectionToken", "codestar-connections:GetConnection", "codestar-connections:UseConnection",
    ]
    resources = [local.can_cb_connection_arn]
  }
}

resource "aws_iam_role_policy" "can_codebuild" {
  count  = local.can_cb_create_role ? 1 : 0
  name   = "vecu-can-codebuild"
  role   = aws_iam_role.can_codebuild[0].id
  policy = data.aws_iam_policy_document.can_codebuild.json
}

# ---------- Projet CodeBuild ----------
resource "aws_codebuild_project" "can_image" {
  name         = "vecu-can-image"
  description  = "Construit et pousse l'image vecu-can-sim (restbus + conteneur ECS) dans ECR"
  service_role = local.can_cb_role_arn

  source {
    type            = "GITHUB"
    location        = var.can_github_repo_url
    git_clone_depth = 1
    buildspec       = "vecu_can_integration/buildspec_image.yml"
  }
  source_version = var.can_github_branch

  environment {
    compute_type    = "BUILD_GENERAL1_SMALL"
    image           = "aws/codebuild/amazonlinux2-x86_64-standard:5.0"
    type            = "LINUX_CONTAINER"
    privileged_mode = true # obligatoire pour "docker build"

    environment_variable {
      name  = "AWS_ACCOUNT_ID"
      value = data.aws_caller_identity.can_cb.account_id
    }
  }

  artifacts {
    type = "NO_ARTIFACTS"
  }

  logs_config {
    cloudwatch_logs {
      group_name = "/aws/codebuild/vecu-can-image"
    }
  }

  depends_on = [aws_codebuild_source_credential.github]
}

# Lancement automatique à chaque push sur la branche (optionnel)
resource "aws_codebuild_webhook" "can_image" {
  count        = var.can_codebuild_enable_webhook ? 1 : 0
  project_name = aws_codebuild_project.can_image.name
  build_type   = "BUILD"

  filter_group {
    filter {
      type    = "EVENT"
      pattern = "PUSH"
    }
    filter {
      type    = "HEAD_REF"
      pattern = "^refs/heads/${var.can_github_branch}$"
    }
  }
}

output "can_codebuild_project" {
  value = aws_codebuild_project.can_image.name
}

output "can_github_connection_status_hint" {
  value = local.can_cb_create_connection ? "Autoriser la connexion 'vecu-github' dans la console (Developer Tools > Settings > Connections) avant le 1er build." : "Connexion existante utilisée."
}
