- **H15 blind review: normalize transcript case.** The H15 evaluation now lower-cases both
  candidate transcripts before display and stored metrics. Provider transcripts are often ALL
  CAPS while our ASR output has mixed case, which let reviewers tell them apart and broke the
  blind A/B test. WER and the L2 CTC aligner already compare lower-cased text, so scores are
  unchanged. Existing reviewed samples are not re-rendered; future evaluation runs show the
  normalized text in the review page, stored metrics, gold text and correction draft.
