"""Read-only checks on selected episodes. Never delete, recheck or rename a torrent."""
import hashlib
import re
from collections import defaultdict


def ranges(numbers):
    result = []
    start = last = None
    for number in sorted(set(numbers)):
        if last is not None and number != last + 1:
            result.append((start, last))
            start = None
        if start is None:
            start = number
        last = number
    if start is not None:
        result.append((start, last))
    return "、".join(f"E{a:03d}" if a == b else f"E{a:03d}–E{b:03d}" for a, b in result)


def label(path, episode):
    try:
        s, n = episode(path)
        return f"S{s:02d}E{n:03d}"
    except ValueError:
        return path.name[:80]


def digest(path, sig, cache, stopped):
    key = hashlib.sha256(str(path).encode()).hexdigest()
    before = path.stat()
    stamp = [before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
             before.st_ctime_ns]
    if stamp[:4] != sig or path.is_symlink():
        raise ValueError("校验时文件发生变化")
    entry = cache.get(key)
    if (isinstance(entry, list) and len(entry) == 2 and entry[0] == stamp
            and isinstance(entry[1], str) and re.fullmatch("[0-9a-f]{64}", entry[1])):
        return entry[1]
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            if stopped():
                raise InterruptedError
            h.update(chunk)
    after = path.stat()
    if stamp != [after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns]:
        raise ValueError("校验时文件发生变化")
    cache[key] = [stamp, h.hexdigest()]
    return cache[key][1]


def audit(rows, episode, fingerprint, cache, stopped, titles=()):
    """rows maps real paths to all qB records, including deselected files."""
    files, issues = {}, []
    selected, excluded, missing, missing_other = defaultdict(set), defaultdict(set), defaultdict(set), []
    damaged, sizes = [], defaultdict(list)
    for path, records in rows.items():
        active = [r for r in records if r["priority"]]
        try:
            season, number = episode(path)
        except ValueError:
            season = number = None
        if season:
            (selected if active else excluded)[season].add(number)
        if not active:
            continue
        if not path.is_file():
            if season:
                missing[season].add(number)
            else:
                missing_other.append(path.name[:80])
            continue
        sig = fingerprint(path)
        if not sig[2] or any(r["progress"] != 1 or r["size"] != sig[2] for r in active):
            damaged.append(label(path, episode))
            continue
        files[path] = sig
        sizes[sig[2]].append(path)
    totals = {int(n) for title in titles for n in re.findall(r"全\s*([1-9]\d{0,3})\s*集", title)}
    for season, numbers in sorted(selected.items()):
        if missing[season]:
            issues.append(f"S{season:02d} 磁盘缺集 {ranges(missing[season])}（缺 {len(missing[season])} 集）")
        # Don't assume a partial release or single episode starts at episode one.
        lo, hi = min(numbers), max(numbers)
        if len(selected) == 1 and len(totals) == 1 and len(rows) > 1:
            lo, hi = 1, max(hi, next(iter(totals)))
        gaps = set(range(lo, hi + 1)) - numbers - excluded[season]
        if gaps:
            issues.append(f"S{season:02d} 种子清单缺集 {ranges(gaps)}")
    if missing_other:
        issues.append(f"缺少 {len(missing_other)} 个文件，如 {missing_other[0]}")
    if damaged:
        issues.append("未下载完整或大小不符 " + "、".join(damaged[:10]))
    # Only equal-length files can be byte-identical. Compare full SHA-256, not samples.
    duplicates = []
    for paths in sizes.values():
        if len(paths) < 2:
            continue
        hashes = defaultdict(list)
        for path in sorted(paths):
            hashes[digest(path, files[path], cache, stopped)].append(path)
        duplicates.extend(group for group in hashes.values() if len(group) > 1)
    if duplicates:
        extra = sum(len(group) - 1 for group in duplicates)
        groups = [" = ".join(label(path, episode) for path in group) for group in duplicates]
        issues.append(f"重复视频 {len(groups)} 组，{len(files)} 个文件仅 {len(files)-extra} 份不同内容。"
                      + "；".join(groups))
    return files, issues
