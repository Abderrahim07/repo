# --------------------------------------------------------------------------- #
#  vECU : CodeBuild « vecu-can-firmware » : compile le firmware (SWC + RTE + BSW simulée + CanDrv virtuel)
#  en binaire x86-64 STATIQUE et le dépose dans S3. À poser à côté de can.tf (indépendant de codebuild_image.tf).
#
#  Entrées  : s3://<bucket>/projects/<pid>/software/*             (fichiers déposés par le testeur, dossier plat)
#             s3://<bucket>/projects/<pid>/can/input.dbc          (le même DBC que le restbus)
#             s3://<bucket>/templates/vecu_bsw_sim_template.zip   (gabarit de la plateforme : BSW simulée, CanDrv virtuel)
#  Sortie   : s3://<bucket>/projects/<pid>/build/firmware_can_wrapper   (lu par le conteneur can-sim)
#  Lancer   : aws codebuild start-build --project-name vecu-can-firmware --region eu-west-3 \
#               --environment-variables-override name=PROJECT_ID,value=<pid>,type=PLAINTEXT
# --------------------------------------------------------------------------- #

variable "can_fw_build_role_arn" {
  description = "Rôle de service CodeBuild existant pour le build du firmware. Vide = en créer un."
  type        = string
  default     = ""
}
variable "can_fw_build_image" {
  description = "Image CodeBuild (doit offrir gcc, make, python3 ; glibc-static est installé par le buildspec)."
  type        = string
  default     = "aws/codebuild/amazonlinux2-x86_64-standard:5.0"
}
variable "can_fw_build_timeout_min" {
  type    = number
  default = 10
}

data "aws_caller_identity" "can_fw" {}

data "aws_iam_policy_document" "can_fw_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["codebuild.amazonaws.com"]
    }
  }
}

locals {
  can_fw_create_role = var.can_fw_build_role_arn == ""
  can_fw_role_arn    = local.can_fw_create_role ? aws_iam_role.can_fw_build[0].arn : var.can_fw_build_role_arn
}

resource "aws_iam_role" "can_fw_build" {
  count                = local.can_fw_create_role ? 1 : 0
  name                 = "vecu-can-firmware-build"
  assume_role_policy   = data.aws_iam_policy_document.can_fw_assume.json
  permissions_boundary = var.can_permissions_boundary_arn != "" ? var.can_permissions_boundary_arn : null
}

# Moindre privilège : lire les sources et le DBC, écrire uniquement le binaire, écrire les journaux
data "aws_iam_policy_document" "can_fw_build" {
  statement {
    sid       = "ReadSources"
    actions   = ["s3:GetObject"]
    resources = [
      "${local.can_bucket_arn}/projects/*/software/*",
      "${local.can_bucket_arn}/projects/*/can/input.dbc",
      "${local.can_bucket_arn}/templates/vecu_bsw_sim_template.zip",
    ]
  }
  statement {
    sid       = "ListSources"          # nécessaire pour « aws s3 cp --recursive » sur software/
    actions   = ["s3:ListBucket"]
    resources = [local.can_bucket_arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["projects/*/software/*", "projects/*/software/"]
    }
  }
  statement {
    sid       = "WriteBinary"
    actions   = ["s3:PutObject"]
    resources = ["${local.can_bucket_arn}/projects/*/build/firmware_can_wrapper", "${local.can_bucket_arn}/projects/*/build/bsw_cfg_report.md"]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:*:${data.aws_caller_identity.can_fw.account_id}:log-group:/aws/codebuild/vecu-can-firmware*"]
  }
}

resource "aws_iam_role_policy" "can_fw_build" {
  count  = local.can_fw_create_role ? 1 : 0
  name   = "vecu-can-firmware-build"
  role   = aws_iam_role.can_fw_build[0].id
  policy = data.aws_iam_policy_document.can_fw_build.json
}

resource "aws_codebuild_project" "can_firmware" {
  name           = "vecu-can-firmware"
  description    = "Compile le firmware CAN (BSW simulée) en binaire statique x86-64"
  service_role   = local.can_fw_role_arn
  build_timeout  = var.can_fw_build_timeout_min
  queued_timeout = 10

  source {
    type      = "NO_SOURCE"
    buildspec = file("${path.module}/../buildspec_can_firmware.yml")
  }
  artifacts { type = "NO_ARTIFACTS" }

  environment {
    type         = "LINUX_CONTAINER"
    compute_type = "BUILD_GENERAL1_SMALL"
    image        = var.can_fw_build_image
    environment_variable {
      name  = "RESULTS_BUCKET"
      value = var.can_results_bucket
    }
    environment_variable {
      name  = "DUT"
      value = "KECU"
    }
    # PROJECT_ID est fourni à chaque lancement (--environment-variables-override)
  }

  logs_config {
    cloudwatch_logs {
      group_name = "/aws/codebuild/vecu-can-firmware"
    }
  }
}

output "can_firmware_build_project" {
  value = aws_codebuild_project.can_firmware.name
}
