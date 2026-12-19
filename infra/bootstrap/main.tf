# One-time bootstrap: the S3 bucket that holds the live Terraform state.
# Applied once from the workstation with LOCAL state (this directory's terraform.tfstate is gitignored).
terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "project_prefix" {
  description = "Stable AWS resource prefix. Changing it replaces persistent resources."
  type        = string
  default     = "soundfont-explorer"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,29}$", var.project_prefix))
    error_message = "Use up to 30 lowercase letters, digits or hyphens, starting with a letter."
  }
}

provider "aws" {
  region = "us-east-1"
}

data "aws_caller_identity" "current" {}

resource "aws_s3_bucket" "tfstate" {
  bucket = "${var.project_prefix}-tfstate-${data.aws_caller_identity.current.account_id}"

  # Everything in infra/live is reachable only through this bucket's contents. A plan that wants it
  # gone (a renamed resource, a stray destroy) must fail here, not be one "yes" away from orphaning
  # the whole account; delete the block deliberately if the bucket ever really has to go.
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "tfstate" {
  bucket = aws_s3_bucket.tfstate.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "tfstate" {
  bucket = aws_s3_bucket.tfstate.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "tfstate" {
  bucket                  = aws_s3_bucket.tfstate.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

output "bucket" {
  value = aws_s3_bucket.tfstate.bucket
}
