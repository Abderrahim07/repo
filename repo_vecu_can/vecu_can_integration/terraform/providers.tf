# À utiliser seulement dans un NOUVEAU dossier Terraform (si tu as déjà un providers.tf, n'ajoute pas celui-ci).
terraform {
  required_version = ">= 1.5"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }
  }
}

provider "aws" {
  region = "eu-west-3"
  # profile = "<ton-profil-aws>"   # si tu utilises un profil nommé (aws configure --profile ...)
}
