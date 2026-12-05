"""Serve a disposable DEV-025 browser case on loopback with the real integration fixtures."""

import argparse
import json
import os
import tempfile
from pathlib import Path

import pytest
import uvicorn


class BrowserFixture:
    def __init__(self, case: str, port: int) -> None:
        self.case = case
        self.port = port

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item: pytest.Function) -> None:
        case = item.funcargs[self.case + "_case"]
        with tempfile.TemporaryDirectory(prefix="eureka-web-") as directory:
            session = Path(directory) / "browser.json"
            with os.fdopen(
                os.open(session, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as out:
                json.dump({"codes": case.codes, "refs": case.refs}, out)
            print(f"Private browser inputs: {session}", flush=True)
            uvicorn.run(case.app, host="127.0.0.1", port=self.port, access_log=False)
        pytest.exit("Closed the private browser fixture.", returncode=0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=("research", "governance"))
    parser.add_argument("--port", type=int, default=8250)
    args = parser.parse_args()
    target = f"tests/integration/test_web_workspace.py::test_{args.case}_workspace"
    raise SystemExit(
        pytest.main(["-s", "-q", target], plugins=[BrowserFixture(args.case, args.port)])
    )
