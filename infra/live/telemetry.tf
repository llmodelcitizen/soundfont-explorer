locals {
  monitored = concat([module.circuit_breaker.telemetry], module.render_fleet[*].telemetry)
}

module "telemetry" {
  source         = "../modules/telemetry"
  project_prefix = var.project_prefix
  alert_email    = var.alert_email
  archive        = aws_s3_bucket.logs.id
  site           = module.site.bucket_name
  distribution   = module.site.distribution_id
  projects = concat([var.project_prefix],
    var.enable_admin ? ["${var.project_prefix}-admin"] : [],
  var.enable_render_fleet ? ["${var.project_prefix}-render"] : [])
  buckets = concat([module.site.bucket_name, aws_s3_bucket.logs.id],
  module.admin[*].bucket, module.render_fleet[*].fonts_bucket)
  functions = local.monitored[*].function
  rules     = local.monitored[*].rule
  groups    = concat(local.monitored[*].group, module.render_fleet[*].log_group)

  depends_on = [aws_s3_bucket_versioning.logs, aws_s3_bucket_server_side_encryption_configuration.logs]
}

# Cost Explorer can take a day to discover a newly deployed key.
variable "logging_tag_available" {
  type        = bool
  default     = false
  description = "Set permanently in the overlay once ListCostAllocationTags discovers explorer-logging."
}

resource "aws_ce_cost_allocation_tag" "logging" {
  count   = var.logging_tag_available ? 1 : 0
  tag_key = "explorer-logging"
  status  = "Active"
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_budgets_budget" "logging" {
  name         = "${var.project_prefix}-logging-monthly"
  budget_type  = "COST"
  limit_amount = "10.00"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  cost_filter {
    name   = "TagKeyValue"
    values = [format("user:explorer-logging$%s", var.project_prefix)]
  }
  cost_types {
    include_tax      = false
    include_support  = false
    include_credit   = true
    include_refund   = true
    include_discount = true
    use_amortized    = false
    use_blended      = false
  }
  notification {
    notification_type          = "ACTUAL"
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    subscriber_email_addresses = [var.alert_email]
  }
}
