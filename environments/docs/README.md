# docs

Root for the docs site's hosting (`docs.pdlab.dev`), built from `modules/portfolio-site` with `directory_urls` and
`allow_inline_script` on. State key: `docs/terraform.tfstate`. Nothing in CI applies it. The site's code is
`PeteDio-Labs/docs`.

## Rollout

Each step needs Pedro's word. The Mac runs them (`scripts/docs-site-setup.sh` covers steps 3 and 4).

1. `terraform -chdir=environments/docs apply -var aws_profile=<profile>` with `attach_domain = false`. It makes
   the bucket, the distribution and the deploy user.
2. Read `acm_validation_records` and `cloudfront_domain` from the outputs. Put them in the `locals` of
   `environments/homelab/cloudflare-docs.tf` and merge that PR. The apply there makes the Access application first,
   then the validation record.
3. `terraform -chdir=environments/docs apply -var aws_profile=<profile> -var attach_domain=true`. It waits for the
   certificate. Then `bash scripts/portfolio-deploy-key.sh --profile <profile> --repo PeteDio-Labs/docs --user petedio-docs-deploy`.
4. `bash scripts/docs-site-setup.sh --profile <profile> --app-id <id> --app-key <pem file>` sets the repository
   variables and the GitHub App secrets on `PeteDio-Labs/docs`.
5. Set `docs_site_live = true` in `environments/homelab/cloudflare-docs.tf`. The apply makes the proxied record, and
   the site answers behind the login.
6. Run the `deploy` workflow in `PeteDio-Labs/docs`.

## Known gap

The `cloudfront.net` address answers without the Cloudflare login. Treat the address as unlisted, not secret. A
follow-up adds a header that Cloudflare sends and CloudFront requires, so only the proxied hostname gets through.
