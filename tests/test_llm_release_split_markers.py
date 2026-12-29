import json

from citypods.compute.llm_deferred import deferred_failure_key, terminal_failure_retry_allowed
from citypods.storage.routing import RoutingStorage
from scripts.llm_release_split_markers import release
from tests._cas_fake import MemStorage


def _marker(storage, recipe, **fields):
    body = {"recipe_hash": recipe, **fields}
    storage.put_cas(deferred_failure_key(recipe), json.dumps(body).encode(), "application/json")


def test_release_resets_only_blocked_markers_another_route_could_fix():
    storage = MemStorage()
    _marker(storage, "invalid", status="exhausted", failure_class="structured_output_invalid")
    _marker(storage, "timeout", status="exhausted", failure_class="provider_response_timeout")
    _marker(
        storage,
        "nested-timeout",
        status="exhausted",
        last_error_type="LLMDispatchTerminalError",
        diagnostic={"failure_class": "provider_response_timeout"},
    )
    _marker(storage, "rejected", status="exhausted", last_error_type="LLMStructuredOutputError")
    _marker(storage, "quota", status="quota_blocked", failure_class="own_tpm")
    _marker(storage, "other", status="exhausted", failure_class="auth")
    _marker(storage, "retrying", status="retryable", failure_class="structured_output_invalid")

    assert release(storage)["eligible"] == 4
    assert release(storage, apply=True)["released"] == 4
    after = release(storage)
    assert (after["eligible"], after["kept"]) == (0, 7)  # reset markers stay, no longer blocked
    reset = json.loads(storage.get_bytes(deferred_failure_key("invalid"))[0])
    assert (reset["status"], reset["failure_count"]) == ("retryable", 0)
    # A new generation gives the resubmission its own Worker key.
    assert len(reset["retry_generation"]) == 32
    assert terminal_failure_retry_allowed(storage, "invalid")


def test_release_writes_where_markers_are_read_under_routing_storage():
    primary = MemStorage()
    storage = RoutingStorage(primary=primary, coordination=MemStorage())
    _marker(primary, "stuck", status="exhausted", failure_class="structured_output_invalid")

    assert release(storage, apply=True)["released"] == 1
    assert terminal_failure_retry_allowed(storage, "stuck")
