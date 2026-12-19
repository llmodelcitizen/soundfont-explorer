terraform {
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 6.0" }
    archive = { source = "hashicorp/archive", version = "~> 2.4" }
  }
}

variable "project_prefix" { type = string }
variable "archive" { type = string }
variable "site" { type = string }
variable "alert_email" { type = string }
variable "distribution" { type = string }
variable "projects" { type = list(string) }
variable "buckets" { type = list(string) }
variable "functions" { type = list(string) }
variable "groups" { type = list(string) }
variable "rules" { type = list(string) }

data "aws_caller_identity" "current" {}

locals {
  name     = "${var.project_prefix}-telemetry"
  tags     = { explorer-logging = var.project_prefix }
  archive  = "arn:aws:s3:::${var.archive}"
  prefixes = ["metrics", "billing", "log-events", "catalog", "inventory", "manifests", "checkpoints", "completions"]
  roles    = { collect = "lambda", monitor = "lambda", run = "states", start = "events" }
  sources = {
    archive      = var.archive
    site         = var.site
    distribution = var.distribution
    project      = var.projects
    functions    = concat(var.functions, [for kind in ["collect", "monitor"] : "${local.name}-${kind}"])
    buckets      = var.buckets
    groups       = { for g in var.groups : g => "1970-01-01" }
    rules        = concat(var.rules, [for kind in ["collect", "monitor"] : "${local.name}-${kind}"])
  }
}

