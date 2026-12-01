import bot.tools.memory_load as ml

_SAMPLE = """               total        used        free      shared  buff/cache   available
Mem:       32887434752  12876513280   8000000000    500000000  11510921472  20010921472
Swap:       8589934592    115964116   8473970476
---
0.42 0.35 0.30 2/1234 12345
---
16
"""


def test_parse_memory_line():
    line = ml._parse(_SAMPLE, "ymir")
    assert line.startswith("ymir: mem ")
    # ~12GB used of ~30.6GB total
    assert "GB used (39%)" in line
    assert "swap 0.1 GB/8.0 GB used" in line
    assert "load 0.42 on 16 cores" in line


def test_parse_without_swap_or_load():
    output = "Mem:       1000000     500000     200000      0      300000     500000\n"
    line = ml._parse(output, "local")
    assert line.startswith("local: mem ")
    assert "swap" not in line
    assert "load" not in line


def test_parse_garbage_is_safe():
    assert ml._parse("", "local") == "local: no memory data"
