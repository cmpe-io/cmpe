data "aws_partition" "current" {}

# ── Control-plane IAM role ──────────────────────────────────────────────────────
data "aws_iam_policy_document" "cluster_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "cluster" {
  name               = "${var.cluster_name}-eks-cluster"
  assume_role_policy = data.aws_iam_policy_document.cluster_assume.json
}

resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonEKSClusterPolicy"
}

# ── Cluster ─────────────────────────────────────────────────────────────────────
resource "aws_eks_cluster" "this" {
  name     = var.cluster_name
  role_arn = aws_iam_role.cluster.arn
  version  = var.kubernetes_version

  # API-only auth — no aws-auth ConfigMap. Caller of `terraform apply` gets
  # cluster-admin automatically (and shows up in the AWS Console). Additional
  # principals are granted via aws_eks_access_entry below.
  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = true
  }

  vpc_config {
    subnet_ids              = var.subnet_ids
    endpoint_public_access  = true
    endpoint_private_access = true
    public_access_cidrs     = var.endpoint_public_access_cidrs
  }

  depends_on = [aws_iam_role_policy_attachment.cluster]
}

# Extra cluster admins (coworkers / CI roles). The cluster creator is already
# admin via bootstrap above — only put additional principals here.
resource "aws_eks_access_entry" "admin" {
  for_each      = toset(var.cluster_admin_arns)
  cluster_name  = aws_eks_cluster.this.name
  principal_arn = each.value
  type          = "STANDARD"
}

resource "aws_eks_access_policy_association" "admin" {
  for_each      = toset(var.cluster_admin_arns)
  cluster_name  = aws_eks_cluster.this.name
  principal_arn = each.value
  policy_arn    = "arn:${data.aws_partition.current.partition}:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"

  access_scope {
    type = "cluster"
  }

  depends_on = [aws_eks_access_entry.admin]
}

# ── OIDC provider (enables IRSA) ─────────────────────────────────────────────────
data "tls_certificate" "oidc" {
  url = aws_eks_cluster.this.identity[0].oidc[0].issuer
}

resource "aws_iam_openid_connect_provider" "oidc" {
  url             = aws_eks_cluster.this.identity[0].oidc[0].issuer
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = [data.tls_certificate.oidc.certificates[0].sha1_fingerprint]
}

# ── Worker node IAM role ─────────────────────────────────────────────────────────
data "aws_iam_policy_document" "node_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "node" {
  name               = "${var.cluster_name}-eks-node"
  assume_role_policy = data.aws_iam_policy_document.node_assume.json
}

resource "aws_iam_role_policy_attachment" "node" {
  for_each = toset([
    "AmazonEKSWorkerNodePolicy",
    "AmazonEKS_CNI_Policy",
    "AmazonEC2ContainerRegistryReadOnly",
  ])
  role       = aws_iam_role.node.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/${each.value}"
}

# ── Managed node group (SPOT) ────────────────────────────────────────────────────
# capacity_type=SPOT bids at the on-demand price as a cap, so it never costs more
# than on-demand. Spot reclaim is tolerated by min<desired and max_unavailable=1.
resource "aws_eks_node_group" "this" {
  cluster_name    = aws_eks_cluster.this.name
  node_group_name = "${var.cluster_name}-spot"
  node_role_arn   = aws_iam_role.node.arn
  subnet_ids      = var.subnet_ids

  capacity_type  = "SPOT"
  instance_types = var.worker_instance_types
  disk_size      = var.worker_disk_gb

  scaling_config {
    desired_size = var.worker_desired
    min_size     = var.worker_min
    max_size     = var.worker_max
  }

  update_config {
    max_unavailable = 1
  }

  depends_on = [aws_iam_role_policy_attachment.node]
}

# ── Core managed addons ──────────────────────────────────────────────────────────
# AWS-recommended latest version for the cluster's k8s version, captured at
# apply time. To freeze a specific version (e.g. for prod), set the
# `addon_versions` variable in terraform.tfvars; an explicit non-empty value
# wins over the data-source default.
data "aws_eks_addon_version" "default" {
  for_each = toset(["vpc-cni", "coredns", "kube-proxy", "aws-ebs-csi-driver"])

  addon_name         = each.value
  kubernetes_version = aws_eks_cluster.this.version
  most_recent        = true
}

resource "aws_eks_addon" "this" {
  for_each = toset(["vpc-cni", "coredns", "kube-proxy"])

  cluster_name = aws_eks_cluster.this.name
  addon_name   = each.value
  addon_version = coalesce(
    lookup(var.addon_versions, each.value, ""),
    data.aws_eks_addon_version.default[each.value].version,
  )
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"

  depends_on = [aws_eks_node_group.this]
}

# ── EBS CSI driver ───────────────────────────────────────────────────────────────
# Required for dynamic PVC provisioning (Prometheus storage etc.). EKS 1.23+
# removed the in-tree aws-ebs provisioner; the CSI driver is now the only path.
# Bound to a dedicated IRSA role with the AWS-managed AmazonEBSCSIDriverPolicy.

data "aws_iam_policy_document" "ebs_csi_trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.oidc.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${replace(aws_iam_openid_connect_provider.oidc.url, "https://", "")}:sub"
      values   = ["system:serviceaccount:kube-system:ebs-csi-controller-sa"]
    }
    condition {
      test     = "StringEquals"
      variable = "${replace(aws_iam_openid_connect_provider.oidc.url, "https://", "")}:aud"
      values   = ["sts.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ebs_csi" {
  name               = "${var.cluster_name}-ebs-csi"
  assume_role_policy = data.aws_iam_policy_document.ebs_csi_trust.json
}

resource "aws_iam_role_policy_attachment" "ebs_csi" {
  role       = aws_iam_role.ebs_csi.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"
}

resource "aws_eks_addon" "ebs_csi" {
  cluster_name = aws_eks_cluster.this.name
  addon_name   = "aws-ebs-csi-driver"
  addon_version = coalesce(
    lookup(var.addon_versions, "aws-ebs-csi-driver", ""),
    data.aws_eks_addon_version.default["aws-ebs-csi-driver"].version,
  )
  service_account_role_arn    = aws_iam_role.ebs_csi.arn
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"

  depends_on = [aws_eks_node_group.this]
}

# ── Console-admin role for the AWS Web Console ───────────────────────────────
# EKS Access Entries don't support the root user. Standard pattern: create an
# IAM role any IAM identity in this account can assume (`Switch Role` in the
# console), and grant that role cluster-admin via an Access Entry. This way the
# kubernetes admin path is decoupled from whichever IAM identity ran terraform.
#
# Use: in AWS Console (even as root), top-right menu → Switch role →
#   Account: <this account>   Role: <var.cluster_name>-console-admin

data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "console_admin_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = ["arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }
}

resource "aws_iam_role" "console_admin" {
  name               = "${var.cluster_name}-console-admin"
  assume_role_policy = data.aws_iam_policy_document.console_admin_trust.json
  description        = "Assumed via Switch Role to view ${var.cluster_name} in the EKS console."
}

resource "aws_eks_access_entry" "console_admin" {
  cluster_name  = aws_eks_cluster.this.name
  principal_arn = aws_iam_role.console_admin.arn
  type          = "STANDARD"
}

resource "aws_eks_access_policy_association" "console_admin" {
  cluster_name  = aws_eks_cluster.this.name
  principal_arn = aws_iam_role.console_admin.arn
  policy_arn    = "arn:${data.aws_partition.current.partition}:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"

  access_scope { type = "cluster" }

  depends_on = [aws_eks_access_entry.console_admin]
}
