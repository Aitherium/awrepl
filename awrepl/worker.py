"""
Worker process for executing Python code in a persistent namespace.

This module is run as a subprocess and communicates via stdin/stdout using JSON.
It maintains a single persistent namespace across multiple execute() calls.
"""

import json
import os
import sys
import traceback
from typing import Any, Dict, Optional

#: Address-space cap per worker, in MiB (0 disables). #19589: one worker of the awsh
#: daemon grew to 8.4G anon-rss, filled system.slice and got the whole daemon restarted.
#: Under RLIMIT_AS a runaway allocation raises MemoryError inside execute() -- reported
#: to the session like any exception -- instead of drawing the kernel OOM killer.
MAX_AS_ENV = "AWREPL_WORKER_MAX_AS_MB"
DEFAULT_MAX_AS_MB = 4096


def apply_memory_limit(env: Optional[Dict[str, str]] = None) -> Optional[int]:
    """Lower this process's RLIMIT_AS soft limit to ``AWREPL_WORKER_MAX_AS_MB``.

    Never raises a limit that is already lower, and never touches the hard limit.

    Args:
        env: environment to read (default ``os.environ``).

    Returns:
        The soft limit in effect afterwards, in bytes; None when disabled, invalid,
        or the platform has no ``resource`` module (Windows).
    """
    raw = (env if env is not None else os.environ).get(MAX_AS_ENV, "")
    try:
        mb = int(raw) if raw.strip() else DEFAULT_MAX_AS_MB
    except ValueError:
        sys.stderr.write(f"awrepl worker: ignoring {MAX_AS_ENV}={raw!r} (not an int)\n")
        return None
    if mb <= 0:
        return None
    try:
        import resource
    except ImportError:
        return None
    want = mb << 20
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        want = min(want, hard)
    if soft != resource.RLIM_INFINITY and soft <= want:
        return soft
    try:
        resource.setrlimit(resource.RLIMIT_AS, (want, hard))
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"awrepl worker: could not set RLIMIT_AS: {exc}\n")
        return None
    return want


