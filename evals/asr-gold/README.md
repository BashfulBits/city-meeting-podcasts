# ASR gold set

Human-transcribed speech from public meetings, used to choose the fresh-ASR decode settings
(review/67). Do not edit `gold` to match a model.

| File | Contents |
|---|---|
| `samples.jsonl` | 109 windows of about 30 s from 42 sources: details, `gold` text, `v3_text` |
| `spanish.jsonl` | 35 Spanish or bilingual windows, no gold text |
| `audio/<sample_id>.opus` | the scored window |
| `agendas/<sample_id>.txt` | the meeting's agenda text, an input to the names list |

## How it was transcribed

Each window started from the stored `ASR_PIPELINE_VERSION` 3 transcript (`v3_text`) and was
corrected by ear, so scores for `v3_text` itself are flattered and not comparable. Fillers (um, uh)
were left out. `[?]` marks a word that could not be made out and matches anything when scoring.

## Use

```bash
# audio as the decoder saw it: 245 s before the window, then the window, plus 5 s
python evals/asr-gold/fetch_context.py /tmp/asr-context
# score a run: a directory of <sample_id>.json files, each {"text": "<words in the window>"}
python evals/asr-gold/score.py path/to/run [path/to/baseline-run]
```

`window` and `context_start` are seconds on the served audio at `audio_url`. If that object has
been replaced, only the `.opus` window remains.
