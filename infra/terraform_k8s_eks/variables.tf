variable "aws_region" {
  description = "AWS region to deploy into"
  type        = string
  default     = "us-west-2"
}

variable "cluster_name" {
  description = "Name prefix for all resources and the EKS cluster name"
  type        = string
  default     = "cmpe-eks"
}

variable "environment" {
  description = "Environment label (dev / staging / prod)"
  type        = string
  default     = "dev"
}

variable "kubernetes_version" {
  description = "EKS control-plane version. Set to a currently-supported version."
  type        = string
  default     = "1.34"
}

variable "cluster_admin_arns" {
  description = <<-EOT
    Extra IAM principal ARNs to grant cluster-admin via EKS Access Entries.
    The caller who runs `terraform apply` is granted admin automatically via
    bootstrap_cluster_creator_admin_permissions, so this list can stay empty
    for solo use. Add coworker / CI role ARNs here for shared clusters.
  EOT
  type        = list(string)
  default     = []
}

variable "models_bucket_name" {
  description = "S3 bucket for model weights (must be globally unique)."
  type        = string
  default     = "cmpe-io"
}

# ── Network ───────────────────────────────────────────────────────────────────

variable "vpc_cidr" {
  description = "CIDR block for the VPC"
  type        = string
  default     = "10.0.0.0/16"
}

variable "public_subnet_cidrs" {
  description = "CIDR blocks for public subnets (one per AZ, >= 2 AZs for EKS)"
  type        = list(string)
  default     = ["10.0.1.0/24", "10.0.2.0/24"]
}

variable "availability_zones" {
  description = "AZs to use (must match subnet count, >= 2)"
  type        = list(string)
  default     = ["us-west-2a", "us-west-2b"]
}

variable "cluster_endpoint_allowed_cidrs" {
  description = "CIDRs allowed to reach the EKS API endpoint. Restrict to your IP in dev."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

# ── Workers (managed node group, SPOT) ──────────────────────────────────────────

variable "worker_instance_types" {
  description = "Instance types for the spot node group (multiple = better spot availability)"
  type        = list(string)
  default     = ["t3.xlarge"]
}

variable "worker_count" {
  description = "Desired number of worker nodes"
  type        = number
  default     = 4
}

variable "worker_min" {
  description = "Minimum worker nodes"
  type        = number
  default     = 3
}

variable "worker_max" {
  description = "Maximum worker nodes"
  type        = number
  default     = 6
}

variable "root_volume_size_gb" {
  description = "Root EBS volume size (GB) per worker node"
  type        = number
  default     = 30
}

variable "addon_versions" {
  description = "Per-addon version pin (vpc-cni, coredns, kube-proxy, aws-ebs-csi-driver). Empty string ⇒ AWS-recommended latest for this k8s version. Discover current with: aws eks describe-addon-versions --kubernetes-version 1.34 --addon-name vpc-cni --query 'addons[].addonVersions[?compatibilities[0].defaultVersion].addonVersion' --output text"
  type        = map(string)
  default = {
    vpc-cni            = "v1.20.5-eksbuild.1"
    coredns            = "v1.12.4-eksbuild.10"
    kube-proxy         = "v1.34.6-eksbuild.2"
    aws-ebs-csi-driver = "v1.61.1-eksbuild.1"
  }
}
