# --------------------------------------------------------------------------- #
#  vECU — mode « firmware » de la simulation CAN (ECS Fargate)
#  À poser à côté de can.tf. Crée : ECR, cluster ECS, groupe de logs, groupe de sécurité,
#  rôles IAM (ou réutilise les vôtres), définition de tâche, et le droit de lancement de la Lambda.
#
#  Flux : Lambda vecu-can-sim --run_task--> conteneur can-sim (restbus)
#         --télécharge--> s3://<bucket>/projects/<pid>/build/firmware_can_wrapper (binaire compilé)
#         --stdio (tick/tock)--> firmware, puis dépose les résultats dans projects/<pid>/can/runs/<run>/
# --------------------------------------------------------------------------- #

variable "can_vpc_id" {
  type        = string
  description = "VPC où lancer la tâche Fargate"
}
variable "can_subnet_ids" {
  type        = list(string)
  description = "Sous-réseaux (privés avec NAT, ou publics avec can_assign_public_ip = true)"
}
variable "can_assign_public_ip" {
  type    = bool
  default = false
}
variable "can_task_cpu" {
  type    = number
  default = 1024
}
variable "can_task_memory" {
  type    = number
  default = 2048
}
variable "can_log_retention_days" {
  type    = number
  default = 30
}
variable "can_firmware_key_template" {
  type        = string
  default     = "projects/{pid}/build/firmware_can_wrapper"
  description = "Clé S3 du binaire compilé ({pid} est remplacé par l'identifiant du projet)"
}

# Rôles existants (laisser vide pour que Terraform les crée)
variable "can_ecs_execution_role_arn" {
  type    = string
  default = ""
}
variable "can_ecs_task_role_arn" {
  type    = string
  default = ""
}
variable "can_permissions_boundary_arn" {
  type        = string
  default     = ""
  description = "Permissions boundary à poser sur les rôles créés ici (obligatoire sur certains comptes Capgemini)"
}
variable "can_grant_lambda_run_task" {
  type        = bool
  default     = true
  description = "Ajoute au rôle de la Lambda le droit ecs:RunTask + iam:PassRole (nécessite iam:PutRolePolicy)"
}

locals {
  can_create_exec_role = var.can_ecs_execution_role_arn == ""
  can_create_task_role = var.can_ecs_task_role_arn == ""
  can_exec_role_arn    = local.can_create_exec_role ? aws_iam_role.can_exec[0].arn : var.can_ecs_execution_role_arn
  can_task_role_arn    = local.can_create_task_role ? aws_iam_role.can_task[0].arn : var.can_ecs_task_role_arn
  can_task_family      = "vecu-can-sim"
  can_ecs_env = {
    ECS_CLUSTER         = aws_ecs_cluster.can.name
    ECS_TASK_DEF        = local.can_task_family
    ECS_SUBNETS         = join(",", var.can_subnet_ids)
    ECS_SECURITY_GROUPS = local.can_sg_id
    ECS_CONTAINER       = "can-sim"
    ECS_ASSIGN_PUBLIC_IP = tostring(var.can_assign_public_ip)
  }
}

# ---------------------------- Image et logs ---------------------------- #
resource "aws_ecr_repository" "can_sim" {
  name                 = "vecu-can-sim"
  image_tag_mutability = "MUTABLE"
  image_scanning_configuration { scan_on_push = true }
  encryption_configuration { encryption_type = "AES256" }
}

resource "aws_cloudwatch_log_group" "can_sim" {
  name              = "/ecs/vecu-can-sim"
  retention_in_days = var.can_log_retention_days
}

