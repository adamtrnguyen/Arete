"""Check production functions in an isolated Nagini environment, without runtime decorators."""

import ast
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import jdk4py

# Instrument the actual source with proof obligations only. No alternative bodies.
CONTRACTS = {
    "choose_tagged": """
Requires(best >= -1 and nid > 0)
Ensures((Result() == -1) == (best <= 0 and not free))
Ensures(Result() == -1 or Result() > 0)
Ensures(Implies(best > 0 and not free, Result() == best))
Ensures(Implies(free and best <= 0, Result() == nid))
Ensures(Implies(free and best > 0 and matches and not best_matches, Result() == nid))
Ensures(Implies(free and best > 0 and not matches and best_matches, Result() == best))
Ensures(Implies(free and best > 0 and matches == best_matches,
    (Result() == best or Result() == nid) and Result() <= best and Result() <= nid))
""",
    "orphan": """
Ensures(Result() == (owned and not claimed and not protected))
""",
    "allow_prune": """
Ensures(Result() == (confirmed and same_plan and not dry_run and not errors))
""",
}


def instrument(source: str) -> str:
    module = ast.parse(source)
    functions = {node.name: node for node in module.body if isinstance(node, ast.FunctionDef)}
    if functions.keys() != CONTRACTS.keys():
        raise ValueError("Update contracts for every decision in reconciliation.py")
    for name, spec in CONTRACTS.items():
        fn = functions[name]
        fn.body[0:0] = ast.parse(spec).body
    return "from nagini_contracts.contracts import *\n" + ast.unparse(module) + "\n"


def main() -> None:
    path = Path("src/arete/domain/reconciliation.py")
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "decisions.py"
        target.write_text(instrument(path.read_text()))
        env = dict(os.environ, JAVA_HOME=str(jdk4py.JAVA_HOME))
        env["PATH"] = str(jdk4py.JAVA_HOME / "bin") + os.pathsep + env["PATH"]
        z3 = shutil.which("z3")
        if not z3:
            raise RuntimeError("Missing Z3 executable")
        result = subprocess.run(
            ["nagini", "--z3", z3, str(target)],
            cwd=tmp,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        print(result.stdout)
        if result.returncode or "Verification successful" not in result.stdout:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
