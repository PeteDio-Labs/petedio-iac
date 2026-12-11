# offsite-backup

The offsite bucket for what the lab cannot rebuild: Plane's database, Plane's attachments and the
Terraform state. Runbook: `docs/runbooks/offsite-backup.md`.

Apply by hand from the Mac with the admin profile. Nothing here runs from CI.

```bash
cd environments/offsite-backup
export AWS_PROFILE_NAME=dreamitshipit
# The S3 backend reads AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY for MinIO. Export the MinIO keys
# from Vault first, as for the other AWS roots.
terraform init
terraform plan  -var aws_profile=$AWS_PROFILE_NAME
terraform apply -var aws_profile=$AWS_PROFILE_NAME
```

It creates one private bucket (versioned, SSE-S3, TLS only, public access blocked, 35-day expiry) and one IAM user
whose only permission is `s3:PutObject` on `plane-db/`, `plane-files/`, `tfstate/` and `status/`.
