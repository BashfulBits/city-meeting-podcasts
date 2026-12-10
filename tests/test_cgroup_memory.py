from concurrent.futures import ThreadPoolExecutor

from citypods.judging.cgroup_memory import CgroupMemory


def test_cgroup_memory_reads_peak_and_fallback(tmp_path):
    (tmp_path / "memory.current").write_text("42")
    (tmp_path / "memory.max").write_text("100")
    meter = CgroupMemory(tmp_path)
    assert meter.snapshot()["peak_kind"] == "sampled"
    (tmp_path / "memory.peak").write_text("90")
    assert meter.snapshot()["peak_bytes"] == 90
    assert meter.snapshot()["peak_kind"] == "kernel"


def test_cgroup_sampled_peak_survives_concurrent_updates(tmp_path):
    (tmp_path / "memory.current").write_text("1")
    meter = CgroupMemory(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(meter._record, range(1, 1001)))
    assert meter.snapshot()["peak_bytes"] == 1000
