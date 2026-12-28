- **Storage errors no longer crash with `StreamingChecksumBody` (GH#887).** A B2/R2 error response
  carrying an `x-amz-checksum-*` header made botocore fail while parsing it, before its own retries
  ran. The S3 client now validates response checksums only when a call asks for it, so those errors
  are retried and report their real status. This crash caused most of the recent scheduled-workflow
  failures, including the TPU dispatcher hold. The `storage` extra now needs `boto3>=1.36`.
