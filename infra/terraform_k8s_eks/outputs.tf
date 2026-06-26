output "cluster_name" {
  description = "EKS cluster name"
  value       = module.eks.cluster_name
}

output "cluster_endpoint" {
  description = "EKS API server endpoint"
  value       = module.eks.cluster_endpoint
}

output "region" {
  description = "AWS region"
  value       = var.aws_region
}

output "configure_kubectl" {
  description = "Run this to point kubectl at the cluster"
  value       = "aws eks update-kubeconfig --region ${var.aws_region} --name ${module.eks.cluster_name}"
}

output "s3_bucket_name" {
  description = "S3 bucket holding model weights"
  value       = module.storage.bucket_name
}

output "s3_bucket_region" {
  description = "Region of the S3 bucket"
  value       = var.aws_region
}

output "s3_seed_irsa_role_arn" {
  description = "IAM role for the cmpe-s3-seed SA (model-seed Job). Has s3:Put+Get on the bucket. Pass to helm as --set aws.irsa.seed.roleArn=..."
  value       = module.irsa_seed.role_arn
}

output "s3_reader_irsa_role_arn" {
  description = "IAM role for the cmpe-s3-reader SA (analyzer init containers). Read-only s3:Get. Pass to helm as --set aws.irsa.reader.roleArn=..."
  value       = module.irsa_reader.role_arn
}

output "oidc_provider_arn" {
  description = "EKS OIDC provider ARN (used by IRSA trust policies)"
  value       = module.eks.oidc_provider_arn
}

output "console_admin_role_arn" {
  description = "IAM role granting cluster-admin to the EKS web console. Assume it via 'Switch Role' in the AWS console (even from root)."
  value       = module.eks.console_admin_role_arn
}

output "console_switch_role_url" {
  description = "Open this in a browser (signed in to AWS) to switch into the EKS console-admin role in one click."
  value       = module.eks.console_switch_role_url
}
