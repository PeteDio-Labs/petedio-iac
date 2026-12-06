#!/usr/bin/env bash
# Set the docs repo's deploy variables and place its GitHub App key (docs site).
#
# Pedro runs it on the Mac after environments/docs is applied and the deploy key exists
# (scripts/portfolio-deploy-key.sh --repo PeteDio-Labs/docs --user petedio-docs-deploy). The file has no
# executable bit, so call it with bash:
#   bash scripts/docs-site-setup.sh --profile dreamitshipit --app-id 123456 --app-key ~/Downloads/docs-app.pem
#   bash scripts/docs-site-setup.sh --profile dreamitshipit --check   # read only
#
# It sets the repository variables BUCKET, DISTRIBUTION_ID, DEPLOY_IDENTITY_ARN and DOCS_APP_ID, and the
# `production` environment secret DOCS_APP_PRIVATE_KEY. The key goes from the file into `gh secret set` on
# stdin. The script never prints it and never puts it in a command line.
#
# FAILS CLOSED. It exits non-zero unless the read-back shows every variable set and the secret present.
# It prints what it examined at each step.
set -uo pipefail
set +x

repo="PeteDio-Labs/docs"
env_name="production"
profile=""
app_id=""
app_key=""
check=0

while [ $# -gt 0 ]; do
  case "$1" in
    --profile) [ $# -ge 2 ] || { echo "--profile needs a value." >&2; exit 2; }; profile="$2"; shift 2 ;;
    --app-id) [ $# -ge 2 ] || { echo "--app-id needs a value." >&2; exit 2; }; app_id="$2"; shift 2 ;;
    --app-key) [ $# -ge 2 ] || { echo "--app-key needs a file." >&2; exit 2; }; app_key="$2"; shift 2 ;;
    --check) check=1; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -n "$profile" ] || { echo "--profile is required (the AWS CLI profile for account 847547470418)." >&2; exit 2; }
for c in aws gh terraform python3; do command -v "$c" >/dev/null || { echo "$c is not installed." >&2; exit 1; }; done
gh auth status >/dev/null 2>&1 || { echo "gh is not signed in." >&2; exit 1; }

account=$(aws --profile "$profile" sts get-caller-identity --query Account --output text 2>/dev/null) || { echo "aws profile '$profile' is not signed in." >&2; exit 1; }
[ "$account" = "847547470418" ] || { echo "Profile '$profile' is account '$account', not 847547470418. Stopping." >&2; exit 1; }
echo "account: $account"

root="$(cd "$(dirname "$0")/.." && pwd)"
# The S3 backend reads AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY for MinIO, so no AWS profile is set here.
tferr=$(mktemp)
out=$(terraform -chdir="$root/environments/docs" output -json 2>"$tferr") || { echo "terraform output failed: $(tail -n 2 "$tferr")" >&2; echo "Export the MinIO state keys and run terraform init in environments/docs on a host that reaches MinIO." >&2; rm -f "$tferr"; exit 1; }
rm -f "$tferr"
getout() { printf '%s' "$out" | python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]]["value"])' "$1"; }
bucket=$(getout bucket) || exit 1
dist=$(getout distribution_id) || exit 1
user=$(getout deploy_user_name) || exit 1
[ -n "$bucket" ] && [ -n "$dist" ] && [ -n "$user" ] || { echo "An output is empty. Apply environments/docs first." >&2; exit 1; }
arn=$(aws --profile "$profile" iam get-user --user-name "$user" --query User.Arn --output text) || { echo "IAM user '$user' does not exist." >&2; exit 1; }
echo "read bucket, distribution and deploy user from the outputs (user $user)"

# The App key goes on the production environment, so the environment must deploy only from main. Read it before
# anything is stored, in --check mode too.
pol="repos/$repo/environments/$env_name/deployment-branch-policies"
policies=$(gh api "$pol" --jq '[.branch_policies[] | "\(.name):\(.type)"] | join(",")' 2>/dev/null) || { echo "Could not read the deployment branch policies. Run portfolio-deploy-key.sh for this repo first: it creates the environment." >&2; exit 1; }
[ "$policies" = "main:branch" ] || { echo "Environment $env_name allows '$policies', not only main:branch. Nothing was stored." >&2; exit 1; }
echo "environment $env_name deploys only from: $policies"

if [ "$check" -eq 0 ]; then
  [ -n "$app_id" ] && [ -n "$app_key" ] || { echo "--app-id and --app-key are required unless you pass --check." >&2; exit 2; }
  [ -r "$app_key" ] || { echo "Cannot read the App key file." >&2; exit 1; }
  head -1 "$app_key" | grep -q "BEGIN .*PRIVATE KEY" || { echo "The file is not a PEM private key." >&2; exit 1; }
  case "$app_id" in *[!0-9]*|"") echo "--app-id is the App's numeric ID." >&2; exit 2 ;; esac
  gh variable set BUCKET --repo "$repo" --body "$bucket" >/dev/null || exit 1
  gh variable set DISTRIBUTION_ID --repo "$repo" --body "$dist" >/dev/null || exit 1
  gh variable set DEPLOY_IDENTITY_ARN --repo "$repo" --body "$arn" >/dev/null || exit 1
  gh variable set DOCS_APP_ID --repo "$repo" --body "$app_id" >/dev/null || exit 1
  gh secret set DOCS_APP_PRIVATE_KEY --repo "$repo" --env "$env_name" < "$app_key" >/dev/null || exit 1
  echo "wrote four variables and one environment secret"
fi

fail=0
vars=$(gh variable list --repo "$repo" --json name --jq '.[].name') || exit 1
for v in BUCKET DISTRIBUTION_ID DEPLOY_IDENTITY_ARN DOCS_APP_ID; do
  printf '%s\n' "$vars" | grep -qx "$v" && echo "ok   variable $v" || { echo "MISSING variable $v"; fail=1; }
done
secrets=$(gh secret list --repo "$repo" --env "$env_name" --json name --jq '.[].name') || exit 1
for s in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY DOCS_APP_PRIVATE_KEY; do
  printf '%s\n' "$secrets" | grep -qx "$s" && echo "ok   secret $s on $env_name" || { echo "MISSING secret $s on $env_name"; fail=1; }
done
[ "$fail" -eq 0 ] || { echo "Read-back failed. Something above is missing." >&2; exit 1; }
echo "read back 4 variables and 3 secrets: all present"
