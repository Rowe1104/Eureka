"""Run public baselines or seal and score as the data holder."""

import argparse
import json
import sys
from pathlib import Path

from pydantic import BaseModel, ValidationError

from tools.wp02_bench.contracts import VERSION, Allocation, Freeze, Receipts, Truth, digest

CHECKOUT = Path(__file__).resolve().parents[2]


class InputError(Exception):
    """Fixed error category safe for an operator log."""


def private_path(path: Path) -> Path:
    resolved = path.resolve()
    if resolved.is_relative_to(CHECKOUT):
        raise InputError("private_path_in_checkout")
    return resolved


def write_file(path: Path, payload: BaseModel | dict[str, object]) -> None:
    rendered = (
        payload.model_dump_json(indent=2)
        if isinstance(payload, BaseModel)
        else json.dumps(payload, indent=2)
    )
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(rendered + "\n")


def execute(args: argparse.Namespace) -> None:
    public = args.allocation.read_bytes()
    allocation = Allocation.model_validate_json(public)
    if allocation.partition != "development":
        raise InputError("partition_disabled")
    allocation_sha256 = digest(public)

    if args.action == "baselines":
        from tools.wp02_bench.baselines import run_baselines

        write_file(args.output, run_baselines(allocation, allocation_sha256))
        return

    output = private_path(args.output)
    truth_path = private_path(args.truth)
    if args.action == "seal":
        from tools.wp02_bench.score import validated_keys

        key = truth_path.read_bytes()
        truth = Truth.model_validate_json(key)
        validated_keys(allocation, truth)
        write_file(
            output,
            Freeze(
                schema_version=VERSION,
                partition="development",
                allocation_sha256=allocation_sha256,
                truth_sha256=digest(key),
            ),
        )
        return

    from tools.wp02_bench.score import score

    freeze = Freeze.model_validate_json(private_path(args.freeze).read_bytes())
    if freeze.partition != "development" or freeze.allocation_sha256 != allocation_sha256:
        raise InputError("allocation_freeze_mismatch")
    key = truth_path.read_bytes()
    if freeze.truth_sha256 != digest(key):
        raise InputError("truth_freeze_mismatch")
    truth = Truth.model_validate_json(key)
    receipts = Receipts.model_validate_json(args.receipts.read_bytes())
    write_file(output, score(allocation, truth, receipts, allocation_sha256))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("baselines", "seal", "score"):
        action = actions.add_parser(name)
        action.add_argument("--allocation", type=Path, required=True)
        action.add_argument("--output", type=Path, required=True)
        if name != "baselines":
            action.add_argument("--truth", type=Path, required=True)
        if name == "score":
            action.add_argument("--freeze", type=Path, required=True)
            action.add_argument("--receipts", type=Path, required=True)

    try:
        execute(parser.parse_args())
    except InputError as error:
        print(str(error), file=sys.stderr)
    except ValidationError:
        print("invalid_contract", file=sys.stderr)
    except ValueError:
        print("invalid_bindings", file=sys.stderr)
    except OSError:
        print("file_operation_failed", file=sys.stderr)
    else:
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
