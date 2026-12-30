- **Record Granicus clips with no file as missing.** `DownloadFile.php` redirects such a clip to the
  tenant's folder, which was retried as `rate_limited`. The Worker's own 404 no longer counts as
  proof a file is gone. Stored audio failures are retried once (`AUDIO_HANDLING_REVISION` 8).
