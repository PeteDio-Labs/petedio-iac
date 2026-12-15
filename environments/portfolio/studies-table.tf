# Case-study read model. The portfolio repo stays the source of truth: its deploy workflow seeds one row per
# study before the build, and the build reads the rows back to print "Last updated" on each study page.
# A row's `modified` changes only when its content hash changes, so a re-seed with no edits keeps the date.
# A later Lambda behind /api/* reads the same table (option B); no function exists yet.
resource "aws_dynamodb_table" "studies" {
  name         = local.studies_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "slug"

  attribute {
    name = "slug"
    type = "S"
  }

  # Git holds every study, so the table can be rebuilt by a re-seed. Point-in-time recovery stays off.
  point_in_time_recovery {
    enabled = false
  }

  tags = { project = "petedio-portfolio" }
}

locals {
  studies_name = "petedio-portfolio-studies"
}

# The deploy user seeds and reads this one table and nothing else in DynamoDB. Terraform never makes its key.
data "aws_iam_policy_document" "studies" {
  statement {
    sid       = "SeedAndReadStudies"
    actions   = ["dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem", "dynamodb:DeleteItem"]
    resources = [aws_dynamodb_table.studies.arn]
  }
}

resource "aws_iam_user_policy" "studies" {
  name   = "studies-table"
  user   = module.portfolio.deploy_user_name
  policy = data.aws_iam_policy_document.studies.json
}

output "studies_table" { value = aws_dynamodb_table.studies.name }
