variable "cluster_name"                 { type = string }
variable "kubernetes_version"           { type = string }
variable "subnet_ids"                   { type = list(string) }
variable "endpoint_public_access_cidrs" { type = list(string) }
variable "cluster_admin_arns"           { type = list(string) }

variable "worker_instance_types" { type = list(string) }
variable "worker_desired"        { type = number }
variable "worker_min"            { type = number }
variable "worker_max"            { type = number }
variable "worker_disk_gb"        { type = number }

variable "addon_versions" {
  description = "Per-addon version pin. Empty string ⇒ use AWS-recommended latest for the cluster's k8s version (resolved via data.aws_eks_addon_version)."
  type        = map(string)
  default = {
    vpc-cni    = ""
    coredns    = ""
    kube-proxy = ""
  }
}
