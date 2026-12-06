# docs

Root for the docs site's hosting (`docs.pdlab.dev`), built from `modules/portfolio-site` with `directory_urls` and
`allow_inline_script` on. State key: `docs/terraform.tfstate`. Nothing in CI applies it. The site's code is
`PeteDio-Labs/docs`.

## Rollout

Each step needs Pedro's word. The Mac runs the AWS steps (`scripts/docs-site-setup.sh` covers step 5).

1. Merge the PR that adds this root. Its apply in `environments/homelab` makes the Access application and policy. The
   proxied record stays off.
2. On the Mac, check two things first. The zone's `http_request_late_transform` phase must hold no ruleset, because a zone
   has one per phase and this root takes it:

   ```bash
   curl -s -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" \
     "https://api.cloudflare.com/client/v4/zones/<zone id>/rulesets/phases/http_request_late_transform/entrypoint" | head -c 300
   ```

   An answer that says the ruleset was not found is the one you want. The token needs the zone's transform rules edit scope.
   The zone's SSL mode must be **Full (strict)**: on Flexible, Cloudflare sends the secret over plain HTTP. Then apply with
   `attach_domain = false`:

   ```bash
   cd environments/docs
   export VAULT_ADDR=https://192.168.50.223:8200 VAULT_CACERT=../homelab/vault-ca.crt
   export AWS_ACCESS_KEY_ID=<MinIO state key> AWS_SECRET_ACCESS_KEY=<MinIO state secret>
   export CLOUDFLARE_API_TOKEN="$(vault kv get -field=api_token kv/iac/cloudflare)"
   terraform init
   terraform apply -var aws_profile=<profile> -var cloudflare_zone_id=<zone id>
   ```

   It makes the origin secret, the Cloudflare rule that sends it, the bucket, the distribution and the deploy user.
   The distribution answers 403 to anyone without the secret.
3. Read `acm_validation_records` and `cloudfront_domain` from the outputs. Put them in the `locals` of
   `environments/homelab/cloudflare-docs.tf` and merge that PR. The apply there makes the validation record.
4. Apply again with `-var attach_domain=true` and the same exports. It waits for the certificate. Then run
   `bash scripts/portfolio-deploy-key.sh --profile <profile> --repo PeteDio-Labs/docs --user petedio-docs-deploy`.
5. `bash scripts/docs-site-setup.sh --profile <profile> --app-id <id> --app-key <pem file>` sets the repository
   variables and the GitHub App secrets on `PeteDio-Labs/docs`.
6. Set `docs_site_live = true` in `environments/homelab/cloudflare-docs.tf`. The apply makes the proxied record, and
   the site answers behind the login.
7. Run the `deploy` workflow in `PeteDio-Labs/docs`.

## The origin boundary

CloudFront runs a viewer-request function that returns 403 unless the request carries `x-docs-origin` with the secret.
A Cloudflare rule adds the header for `docs.pdlab.dev` after Access has checked the login, so the `cloudfront.net`
address answers 403. `scripts/test-portfolio-site-functions.sh` runs the rendered function under node and checks both
cases. To rotate the secret, run `terraform apply -replace=random_password.origin` in this root. Cloudflare and CloudFront
pick up the new value at different times, so the site answers 403 for a short while after a rotation.

`allow_inline_script` lets inline scripts run on this origin, because Starlight writes one for its theme switch. The sync
removes `script` tags and `on*` attributes from the Markdown it copies. A follow-up can swap the allowance for a hash of
that one script.
