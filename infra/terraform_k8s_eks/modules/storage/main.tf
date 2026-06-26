resource "aws_s3_bucket" "models" {
  bucket        = var.bucket_name
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "models" {
  bucket                  = aws_s3_bucket.models.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "models" {
  bucket = aws_s3_bucket.models.id

  rule {
    id     = "abort-incomplete-multipart"
    status = "Enabled"

    # Empty filter = applies to every object. The AWS provider requires either
    # filter or prefix to be present on every rule (warning otherwise, error
    # in a future provider version).
    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}
