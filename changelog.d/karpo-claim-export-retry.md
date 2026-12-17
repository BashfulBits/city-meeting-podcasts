Fix: the decision-batch claim export now retries a failed Backblaze payload read (3 tries) and
reads each page's payloads in parallel, so one flaky read no longer leaves a whole Karpo claim
stuck unlaunched. The Worker now logs the real export error and returns it in the 503 message,
and the bridge's `admission_error` tick state carries that message instead of only the class name.
