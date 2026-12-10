"""
Deterministic AI-Blind-Spot AST Guards (Run with: pytest -v tests/test_ai_guards.py).
Scans every .py file in app/ without executing it and fails RED on classic AI mistakes.
"""
import ast
from pathlib import Path

APP_DIR = Path("app")

BLOCKING_ATTR_CALLS = {
    "time.sleep",
    "requests.get",
    "requests.post",
    "requests.put",
    "requests.delete",
    "requests.patch",
    "requests.head",
    "requests.request",
    "requests.Session",
    "httpx.get",
    "httpx.post",
    "httpx.put",
    "httpx.delete",
    "httpx.patch",
    "httpx.request",
    "httpx.Client",
}

BLOCKING_DIRECT_IMPORTS = {
    ("time", "sleep"),
    ("requests", "get"),
    ("requests", "post"),
    ("requests", "put"),
    ("requests", "delete"),
    ("requests", "patch"),
    ("requests", "request"),
    ("urllib.request", "urlopen"),
}

HTTPX_TIMEOUT_TARGETS = {"get", "post", "put", "delete", "patch", "request", "Client", "AsyncClient"}


def _python_files() -> list[Path]:
    if not APP_DIR.exists():
        return []
    return [p for p in APP_DIR.rglob("*.py") if "__pycache__" not in p.parts]


def _imported_blocking_names(tree: ast.AST) -> dict[str, str]:
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if (node.module, alias.name) in BLOCKING_DIRECT_IMPORTS:
                    names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def test_no_blocking_calls_inside_async_def():
    """Fails RED if blocking I/O or sleep() appears inside an `async def`."""
    violations = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        direct_blocking = _imported_blocking_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                for child in ast.walk(node):
                    if not isinstance(child, ast.Call):
                        continue
                    if isinstance(child.func, ast.Attribute) and isinstance(child.func.value, ast.Name):
                        call_name = f"{child.func.value.id}.{child.func.attr}"
                        if call_name in BLOCKING_ATTR_CALLS:
                            violations.append(
                                f"{path}:{child.lineno} -> blocking `{call_name}()` inside `async def {node.name}`"
                            )
                    elif isinstance(child.func, ast.Name) and child.func.id in direct_blocking:
                        origin = direct_blocking[child.func.id]
                        violations.append(
                            f"{path}:{child.lineno} -> blocking `{origin}()` inside `async def {node.name}`"
                        )
    assert not violations, "Found blocking calls inside async functions:\n" + "\n".join(violations)


def test_every_httpx_and_llm_call_has_explicit_timeout():
    """Fails RED if httpx or ChatGoogleGenerativeAI is called without explicit `timeout=`."""
    violations = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            kw_names = {kw.arg for kw in node.keywords}
            if isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "httpx":
                    if node.func.attr in HTTPX_TIMEOUT_TARGETS and "timeout" not in kw_names:
                        violations.append(f"{path}:{node.lineno} -> `httpx.{node.func.attr}()` missing `timeout=`")
            elif isinstance(node.func, ast.Name) and node.func.id == "ChatGoogleGenerativeAI":
                if "timeout" not in kw_names:
                    violations.append(f"{path}:{node.lineno} -> `ChatGoogleGenerativeAI()` missing `timeout=`")
    assert not violations, "Missing explicit timeout:\n" + "\n".join(violations)


def test_sqlalchemy_engine_has_connect_timeout():
    """Fails RED if `create_engine(...)` in app/ omits `connect_args`."""
    violations = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "create_engine":
                kw_names = {kw.arg for kw in node.keywords}
                if "connect_args" not in kw_names:
                    violations.append(f"{path}:{node.lineno} -> `create_engine()` missing `connect_args` connect_timeout")
    assert not violations, "\n".join(violations)


def test_no_hardcoded_jwt_secret_fallback():
    """Fails RED if os.getenv('JWT_SECRET_KEY', '...') provides a non-empty fallback secret."""
    violations = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "os" and node.func.attr == "getenv":
                    if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "JWT_SECRET_KEY":
                        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value != "":
                            violations.append(f"{path}:{node.lineno} -> hardcoded fallback for JWT_SECRET_KEY!")
    assert not violations, "\n".join(violations)


def test_no_wildcard_cors_with_credentials():
    """Fails RED if CORSMiddleware combines allow_origins=['*'] with allow_credentials=True."""
    violations = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not (isinstance(node.func, ast.Attribute) and node.func.attr == "add_middleware"):
                continue
            uses_cors = any(
                (isinstance(arg, ast.Name) and arg.id == "CORSMiddleware")
                or (isinstance(arg, ast.Attribute) and arg.attr == "CORSMiddleware")
                for arg in node.args
            )
            if not uses_cors:
                continue
            kw_map = {kw.arg: kw.value for kw in node.keywords}
            creds_node = kw_map.get("allow_credentials")
            origins_node = kw_map.get("allow_origins")
            creds_enabled = isinstance(creds_node, ast.Constant) and creds_node.value is True
            has_wildcard = isinstance(origins_node, (ast.List, ast.Tuple, ast.Set)) and any(
                isinstance(el, ast.Constant) and el.value == "*" for el in origins_node.elts
            )
            if creds_enabled and has_wildcard:
                violations.append(f"{path}:{node.lineno} -> wildcard CORS with allow_credentials=True!")
    assert not violations, "\n".join(violations)
