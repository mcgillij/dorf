import bot.tools.gpu_status as gpu


def test_parse_nvidia_csv():
    output = "NVIDIA GeForce RTX 3090, 45, 12000, 24576, 71\n"
    lines = gpu._parse_nvidia(output)
    assert lines == ["NVIDIA GeForce RTX 3090: 45% load, 12000 MiB / 24576 MiB VRAM, 71°C"]


def test_parse_rocm_fields():
    output = """
======================= ROCm System Management Interface =======================
GPU[0]\t\t: Card series: AMD Radeon RX 7900 XTX
GPU[0]\t\t: Temperature (Sensor edge) (C): 56.0
GPU[0]\t\t: GPU use (%): 100
GPU[0]\t\t: GPU Memory Allocated (VRAM%): 51
===============================================================================
"""
    lines = gpu._parse_rocm(output)
    assert len(lines) == 1
    assert "RX 7900 XTX (GPU0)" in lines[0]
    assert "100% load" in lines[0]
    assert "VRAM 51%" in lines[0]
    assert "56.0°C" in lines[0]


def test_parse_rocm_bytes_variant():
    output = (
        "GPU[0]  : Card series: AMD Radeon\n"
        "GPU[0]  : Temperature (C) gpu: 45.000\n"
        "GPU[0]  : GPU use (%): 12\n"
        "GPU[0]  : VRAM Total Used Memory (B): 2147483648\n"
        "GPU[0]  : VRAM Total Memory (B): 21474836480\n"
    )
    lines = gpu._parse_rocm(output)
    assert len(lines) == 1
    assert "12% load" in lines[0]
    assert "2.0/20.0 GiB VRAM" in lines[0]


def test_parse_rocm_incomplete_gpu_skipped():
    # No temperature -> not enough data -> no line
    output = "GPU[0]  : GPU use (%): 12\n"
    assert gpu._parse_rocm(output) == []


def test_parse_rocm_without_product_name_uses_fallback():
    output = (
        "GPU[1]\t: Temperature (Sensor edge) (C): 32.0\n"
        "GPU[1]\t: GPU use (%): 0\n"
        "GPU[1]\t: GPU Memory Allocated (VRAM%): 99\n"
    )
    lines = gpu._parse_rocm(output)
    assert lines == ["GPU (GPU1): 0% load, VRAM 99%, 32.0°C"]


def test_query_gpu_prefers_nvidia_then_falls_back(monkeypatch):
    def local_nvidia_ok(args):
        return "Fake GPU, 10, 100, 200, 50\n"

    monkeypatch.setattr(gpu.remote, "run_local", local_nvidia_ok)
    assert gpu._query_gpu("local") == "local: Fake GPU: 10% load, 100 MiB / 200 MiB VRAM, 50°C"

def test_query_gpu_falls_back_to_rocm(monkeypatch):
    def fake_run_local(args):
        if args[0] == "nvidia-smi":
            raise RuntimeError("no nvidia")
        return (
            "GPU[0]  : Temperature (C) gpu: 45.000\n"
            "GPU[0]  : GPU use (%): 0\n"
            "GPU[0]  : VRAM Total Used Memory (B): 1073741824\n"
            "GPU[0]  : VRAM Total Memory (B): 10737418240\n"
        )

    monkeypatch.setattr(gpu.remote, "run_local", fake_run_local)
    assert "GPU0" in gpu._query_gpu("local")


def test_query_gpu_no_gpu_detected(monkeypatch):
    def always_fails(args):
        raise RuntimeError("not found")

    monkeypatch.setattr(gpu.remote, "run_local", always_fails)
    assert gpu._query_gpu("local") == "local: no GPU detected"
