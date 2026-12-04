import ast
import sys
from importlib.util import resolve_name
from pathlib import Path

import eureka.dare.domain

DOMAIN_PACKAGE = "eureka.dare.domain"
IO_MODULES = ("http.client", "http.server", "socket", "sqlite3", "urllib.request")
IO_SUBMODULE_PREFIXES = tuple(f"{module}." for module in IO_MODULES)


def imports(source: Path, root: Path) -> list[tuple[int, str]]:
    """Return static imports, resolving relative names from the source package."""
    package = ".".join((DOMAIN_PACKAGE, *source.relative_to(root).parts[:-1]))
    targets: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"), filename=str(source))):
        if isinstance(node, ast.Import):
            targets.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), package)
            targets.append((node.lineno, name))
            targets.extend((node.lineno, f"{name}.{alias.name}") for alias in node.names)
    return targets


def test_domain_only_imports_standard_library_and_domain_modules() -> None:
    root = Path(eureka.dare.domain.__path__[0])
    violations = [
        f"{source.relative_to(root)}:{line}: {name}"
        for source in sorted(root.rglob("*.py"))
        for line, name in imports(source, root)
        if name in IO_MODULES
        or name.startswith(IO_SUBMODULE_PREFIXES)
        or (
            name.partition(".")[0] not in sys.stdlib_module_names
            and name != DOMAIN_PACKAGE
            and not name.startswith(f"{DOMAIN_PACKAGE}.")
        )
    ]
    assert not violations, "\n".join(violations)