resource "aws_iam_role" "job" {
  for_each = local.roles
  name     = "${local.name}-${each.key}"
  tags     = local.tags
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "${each.value}.amazonaws.com" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "job" {
  for_each          = toset(["collect", "monitor"])
  name              = "/aws/lambda/${local.name}-${each.key}"
  retention_in_days = 0
  skip_destroy      = true
  tags              = local.tags
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_iam_role_policy" "lambda" {
  for_each = aws_cloudwatch_log_group.job
  role     = aws_iam_role.job[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${each.value.arn}:*"
      }, {
      Effect    = "Allow"
      Action    = ["s3:ListBucket"]
      Resource  = local.archive
      Condition = { StringLike = { "s3:prefix" = each.key == "collect" ? [for p in local.prefixes : "${p}/*"] : ["completions/daily/*", "cloudfront/*", "admin/*", "manifests/billing/*", "manifests/metrics/*"] } }
      }, {
      Effect   = "Allow"
      Action   = ["ec2:DescribeInstances"]
      Resource = "*"
      }], each.key == "collect" ? [
      { Effect = "Allow", Action = ["cloudwatch:GetMetricStatistics", "ce:GetCostAndUsage"], Resource = ["*"] },
      { Effect = "Allow", Action = ["logs:FilterLogEvents"], Resource = [for g in var.groups : "arn:aws:logs:us-east-1:${data.aws_caller_identity.current.account_id}:log-group:${g}:*"] },
      { Effect = "Allow", Action = ["s3:GetBucketVersioning"], Resource = [local.archive] },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = ["arn:aws:s3:::${var.site}/songs.json", "arn:aws:s3:::${var.site}/s/*/*.json"] },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"], Resource = [for p in local.prefixes : "${local.archive}/${p}/*"] }
      ] : [
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = ["${local.archive}/manifests/billing/*", "${local.archive}/manifests/metrics/*"] }
    ])
  })
}

data "archive_file" "code" {
  type        = "zip"
  source_dir  = "${path.module}/lambda"
  excludes    = ["__pycache__", "tests", "report.py", "access.py", "operator_tools.py"]
  output_path = "${path.root}/.terraform/telemetry.zip"
}

resource "aws_lambda_function" "job" {
  for_each         = aws_cloudwatch_log_group.job
  function_name    = "${local.name}-${each.key}"
  role             = aws_iam_role.job[each.key].arn
  runtime          = "python3.13"
  handler          = each.key == "collect" ? "collector.handler" : "monitor.handler"
  filename         = data.archive_file.code.output_path
  source_code_hash = data.archive_file.code.output_base64sha256
  timeout          = each.key == "collect" ? 900 : 180
  memory_size      = 512
  tags             = local.tags
  environment {
    variables = { SOURCES = jsonencode(local.sources) }
  }
  depends_on = [aws_iam_role_policy.lambda]
}

resource "aws_sqs_queue" "failures" {
  name                      = "${local.name}-failures"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
  tags                      = local.tags
}

resource "aws_iam_role_policy" "run" {
  role = aws_iam_role.job["run"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.job["collect"].arn },
      { Effect = "Allow", Action = "sqs:SendMessage", Resource = aws_sqs_queue.failures.arn }
    ]
  })
}

resource "aws_sfn_state_machine" "daily" {
  name     = local.name
  role_arn = aws_iam_role.job["run"].arn
  tags     = local.tags
  definition = jsonencode({
    StartAt        = "Collect"
    TimeoutSeconds = 14400
    States = {
      Collect = {
        Type     = "Task"
        Resource = aws_lambda_function.job["collect"].arn
        Retry    = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 10, BackoffRate = 2, MaxAttempts = 3, JitterStrategy = "FULL" }]
        Catch    = [{ ErrorEquals = ["States.ALL"], Next = "Queue", ResultPath = null }]
        Next     = "Finished"
      }
      Finished = {
        Type    = "Choice"
        Choices = [{ Variable = "$.done", BooleanEquals = true, Next = "Complete" }]
        Default = "Collect"
      }
      Complete = { Type = "Succeed" }
      Queue = {
        Type       = "Task"
        Resource   = "arn:aws:states:::sqs:sendMessage"
        Parameters = { QueueUrl = aws_sqs_queue.failures.url, "MessageBody.$" = "$.time" }
        Next       = "Failed"
      }
      Failed = { Type = "Fail" }
    }
  })
  depends_on = [aws_iam_role_policy.run]
}

resource "aws_iam_role_policy" "start" {
  role = aws_iam_role.job["start"].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "states:StartExecution", Resource = aws_sfn_state_machine.daily.arn }]
  })
}

resource "aws_cloudwatch_event_rule" "schedule" {
  for_each            = { collect = "cron(53 22 * * ? *)", monitor = "cron(45 23 * * ? *)" }
  name                = "${local.name}-${each.key}"
  schedule_expression = each.value
  tags                = local.tags
}

resource "aws_sqs_queue_policy" "delivery" {
  queue_url = aws_sqs_queue.failures.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sqs:SendMessage"
      Principal = { Service = "events.amazonaws.com" }
      Resource  = aws_sqs_queue.failures.arn
      Condition = { ArnEquals = { "aws:SourceArn" = [for r in aws_cloudwatch_event_rule.schedule : r.arn] } }
    }]
  })
}

resource "aws_cloudwatch_event_target" "daily" {
  for_each = aws_cloudwatch_event_rule.schedule
  rule     = each.value.name
  arn      = each.key == "collect" ? aws_sfn_state_machine.daily.arn : aws_lambda_function.job["monitor"].arn
  role_arn = each.key == "collect" ? aws_iam_role.job["start"].arn : null
  dead_letter_config {
    arn = aws_sqs_queue.failures.arn
  }
  depends_on = [aws_iam_role_policy.start, aws_sqs_queue_policy.delivery]
}

resource "aws_lambda_permission" "monitor" {
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.job["monitor"].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.schedule["monitor"].arn
}

resource "aws_sns_topic" "health" {
  name = "${local.name}-health"
  tags = local.tags
}

resource "aws_sns_topic_subscription" "health" {
  topic_arn = aws_sns_topic.health.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_metric_alarm" "health" {
  for_each = {
    backlog = ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.failures.name]
    failed  = ["AWS/States", "ExecutionsFailed", "StateMachineArn", aws_sfn_state_machine.daily.arn]
    overdue = ["AWS/States", "ExecutionsSucceeded", "StateMachineArn", aws_sfn_state_machine.daily.arn]
    stale   = ["AWS/Lambda", "Errors", "FunctionName", aws_lambda_function.job["monitor"].function_name]
    monitor = ["AWS/Lambda", "Invocations", "FunctionName", aws_lambda_function.job["monitor"].function_name]
  }
  alarm_name          = "${local.name}-${each.key}"
  namespace           = each.value[0]
  metric_name         = each.value[1]
  dimensions          = { (each.value[2]) = each.value[3] }
  comparison_operator = contains(["overdue", "monitor"], each.key) ? "LessThanThreshold" : "GreaterThanOrEqualToThreshold"
  threshold           = 1
  statistic           = each.key == "backlog" ? "Maximum" : "Sum"
  period              = contains(["overdue", "monitor"], each.key) ? 86400 : 300
  evaluation_periods  = 1
  treat_missing_data  = contains(["overdue", "monitor"], each.key) ? "breaching" : "notBreaching"
  alarm_actions       = [aws_sns_topic.health.arn]
  tags                = local.tags
}
