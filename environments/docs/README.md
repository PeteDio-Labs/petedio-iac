# docs

Root for the docs site's hosting (`docs.pdlab.dev`), built from `modules/portfolio-site` with `directory_urls` and
`allow_inline_script` on. State key: `docs/terraform.tfstate`. Nothing in CI applies it. The site's code is
`PeteDio-Labs/docs`.

## Rollout

Each step needs Pedro's word. The Mac runs the AWS steps (`scripts/docs-site-setup.sh` covers step 5).

1. Merge the PR that adds this root. Its apply in `environments/homelab` makes the Access application and policy,
   the origin secret and the Cloudflare rule that sends it. The proxied record stays off.
2. On the Mac, export the secret, then apply with `attach_domain = false`. The root refuses an empty secret.

   ```bash
   cd environments/docs
   export TF_VAR_origin_secret="$(terraform -chdir=../homelab output -raw docs_origin_secret)"
   terraform apply -var aws_profile=<profile>
   ```

   It makes the bucket, the distribution and the deploy user. The distribution answers 403 to anyone without the secret.
3. Read `acm_validation_records` and `cloudfront_domain` from the outputs. Put them in the `locals` of
   `environments/homelab/cloudflare-docs.tf` and merge that PR. The apply there makes the validation record.
4. Apply again with `-var attach_domain=true`. It waits for the certificate. Then run
   `bash scripts/portfolio-deploy-key.sh --profile <profile> --repo PeteDio-Labs/docs --user petedio-docs-deploy`.
5. `bash scripts/docs-site-setup.sh --profile <profile> --app-id <id> --app-key <pem file>` sets the repository
   variables and the GitHub App secrets on `PeteDio-Labs/docs`.
6. Set `docs_site_live = true` in `environments/homelab/cloudflare-docs.tf`. The apply makes the proxied record, and
   the site answers behind the login.
7. Run the `deploy` workflow in `PeteDio-Labs/docs`.

## The origin boundary

CloudFront runs a viewer-request function that returns 403 unless the request carries `x-docs-origin` with the secret.
Cloudflare adds the header for `docs.pdlab.dev` after Access has checked the login, so the `cloudfront.net` address
answers 403. `scripts/test-portfolio-site-functions.sh` runs the rendered function under node and checks both cases.
To rotate the secret, run `terraform apply -replace=random_password.docs_origin` in `environments/homelab`, then apply
this root with the new value.
