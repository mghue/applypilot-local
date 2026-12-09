"""Subprocess entrypoint for killable JobSpy scrapes."""

from __future__ import annotations

import pickle
import sys
import time
import traceback

from jobspy import scrape_jobs


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: python -m applypilot.discovery.jobspy_worker <input.pkl> <output.pkl>", file=sys.stderr)
        return 2

    input_path, output_path = sys.argv[1:3]
    with open(input_path, "rb") as f:
        kwargs = pickle.load(f)

    try:
        test_sleep = kwargs.pop("__applypilot_test_sleep_seconds", None)
        if test_sleep is not None:
            time.sleep(float(test_sleep))
        result = scrape_jobs(**kwargs)
        payload = ("ok", result)
    except Exception as exc:
        payload = ("error", repr(exc), traceback.format_exc())

    with open(output_path, "wb") as f:
        pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
