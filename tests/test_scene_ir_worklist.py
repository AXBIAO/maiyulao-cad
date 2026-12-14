"""Keep the daily acceptance counts tied to the numbered evidence rows."""
from collections import Counter
from pathlib import Path
import re


def test_scene_ir_acceptance_counts():
    doc = (Path(__file__).parents[1] / "docs/scene_ir_worklist.md").read_text()
    board = doc.split("## 首轮实测", 1)[0]
    rows = re.findall(r"^\| (\d{2}) [^|]+ \| (完成|部分完成|未完成) \| [^|\n]+ \| [^|\n]+ \|$", board, re.M)
    assert [int(number) for number, _ in rows] == list(range(1, 30))
    counts = Counter(status for _, status in rows)
    snapshots = re.findall(r"^\| (\d{4}-\d{2}-\d{2}) \| (\d+) \| (\d+) \| (\d+) \|", board, re.M)
    assert snapshots and [s[0] for s in snapshots] == sorted({s[0] for s in snapshots})
    assert all(sum(map(int, s[1:])) == len(rows) for s in snapshots)
    assert list(map(int, snapshots[-1][1:])) == [counts[k] for k in ("完成", "部分完成", "未完成")]
    phase_counts = re.search(r"^阶段一至六的完成数依次为 ([^。]+)。", board, re.M)
    assert phase_counts
    ends = (0, 4, 10, 16, 22, 26, 29)
    expected = []
    for start, end in zip(ends, ends[1:]):
        done = sum(status == "完成" for _, status in rows[start:end])
        expected.append(f"{done}/{end-start}")
    assert phase_counts.group(1).split("、") == expected
    done, total = counts["完成"], len(rows)
    assert (f"已验收 {done}/{total}（{done/total:.1%}），"
            f"待验收 {total-done}/{total}（{(total-done)/total:.1%}）") in board
    for mark, number in re.findall(r"^- \[([x ])\] (\d{2}) ", doc, re.M):
        assert (mark == "x") == (dict(rows)[number] == "完成"), number
