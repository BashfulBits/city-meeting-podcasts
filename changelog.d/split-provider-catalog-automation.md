- **Provider-catalog automation has its own workflow.** Automatic rate tightening and route
  removals moved from "Issue commands" to "LLM: provider catalog automation", so their failures
  show under their own name and reconciliations no longer add skipped "Issue commands" runs.
  `/apply` stays an issue command.
