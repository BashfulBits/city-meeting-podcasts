- **Karpo packets may hold moment `supported` and `publishable` questions.** `KarpoBackend` and
  the batch worker's binding check (`workers/decision-batch/cloud_batch.py`) accept T1 yes/no
  moment questions as well as tag `supported`, so the judge evaluation cohort can ask both Karpo
  models its 140 moment questions. Nothing routes production moments to Karpo; the adapter recipe
  name `karpo-tag-v1` and every deployment pin are unchanged. The worker change takes effect only
  after the Karpo image is rebuilt and both jobs and pins are redeployed (workers/decision-batch
  README). No pipeline-version bump, no stored record or audio invalidation.
