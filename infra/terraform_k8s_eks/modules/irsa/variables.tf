variable "role_name"                 { type = string }
variable "oidc_provider_arn"         { type = string }
variable "oidc_provider_url"         { type = string }
variable "service_account_namespace" { type = string }
variable "service_account_name"      { type = string }
variable "bucket_arn"                { type = string }

variable "write_access" {
  description = "If true, the role also gets s3:PutObject and s3:DeleteObject on bucket objects. Default false (read-only) — set true only for the seed Job."
  type        = bool
  default     = false
}
