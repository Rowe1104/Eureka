"""Serve one disposable, synthetic ARP trial for an interactive session.

Run inside the isolated verification container with only 18443/18444 published on
host loopback. The operator controls this private directory from the host. Only
the public TLS certificate and the single-use handoff belong on the client.
"""

import argparse
from pathlib import Path
from time import monotonic, sleep

import pytest

from eureka.arp_client import save
from tests.integration.test_agent_onboarding import Network, client_at


class LiveFixture:
    def __init__(self, directory: Path, bind_host: str):
        self.directory = directory
        self.bind_host = bind_host

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item: pytest.Function) -> None:
        net: Network = item.funcargs["network"]
        root = self.directory
        root.mkdir(mode=0o700, exist_ok=False)
        save(root / "owner.json", {"token": net.member.owner})
        (root / "ca.pem").write_bytes(net.cert.read_bytes())
        print(f"Isolated synthetic service ready at {net.api}/join.md", flush=True)
        end = monotonic() + 3600
        with client_at(net) as owner:
            while monotonic() < end and not (root / "close").exists():
                if (root / "approve").exists():
                    (root / "approve").unlink()
                    # The operator explicitly approves this synthetic owner after reading the guide.
                    save(root / "handoff.json", net.authorize(owner))
                if (root / "decide").exists():
                    (root / "decide").unlink()
                    net.decide()
                    print("DARE decision committed", flush=True)
                sleep(0.1)
        pytest.exit("Closed isolated ARP trial", returncode=0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operator_directory", type=Path)
    parser.add_argument(
        "--container-loopback-ports",
        action="store_true",
        help="Inside Docker only: host must publish both TLS ports on 127.0.0.1",
    )
    args = parser.parse_args()
    if args.container_loopback_ports and not Path("/.dockerenv").exists():
        parser.error("Container port publishing requires Docker")
    bind_host = "0.0.0.0" if args.container_loopback_ports else "127.0.0.1"

    class Register:
        def pytest_configure(self, config: pytest.Config) -> None:
            config.pluginmanager.register(
                LiveFixture(args.operator_directory, bind_host), "arp-live-fixture"
            )

    raise SystemExit(
        pytest.main(
            ["-qs", "tests/integration/test_agent_onboarding.py::test_reference_client[submit]"],
            plugins=[Register()],
        )
    )
