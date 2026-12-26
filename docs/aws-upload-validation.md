# AWS upload validation

DataBridge can check the structure of a spreadsheet **before** it stores an import in SQL Server.
This is opt-in. The default app and all guest workspaces process files locally. Enabling the check
sends the full contents of each admin upload to the configured AWS region. Only enable it where
that transfer is appropriate. The cloud resources can incur charges.

## How it works

1. The app checks the extension, name length and upload size. The AWS path accepts up to
   5 MiB even if the local limit is higher.
2. The app writes a temporary copy to the private, encrypted S3 bucket under a random
   `incoming/<id>.csv` or `.xlsx` key. It invokes Lambda synchronously with the key, byte count
   and SHA-256 digest. No S3 event trigger is needed.
3. Lambda fetches the object and verifies its size and digest. It checks UTF-8 CSV structure
   or reads the first Excel worksheet, requiring a header and data. It limits workbooks to
   2,048 archive entries and 200 MiB of declared expanded data. This check does not scan for
   malware or validate individual customer fields.
4. The app verifies the returned digest and attempts to delete the S3 copy, including on errors
   and cancellations. A one-day S3 lifecycle rule covers abandoned uploads. Expiration is
   asynchronous. SQL Server retains the original bytes according to the existing retention settings.
5. Only accepted files enter the existing batch, audit and Hangfire workflow. Mapping,
   duplicate detection, review and commit still run in DataBridge.

| Upload result | API behavior |
|---|---|
| Accepted and queued | `202` with a batch ID. Parsing and row validation can still fail later. |
| Invalid file structure or empty file | `400`. Check the header and first data row, or re-export as UTF-8 CSV. |
| Too large or unsupported extension | `413` or `415` before any AWS call. |
| AWS unavailable, integrity mismatch or unexpected reply | `503`. No batch is created. Retry after the problem is resolved. |

The app allows 40 seconds for the upload and invocation, then a separate five seconds for cleanup.
A deletion failure logs a warning without discarding an accepted import. The Lambda timeout is 20 seconds.

## Offline checks

Run from the repository root with .NET 10 and Python 3.11 or newer. The CI runtime for Python is 3.13.
After dependency installation, the checks use synthetic data and substitutes for AWS and SQL Server.
They require no cloud credentials.

```bash
dotnet build checks/AwsPreflight -warnaserror
dotnet run --no-build --project checks/AwsPreflight
python3 -m pip install cfn-lint==1.64.0
python3 -B -m unittest discover -s infra/aws/tests -v
AWS_DEFAULT_REGION=us-east-1 AWS_EC2_METADATA_DISABLED=true cfn-lint -t infra/aws/template.yaml --non-zero-exit-code warning
```

## Deploy to a sandbox

The [SAM template](../infra/aws/template.yaml) creates the bucket, Lambda, application policy,
execution role, log group, dashboard and alarms. It does not deploy DataBridge or change an existing
role. Use a deployment identity with permission to create these resources. Review the proposed
changes before confirming. The following example uses AWS CLI, SAM CLI and Python 3.13.

```bash
export AWS_REGION=us-east-1
export STACK=databridge-upload-check
aws sts get-caller-identity
sam build --template-file infra/aws/template.yaml
sam deploy --template-file .aws-sam/build/template.yaml --stack-name "$STACK" \
  --region "$AWS_REGION" --resolve-s3 --capabilities CAPABILITY_IAM --confirm-changeset
aws cloudformation describe-stacks --stack-name "$STACK" --region "$AWS_REGION" \
  --query 'Stacks[0].Outputs' --output table
```

Attach the **AppPolicyArn** output to the application workload role in that account.
This policy grants upload and deletion under the temporary prefix and invocation of this function.
Lambda has separate read access. Use the SDK credential chain and a workload role or short-lived
credentials. Keep credentials out of the repository, app settings and container image.

Set the following values on the application process. For an existing local development setup,
use the middle column and run `dotnet run`. For a container with a workload role, export the last
column and include the Compose overlay.

| Stack output | App environment | Compose environment |
|---|---|---|
| Enable after deployment | `Import__AwsPreflight__Enabled=true` | Set automatically by the overlay |
| AwsRegion | `Import__AwsPreflight__Region` | `DATABRIDGE_AWS_REGION` |
| UploadBucketName | `Import__AwsPreflight__Bucket` | `DATABRIDGE_UPLOAD_BUCKET` |
| ValidatorFunctionName | `Import__AwsPreflight__FunctionName` | `DATABRIDGE_VALIDATOR` |

```bash
docker compose -f compose.yaml -f compose.aws.yaml up -d --build --wait
```

The overlay supplies configuration only. It does not forward host credentials to containers.
If a required setting is blank, startup fails. The default Compose file needs no AWS setup.

## Verify and monitor

Sign in as an admin in an isolated test environment. Upload the repository's
[CSV](../customers-sample.csv) and [Excel](../customers-sample.xlsx) examples. Confirm that each
creates one batch. Try a CSV with only a header and confirm that it creates none. Verify that
the temporary prefix is empty using an authorized operator identity.

Open **DashboardName** in CloudWatch. It shows decisions, Lambda errors and throttles, and p95 duration.
**ValidatorLogGroup** retains logs for 14 days. The validator emits only a fixed reason code and
metrics. It omits file names, keys, digests and row values. The custom metrics count invocations
across stacks in the same account and region. They do not count committed imports. Upload failures
before Lambda runs and cleanup failures appear in application logs.

The error and throttle alarms enter ALARM on one event in a five-minute period. They have no
notification targets by default. Connect an approved notification channel if needed.

## Disable or remove

Disable the setting or omit the overlay and recreate the app. This leaves existing SQL imports
intact. To remove the sandbox, detach the application policy, confirm there are no pending
uploads and empty the temporary bucket after verifying its contents. Then delete the sandbox stack
with `sam delete --stack-name "$STACK" --region "$AWS_REGION"`.
