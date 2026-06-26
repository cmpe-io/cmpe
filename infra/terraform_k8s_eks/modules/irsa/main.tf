# IAM role for the cmpe-s3 ServiceAccount to access the models bucket.
# The trust policy ties the role to a specific SA in a specific namespace via
# the cluster's OIDC provider — no static keys, no IAM user.

data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [var.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${var.oidc_provider_url}:sub"
      values   = ["system:serviceaccount:${var.service_account_namespace}:${var.service_account_name}"]
    }

    condition {
      test     = "StringEquals"
      variable = "${var.oidc_provider_url}:aud"
      values   = ["sts.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "this" {
  name               = var.role_name
  assume_role_policy = data.aws_iam_policy_document.trust.json
}

data "aws_iam_policy_document" "s3" {
  statement {
    actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
    resources = [var.bucket_arn]
  }
  statement {
    # Reads are always granted; writes only when write_access=true (seed Job).
    actions = concat(
      ["s3:GetObject"],
      var.write_access ? ["s3:PutObject", "s3:DeleteObject"] : [],
    )
    resources = ["${var.bucket_arn}/*"]
  }
}

resource "aws_iam_policy" "s3" {
  name   = "${var.role_name}-s3"
  policy = data.aws_iam_policy_document.s3.json
}

resource "aws_iam_role_policy_attachment" "s3" {
  role       = aws_iam_role.this.name
  policy_arn = aws_iam_policy.s3.arn
}