class PersistentNamespace:
    """Maintains a persistent namespace for code execution."""

    def __init__(self) -> None:
        self.namespace: Dict[str, Any] = {}
        self.namespace["__builtins__"] = __builtins__

    def execute(
        self, code: str, timeout_ms: int, max_output_bytes: int
    ) -> Dict[str, Any]:
        """Execute code and return result as dict."""
        result: Dict[str, Any] = {
            "stdout": "",
            "stderr": "",
            "value": None,
            "exception": None,
            "traceback": "",
            "truncated": False,
            "truncated_bytes": 0,
        }

        import io

        old_stdout = sys.stdout
        old_stderr = sys.stderr
        stdout_capture = io.StringIO()
        stderr_capture = io.StringIO()

        try:
            sys.stdout = stdout_capture
            sys.stderr = stderr_capture

            # Compile as bare expression first; only fall back to exec on compile-time
            # SyntaxError so a runtime SyntaxError inside eval() never executes code twice.
            is_eval = True
            try:
                compiled = compile(code, "<string>", "eval")
            except SyntaxError:
                is_eval = False
                compiled = compile(code, "<string>", "exec")

            if is_eval:
                last_value = eval(compiled, self.namespace)
                try:
                    result["value"] = repr(last_value)[:1000]
                except Exception:
                    result["value"] = f"<{type(last_value).__name__}: repr failed>"
            else:
                exec(compiled, self.namespace)

        except SyntaxError as e:
            result["exception"] = f"SyntaxError: {e.msg}"
            result["traceback"] = traceback.format_exc()
        except SystemExit as e:
            result["exception"] = f"SystemExit: {e.code}"
            result["traceback"] = traceback.format_exc()
        except Exception as e:
            result["exception"] = f"{type(e).__name__}: {str(e)}"
            result["traceback"] = traceback.format_exc()
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr

        # Always collect captured output (even when user code raised an exception)
        captured_stdout = stdout_capture.getvalue()
        captured_stderr = stderr_capture.getvalue()

        budget = max(0, int(max_output_bytes))
        total_len = len(captured_stdout) + len(captured_stderr)
        if total_len > budget:
            if len(captured_stderr) <= budget // 2:
                err_limit = len(captured_stderr)
                out_limit = budget - err_limit
            elif len(captured_stdout) <= budget // 2:
                out_limit = len(captured_stdout)
                err_limit = budget - out_limit
            else:
                out_limit = budget - (budget // 2)
                err_limit = budget // 2
            kept_stdout = captured_stdout[:out_limit]
            kept_stderr = captured_stderr[:err_limit]
            result["stdout"] = kept_stdout
            result["stderr"] = kept_stderr
            result["truncated"] = True
            result["truncated_bytes"] = total_len - (len(kept_stdout) + len(kept_stderr))
        else:
            result["stdout"] = captured_stdout
            result["stderr"] = captured_stderr

        return result

    def shape(self) -> Dict[str, Any]:
        """The namespace's shape, with no value and no name in it.

        ``sig`` digests the sorted (name, type name) pairs; ``types`` is the sorted
        distinct type names (capped). Sent only when the session asks for it.
        """
        import hashlib

        pairs = sorted(
            (name, type(value).__name__)
            for name, value in self.namespace.items()
            if isinstance(name, str) and not name.startswith("__")
        )
        digest = hashlib.sha256(
            "\x00".join(f"{name}\x1f{kind}" for name, kind in pairs).encode("utf-8", "replace")
        ).hexdigest()[:16]
        types = sorted({kind for _, kind in pairs})
        return {"sig": digest, "types": types[:12], "more": len(types) > 12}

    def get_variables(self) -> Dict[str, str]:
        """Return dict of {name: type_and_repr} for all bound variables."""
        variables = {}
        for name, value in self.namespace.items():
            if name.startswith("__"):
                continue
            try:
                type_str = type(value).__name__
                # Get a short repr
                repr_str = repr(value)
                if len(repr_str) > 100:
                    repr_str = repr_str[:97] + "..."
                variables[name] = f"{type_str}: {repr_str}"
            except Exception:
                variables[name] = f"{type(value).__name__}: <repr failed>"
        return variables

    def inspect(self, name: str) -> Dict[str, Any]:
        """Return detailed info about a variable."""
        if name not in self.namespace:
            return {"error": f"Variable '{name}' not found"}

        value = self.namespace[name]
        try:
            val_repr = repr(value)[:500]
        except Exception:
            val_repr = "<repr failed>"
        info: Dict[str, Any] = {
            "name": name,
            "type": type(value).__name__,
            "repr": val_repr,
        }

        try:
            info["dir"] = [x for x in dir(value) if not x.startswith("_")][:20]
        except Exception:
            pass

        try:
            info["docstring"] = value.__doc__[:200] if value.__doc__ else None
        except Exception:
            pass

        try:
            if hasattr(value, "__len__"):
                info["len"] = len(value)
        except Exception:
            pass

        return info

    def reset(self) -> None:
        """Clear all user variables (keep builtins)."""
        self.namespace = {"__builtins__": __builtins__}


def main() -> None:
    """Main worker loop: read JSON commands, execute, return results."""
    apply_memory_limit()
    ns = PersistentNamespace()

    try:
        for line in sys.stdin:
            if not line.strip():
                continue

            try:
                request = json.loads(line)
                action = request.get("action")

                if action == "execute":
                    code = request.get("code", "")
                    timeout_ms = request.get("timeout_ms", 30000)
                    max_output_bytes = request.get("max_output_bytes", 65536)
                    result = ns.execute(code, timeout_ms, max_output_bytes)
                    if request.get("shape"):
                        try:
                            result["shape"] = ns.shape()
                        except Exception:
                            result["shape"] = None
                    sys.stdout.write(json.dumps(result) + "\n")
                    sys.stdout.flush()

                elif action == "variables":
                    variables = ns.get_variables()
                    sys.stdout.write(json.dumps({"variables": variables}) + "\n")
                    sys.stdout.flush()

                elif action == "inspect":
                    name = request.get("name", "")
                    info = ns.inspect(name)
                    sys.stdout.write(json.dumps(info) + "\n")
                    sys.stdout.flush()

                elif action == "reset":
                    ns.reset()
                    sys.stdout.write(json.dumps({"status": "ok"}) + "\n")
                    sys.stdout.flush()

                elif action == "quit":
                    break

                else:
                    sys.stdout.write(
                        json.dumps({"error": f"Unknown action: {action}"}) + "\n"
                    )
                    sys.stdout.flush()

            except json.JSONDecodeError as e:
                sys.stdout.write(json.dumps({"error": f"JSON decode error: {e}"}) + "\n")
                sys.stdout.flush()
            except Exception as e:
                sys.stdout.write(
                    json.dumps({"error": f"Unexpected error: {e}"}) + "\n"
                )
                sys.stdout.flush()

    except KeyboardInterrupt:
        pass
    except EOFError:
        pass


if __name__ == "__main__":
    main()
