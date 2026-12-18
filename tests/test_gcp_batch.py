from scripts.compute import gcp_batch


def test_job_is_one_spot_l4_with_secrets_and_preemption_retry():
    spec = gcp_batch.job_spec(region="us-east4", image_ref="img:tag", tasks=3)
    group = spec["taskGroups"][0]
    instance = spec["allocationPolicy"]["instances"][0]

    assert (group["taskCount"], group["parallelism"]) == (3, 1)
    assert instance["installGpuDrivers"] is True
    assert instance["policy"]["provisioningModel"] == "SPOT"
    assert instance["policy"]["machineType"] == "g2-standard-4"
    task = group["taskSpec"]
    assert task["lifecyclePolicies"][0]["actionCondition"]["exitCodes"] == [50001]
    assert set(task["environment"]["secretVariables"]) == set(gcp_batch.SECRETS)


def test_steps_print_only_without_yes(monkeypatch, capsys):
    def forbidden(*a, **k):
        raise AssertionError("a dry run must not execute anything")

    monkeypatch.setattr(gcp_batch.subprocess, "run", forbidden)
    for step in ("setup", "secrets", "build", "submit"):
        assert gcp_batch.main([step]) == 0
    assert "batch jobs submit" in capsys.readouterr().out


def test_task_count_is_bounded(capsys):
    import pytest

    with pytest.raises(SystemExit):
        gcp_batch.main(["submit", "--tasks", "101"])


def test_container_receives_the_gpu_devices_and_driver_libraries():
    spec = gcp_batch.job_spec(region="us-east4", image_ref="img:tag", tasks=1)
    task = spec["taskGroups"][0]["taskSpec"]
    options = task["runnables"][0]["container"]["options"]
    assert "--device /dev/nvidia0:/dev/nvidia0" in options
    assert "/var/lib/nvidia/lib64:/usr/local/nvidia/lib64" in options
    assert "/usr/local/nvidia/lib64" in task["environment"]["variables"]["LD_LIBRARY_PATH"]
