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

# The deploy user's access to this table is placed by scripts/seed-aws-ci.sh (policy "studies-table"), not here.
# A Terraform grant would need the apply identity to write policies on the deploy user, which lets it grant anything.

output "studies_table" { value = aws_dynamodb_table.studies.name }