# ---------------------------- Réseau : sortie uniquement ---------------------------- #
# Groupe de sécurité existant (laisser vide pour que Terraform le crée ; sur le compte Capgemini ec2:CreateSecurityGroup est refusé)
variable "can_security_group_id" {
  type        = string
  default     = ""
  description = "Id d'un groupe de sécurité existant (sg-...) : sortie 443 vers S3, ECR, CloudWatch, DynamoDB"
}
locals {
  can_create_sg = var.can_security_group_id == ""
  can_sg_id     = local.can_create_sg ? aws_security_group.can_sim[0].id : var.can_security_group_id
}
resource "aws_security_group" "can_sim" {
  count       = local.can_create_sg ? 1 : 0
  name        = "vecu-can-sim"
  description = "Tache can-sim : aucune entree, sortie HTTPS (S3, ECR, CloudWatch, DynamoDB)"
  vpc_id      = var.can_vpc_id
  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# ---------------------------- Rôles IAM ---------------------------- #
data "aws_iam_policy_document" "can_ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "can_exec" {
  count                = local.can_create_exec_role ? 1 : 0
  name                 = "vecu-can-sim-exec"
  assume_role_policy   = data.aws_iam_policy_document.can_ecs_assume.json
  permissions_boundary = var.can_permissions_boundary_arn != "" ? var.can_permissions_boundary_arn : null
}
resource "aws_iam_role_policy_attachment" "can_exec" {
  count      = local.can_create_exec_role ? 1 : 0
  role       = aws_iam_role.can_exec[0].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role" "can_task" {
  count                = local.can_create_task_role ? 1 : 0
  name                 = "vecu-can-sim-task"
  assume_role_policy   = data.aws_iam_policy_document.can_ecs_assume.json
  permissions_boundary = var.can_permissions_boundary_arn != "" ? var.can_permissions_boundary_arn : null
}

# Droits de la tâche : même périmètre que les Lambdas (can/*), plus la lecture du binaire (build/*)
data "aws_iam_policy_document" "can_task" {
  source_policy_documents = [data.aws_iam_policy_document.can_common.json]
  statement {
    actions   = ["s3:GetObject"]
    resources = ["${local.can_bucket_arn}/projects/*/build/*"]
  }
}
resource "aws_iam_role_policy" "can_task" {
  count  = local.can_create_task_role ? 1 : 0
  name   = "vecu-can-sim-access"
  role   = aws_iam_role.can_task[0].id
  policy = data.aws_iam_policy_document.can_task.json
}

# Droit de lancement donné à la Lambda vecu-can-sim
data "aws_iam_policy_document" "can_lambda_run_task" {
  statement {
    actions   = ["ecs:RunTask"]
    resources = ["arn:aws:ecs:${data.aws_region.can.name}:${data.aws_caller_identity.can.account_id}:task-definition/${local.can_task_family}:*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.can.arn]
    }
  }
  statement {
    actions   = ["iam:PassRole"]
    resources = [local.can_exec_role_arn, local.can_task_role_arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }
}
resource "aws_iam_role_policy" "can_lambda_run_task" {
  count  = var.can_grant_lambda_run_task ? 1 : 0
  name   = "vecu-can-run-task"
  role   = local.can_role_name
  policy = data.aws_iam_policy_document.can_lambda_run_task.json
}

# ---------------------------- ECS ---------------------------- #
resource "aws_ecs_cluster" "can" {
  name = "vecu-can"
}

resource "aws_ecs_task_definition" "can_sim" {
  family                   = local.can_task_family
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.can_task_cpu
  memory                   = var.can_task_memory
  execution_role_arn       = local.can_exec_role_arn
  task_role_arn            = local.can_task_role_arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64" # le firmware est compilé pour x86-64
  }

  container_definitions = jsonencode([{
    name      = "can-sim"
    image     = "${aws_ecr_repository.can_sim.repository_url}:latest"
    essential = true
    environment = [
      { name = "RESULTS_BUCKET", value = var.can_results_bucket },
      { name = "PROJECTS_TABLE", value = var.can_projects_table },
      { name = "PROJECTS_PK", value = var.can_projects_pk },
      { name = "FIRMWARE_KEY", value = var.can_firmware_key_template },
      { name = "AWS_REGION", value = data.aws_region.can.name },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.can_sim.name
        awslogs-region        = data.aws_region.can.name
        awslogs-stream-prefix = "can-sim"
      }
    }
  }])
}

output "can_ecr_push_commands" {
  value = <<-EOT
    aws ecr get-login-password --region ${data.aws_region.can.name} | docker login --username AWS --password-stdin ${split("/", aws_ecr_repository.can_sim.repository_url)[0]}
    docker build -t vecu-can-sim <chemin>/build/ecs
    docker tag vecu-can-sim:latest ${aws_ecr_repository.can_sim.repository_url}:latest
    docker push ${aws_ecr_repository.can_sim.repository_url}:latest
  EOT
}
