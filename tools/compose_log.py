"""Keep test outcomes and service lifecycle events without archiving payloads or SQL."""

import hashlib
import re
import sys


def main() -> None:
    omitted = 0
    for line in sys.stdin:
        if sys.argv[1] == "services":
            match = re.match(r"([a-z0-9-]+)\s*\| ([\dT:.+-]+Z) (.*)", line)
            if match:
                service, timestamp, message = match.groups()
                event = re.search(
                    r"\b((?:worker|recovery)_(?:started|stopped)|ERROR|FATAL|PANIC|"
                    r"WARNING|Traceback|database system is ready to accept connections)\b",
                    message,
                )
                print(timestamp, service, event[0] if event else "[filtered]")
            else:
                omitted += 1
        elif match := re.fullmatch(
            r"(tests/[\w./]+::[\w.]+)(?:\[(.*)\])?\s+"
            r"(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS).*?\[\s*\d+%\]",
            line.strip(),
        ):
            node, parameter, outcome = match.groups()
            if parameter is not None:
                node += "[" + hashlib.sha256(parameter.encode()).hexdigest()[:16] + "]"
            print(node, outcome, flush=True)
        elif re.fullmatch(
            r"(=+ (?:\d+ (?:passed|failed|skipped|xfailed|xpassed|errors?|warnings?)(?:, )?)+"
            r" in [\d.]+s(?: \([\d:]+\))? =+|[a-z0-9_]+ \(head\)"
            r"|OpenAPI: \d+ operations, \d+ examples, first-release contract checked\."
            r"|Kernel: \d+ event types, \d+ machines, \d+ transitions\."
            r"|Design: \d+ tasks \(\d+ dependency edges, acyclic\), \d+ invariants, "
            r"\d+ sequences, \d+ FMEA entries, \d+ local document links\."
            r"|Composition: Action/Session recovery pairs, terminal fencing, replay and "
            r"authority/hold guards checked \(static only\)\."
            r"|Static contract checks passed\. This is not runtime, security, or scientific validation\.)",
            line.strip(),
        ):
            print(line.strip(), flush=True)
        else:
            omitted += 1
    if omitted:
        print(f"Filtered {omitted} non-result lines.")


if __name__ == "__main__":
    main()
