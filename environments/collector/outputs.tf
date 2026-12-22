output "instance_id" {
  description = "The host. Open a shell with: aws ssm start-session --target <id>."
  value       = aws_instance.host.id
}

output "bucket" {
  description = "Config the host syncs."
  value       = aws_s3_bucket.this.bucket
}

output "parameter_prefix" {
  description = "SSM prefix the host reads. The seed script writes tunnel_token here."
  value       = local.param_prefix
}
