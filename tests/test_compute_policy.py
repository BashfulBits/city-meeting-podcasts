from __future__ import annotations

from citypods.compute.policy import backend_policy


def test_backend_policy_loads_legacy_flat_shape():
    policy = backend_policy(
        {
            "defaults": {
                "compute_backends": {
                    "modal": {
                        "monthly_gpu_seconds": 108000,
                        "max_inflight": 8,
                        "max_claims": 2,
                        "max_scan": 15,
                    }
                }
            }
        },
        "modal",
    )

    assert policy.budget.monthly_dollars == 108000
    assert policy.budget.spendable_dollars == 108000
    assert policy.dispatch.max_inflight == 8
    assert policy.dispatch.min_claims_per_run == 1
    assert policy.dispatch.max_claims_per_run == 2
    assert policy.dispatch.max_scan == 15
    assert policy.dispatch.preferred_days == "all"
    assert policy.task.prefer_min_duration_hours == 0


def test_backend_policy_prefers_nested_h14d_shape():
    policy = backend_policy(
        {
            "defaults": {
                "compute_backends": {
                    "beam": {
                        "monthly_gpu_seconds": 1,
                        "max_inflight": 1,
                        "hardware": {"gpu_type": "RTX4090"},
                        "budget": {
                            "monthly_dollars": 400,
                            "reserve_dollars": 25,
                            "rollover_day_of_month": 19,
                            "estimated_dollars_per_runtime_second": 0.123,
                            "unit_label": "dollar",
                        },
                        "dispatch": {
                            "max_inflight": 4,
                            "min_claims_per_run": 2,
                            "max_claims_per_run": 3,
                            "preferred_days": "odd",
                        },
                        "tasks": {
                            "transcript-asr": {
                                "prefer_min_duration_hours": 4,
                                "fresh_within_days": 3,
                                "estimated_runtime_seconds_per_audio_second": 0.5,
                                "min_runtime_seconds": 90,
                                "fixed_runtime_seconds_per_run": 8,
                                "fixed_runtime_seconds_per_claim": 12,
                            }
                        },
                    }
                }
            }
        },
        "beam",
    )

    assert policy.budget.monthly_dollars == 400
    assert policy.budget.reserve_dollars == 25
    assert policy.budget.spendable_dollars == 375
    assert policy.budget.rollover_day_of_month == 19
    assert policy.budget.estimated_dollars_per_runtime_second == 0.123
    assert policy.budget.unit_label == "dollar"
    assert policy.hardware.gpu_type == "RTX4090"
    assert policy.dispatch.max_inflight == 4
    assert policy.dispatch.min_claims_per_run == 2
    assert policy.dispatch.max_claims_per_run == 3
    assert policy.dispatch.preferred_days == "odd"
    assert policy.task.prefer_min_duration_hours == 4
    assert policy.task.fresh_within_days == 3
    assert policy.task.estimated_runtime_seconds_per_audio_second == 0.5
    assert policy.task.min_runtime_seconds == 90
    assert policy.task.fixed_runtime_seconds_per_run == 8
    assert policy.task.fixed_runtime_seconds_per_claim == 12


def test_backend_policy_rejects_invalid_preferred_days():
    policy = backend_policy(
        {
            "defaults": {
                "compute_backends": {
                    "beam": {
                        "dispatch": {
                            "preferred_days": "weekday",
                        }
                    }
                }
            }
        },
        "beam",
    )

    assert policy.dispatch.preferred_days == "all"


def test_backend_policy_loads_hardware_gpu_type_from_legacy_backend_shape():
    policy = backend_policy(
        {
            "defaults": {
                "compute_backends": {
                    "modal": {
                        "gpu_type": "L4",
                    }
                }
            }
        },
        "modal",
    )

    assert policy.hardware.gpu_type == "L4"


def test_backend_policy_invalid_estimated_dollars_rate_falls_back_conservatively():
    policy = backend_policy(
        {
            "defaults": {
                "compute_backends": {
                    "modal": {
                        "budget": {
                            "estimated_dollars_per_runtime_second": "not-a-number",
                        }
                    }
                }
            }
        },
        "modal",
    )

    assert policy.budget.estimated_dollars_per_runtime_second == 1.0


def test_backend_policy_weekly_cycle_defaults_and_parse():
    cfg = {
        "defaults": {
            "compute_backends": {
                "kaggle": {
                    "budget": {
                        "cycle": "weekly",
                        "weekly_units": 108000,
                        "reserve_units": 7200,
                        "rollover_weekday": 5,
                        "unit_label": "quota_second",
                    }
                },
                "modal": {"budget": {"monthly_dollars": 24.0}},
                "odd": {"budget": {"cycle": "fortnightly", "rollover_weekday": 99}},
            }
        }
    }

    kaggle = backend_policy(cfg, "kaggle")
    assert kaggle.budget.cycle == "weekly"
    assert kaggle.budget.rollover_weekday == 5
    assert kaggle.budget.monthly_dollars == 108000
    assert kaggle.budget.spendable_units == 108000 - 7200

    modal = backend_policy(cfg, "modal")
    assert modal.budget.cycle == "monthly"  # existing backends are untouched

    odd = backend_policy(cfg, "odd")
    assert odd.budget.cycle == "monthly"  # unknown value falls back
    assert odd.budget.rollover_weekday == 6  # clamped
