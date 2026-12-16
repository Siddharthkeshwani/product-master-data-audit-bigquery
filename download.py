"""Fetch just the two CSV members needed from each USDA ZIP."""

import re
import subprocess
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

from prepare import BASE, RAW, RELEASES

CHUNK_SIZE = 8 * 1024 * 1024


def fetch_chunk(url, chunk, start, end, total):
    expected = end - start + 1
    if chunk.exists() and chunk.stat().st_size == expected:
        return
    pending = chunk.with_suffix(".verified")
    response = chunk.with_suffix(".response")
    for retry in range(10):
        completed = pending.stat().st_size if pending.exists() else 0
        if completed == expected:
            break
        offset = start + completed
        limit = min(end, offset + 2 * 1024 * 1024 - 1)
        result = subprocess.run(
            ["curl.exe", "-fLsS", "--connect-timeout", "12", "--max-time", "32",
             "-r", f"{offset}-{limit}", "-D", "-", "-o", str(response),
             f"{url}?range={offset}-{limit}"],
            capture_output=True, text=True,
        )
        if f"bytes {offset}-{limit}/{total}" in result.stdout and response.exists():
            data = response.read_bytes()
            if 0 < len(data) <= limit - offset + 1:
                with pending.open("ab") as output:
                    output.write(data)
                if completed + len(data) == expected:
                    break
                continue
        time.sleep(min(retry + 1, 4))
    if not pending.exists() or pending.stat().st_size != expected:
        raise RuntimeError(f"Incomplete USDA range for {chunk.parent.name}/{chunk.name}")
    pending.replace(chunk)
    response.unlink(missing_ok=True)


def plan_release(release):
    name = f"FoodData_Central_branded_food_csv_{release}.zip"
    url = f"{BASE}/{name}"
    path = RAW / name
    if path.exists():
        return None
    headers = subprocess.check_output(["curl.exe", "-fLsSI", "--max-time", "30", url], text=True)
    match = re.search(r"^Content-Length:\s*(\d+)", headers, re.I | re.M)
    if not match:
        raise RuntimeError(f"Missing content length for {url}")
    size = int(match.group(1))
    directory = RAW / f"chunks-{release}"
    directory.mkdir(exist_ok=True)
    target = path.with_suffix(".scoped.zip")
    if target.exists():
        return None
    tail_start = size - 65536
    tail = directory / "central-directory.chunk"
    # Fetch the original central directory, then read only the ranges containing the two members.
    if not tail.exists():
        fetch_chunk(url, tail, tail_start, size - 1, size)
    building = target.with_suffix(".assembling")
    with building.open("wb") as file:
        file.seek(tail_start)
        file.write(tail.read_bytes())
    offsets = set()
    with zipfile.ZipFile(building) as archive:
        entries = archive.infolist()
        for current, successor in zip(entries, entries[1:]):
            if current.filename.rsplit("/", 1)[-1] in ("food.csv", "branded_food.csv"):
                first = current.header_offset // CHUNK_SIZE * CHUNK_SIZE
                offsets.update(range(first, successor.header_offset, CHUNK_SIZE))
    if not offsets:
        raise RuntimeError(f"Required CSV members not listed in {path.name}")
    chunks = [(directory / f"{start:012}.chunk", start, min(start + CHUNK_SIZE, size) - 1)
              for start in sorted(offsets)]
    return target, building, url, size, chunks


def main():
    RAW.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        plans = [plan for plan in pool.map(plan_release, RELEASES) if plan]
    with ThreadPoolExecutor(max_workers=12) as pool:
        specs = sorted((start, url, chunk, end, size)
                       for _, _, url, size, chunks in plans for chunk, start, end in chunks)
        jobs = [
            pool.submit(fetch_chunk, url, chunk, start, end, size)
            for start, url, chunk, end, size in specs
        ]
        errors = []
        for index, job in enumerate(as_completed(jobs), 1):
            try:
                job.result()
            except RuntimeError as error:
                errors.append(str(error))
                print(error, flush=True)
            if index % 10 == 0 or index == len(jobs):
                print(f"Verified ranges: {index - len(errors)}/{len(jobs)}", flush=True)
        if errors:
            raise RuntimeError(f"{len(errors)} ranges remain. Rerun to resume the verified data.")
    for path, pending, _, _, chunks in plans:
        with pending.open("r+b") as output:
            for chunk, start, _ in chunks:
                output.seek(start)
                output.write(chunk.read_bytes())
        with zipfile.ZipFile(pending) as archive:
            for member in archive.infolist():
                if member.filename.rsplit("/", 1)[-1] in ("food.csv", "branded_food.csv"):
                    with archive.open(member) as file:
                        while file.read(CHUNK_SIZE):
                            pass
        pending.replace(path)
        print(f"Verified CRCs for both CSV members: {path.name}", flush=True)


if __name__ == "__main__":
    main()
