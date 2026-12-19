# Independent of the website and admin buckets. No expiration, including older versions.
resource "aws_s3_bucket" "logs" {
  bucket = "${var.project_prefix}-logs-${data.aws_caller_identity.current.account_id}"
  tags   = { explorer-logging = var.project_prefix }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "logs" {
  bucket                  = aws_s3_bucket.logs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "logs" {
  bucket = aws_s3_bucket.logs.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "logs" {
  bucket = aws_s3_bucket.logs.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_cloudwatch_log_delivery_source" "site" {
  tags         = { explorer-logging = var.project_prefix }
  name         = "${var.project_prefix}-access"
  log_type     = "ACCESS_LOGS"
  resource_arn = module.site.distribution_arn
}

resource "aws_s3_bucket_policy" "logs" {
  bucket = aws_s3_bucket.logs.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Sid       = "ProtectArchiveVersions"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutLifecycleConfiguration"]
      Resource  = [aws_s3_bucket.logs.arn, "${aws_s3_bucket.logs.arn}/*"]
      }], [for rule in [
      { sid = "AWSLogDeliveryAclCheck", actions = ["s3:GetBucketAcl", "s3:ListBucket"], path = "" },
      { sid = "AWSLogDeliveryWrite", actions = ["s3:PutObject"], path = "/cloudfront/*" }
      ] : {
      Sid       = rule.sid
      Effect    = "Allow"
      Principal = { Service = "delivery.logs.amazonaws.com" }
      Action    = rule.actions
      Resource  = "${aws_s3_bucket.logs.arn}${rule.path}"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:aws:logs:us-east-1:${data.aws_caller_identity.current.account_id}:delivery-source:*" }
      }
    }])
  })
  depends_on = [aws_s3_bucket_public_access_block.logs]
}

resource "aws_cloudwatch_log_delivery_destination" "site" {
  tags          = { explorer-logging = var.project_prefix }
  name          = "${var.project_prefix}-access"
  output_format = "json"
  delivery_destination_configuration {
    destination_resource_arn = "${aws_s3_bucket.logs.arn}/cloudfront"
  }
  depends_on = [aws_s3_bucket_policy.logs, aws_s3_bucket_versioning.logs, aws_s3_bucket_server_side_encryption_configuration.logs]
}

resource "aws_cloudwatch_log_delivery" "site" {
  tags                     = { explorer-logging = var.project_prefix }
  delivery_source_name     = aws_cloudwatch_log_delivery_source.site.name
  delivery_destination_arn = aws_cloudwatch_log_delivery_destination.site.arn
  # Publish and verify the privacy notice before opting in. Never log cookies or request queries.
  record_fields = concat([
    "date", "time", "x-edge-location", "sc-bytes", "cs-method", "cs-uri-stem",
    "sc-status", "x-edge-result-type", "x-edge-request-id", "cs-protocol",
    "cs-bytes", "time-taken", "x-edge-response-result-type", "cs-protocol-version",
    "time-to-first-byte", "x-edge-detailed-result-type", "sc-content-type",
    "sc-content-len", "sc-range-start", "sc-range-end"
  ], var.viewer_disclosure_verified ? ["c-ip", "cs(User-Agent)", "cs(Referer)", "c-country"] : [])
}

output "logs_bucket" {
  value = aws_s3_bucket.logs.id
}
