terraform {
  required_version = ">= 1.5.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0"
    }
  }

  # Uncomment for remote state before any real run.
  # backend "s3" {
  #   bucket  = "your-tf-state-bucket"
  #   key     = "cmpe/eks/terraform.tfstate"
  #   region  = "us-west-2"
  #   encrypt = true
  # }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project     = var.cluster_name
      Environment = var.environment
      ManagedBy   = "terraform"
    }
  }
}

module "network" {
  source = "./modules/network"

  cluster_name        = var.cluster_name
  vpc_cidr            = var.vpc_cidr
  public_subnet_cidrs = var.public_subnet_cidrs
  availability_zones  = var.availability_zones
}

module "eks" {
  source = "./modules/eks"

  cluster_name                 = var.cluster_name
  kubernetes_version           = var.kubernetes_version
  subnet_ids                   = module.network.public_subnet_ids
  endpoint_public_access_cidrs = var.cluster_endpoint_allowed_cidrs
  cluster_admin_arns           = var.cluster_admin_arns

  worker_instance_types = var.worker_instance_types
  worker_desired        = var.worker_count
  worker_min            = var.worker_min
  worker_max            = var.worker_max
  worker_disk_gb        = var.root_volume_size_gb

  addon_versions = var.addon_versions
}

module "storage" {
  source      = "./modules/storage"
  bucket_name = var.models_bucket_name
}

# Two IRSA roles bound to two distinct ServiceAccounts in the cmpe namespace.
# Least-privilege: only the seed Job gets write access to the bucket; analyzer
# pods that just need to read the model files get a separate read-only role.
module "irsa_seed" {
  source                    = "./modules/irsa"
  role_name                 = "${var.cluster_name}-s3-seed"
  oidc_provider_arn         = module.eks.oidc_provider_arn
  oidc_provider_url         = module.eks.oidc_provider_url
  service_account_namespace = "cmpe"
  service_account_name      = "cmpe-s3-seed"
  bucket_arn                = module.storage.bucket_arn
  write_access              = true
}

module "irsa_reader" {
  source                    = "./modules/irsa"
  role_name                 = "${var.cluster_name}-s3-reader"
  oidc_provider_arn         = module.eks.oidc_provider_arn
  oidc_provider_url         = module.eks.oidc_provider_url
  service_account_namespace = "cmpe"
  service_account_name      = "cmpe-s3-reader"
  bucket_arn                = module.storage.bucket_arn
  write_access              = false
}
