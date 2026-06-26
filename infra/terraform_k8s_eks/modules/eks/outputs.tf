output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "cluster_endpoint" {
  value = aws_eks_cluster.this.endpoint
}

output "cluster_ca" {
  value = aws_eks_cluster.this.certificate_authority[0].data
}

output "oidc_provider_arn" {
  value = aws_iam_openid_connect_provider.oidc.arn
}

# Issuer host (no scheme) — used to build IRSA trust-policy conditions.
output "oidc_provider_url" {
  value = replace(aws_eks_cluster.this.identity[0].oidc[0].issuer, "https://", "")
}

output "console_admin_role_name" {
  value = aws_iam_role.console_admin.name
}

output "console_admin_role_arn" {
  value = aws_iam_role.console_admin.arn
}

# Paste this URL into the browser (signed in as root or any IAM user of this
# account) to switch into the cluster-admin role for the EKS web console.
output "console_switch_role_url" {
  value = "https://signin.aws.amazon.com/switchrole?roleName=${aws_iam_role.console_admin.name}&account=${data.aws_caller_identity.current.account_id}&displayName=${var.cluster_name}-admin"
}
