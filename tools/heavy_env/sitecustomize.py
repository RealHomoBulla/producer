r"""A heavy command line (tests/run_all.py, pytest over many files) takes one of the two machine slots before it starts; a
headless browser takes one just before it is spawned. The slot is held until this process ends. Rules and limits:
tools/heavy.py. Any fault here leaves the process running ungated — a gate must never break a tool."""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_heavy_module = None


def _heavy():
    global _heavy_module
    if _heavy_module is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("hr_heavy_gate", os.path.join(os.path.dirname(_HERE), "heavy.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _heavy_module = module
    return _heavy_module


def _fault(exc):
    try:
        print(f"heavy: gate unavailable ({type(exc).__name__}: {exc}); running ungated", file=sys.stderr)
    except Exception:
        pass


def _audit(event, args):
    if event != "subprocess.Popen":
        return
    argv = args[1] if len(args) > 1 else None
    if not isinstance(argv, (list, tuple)) or not argv:
        return
    try:
        if "headless" not in " ".join(str(a) for a in argv):
            return
        heavy = _heavy()
        why = heavy.headless_browser(argv)
        if why:
            heavy.take_for_process(why)
    except Exception as exc:  # noqa: BLE001
        _fault(exc)


def _old_heavy_target(argv):
    """The main tree's tools/worker.py when ``argv`` runs ``worker.py heavy`` of an older tree, else "".

    An older tree's copy waits on one lock file of its own (`machine-heavy.lock`) that the slots never see."""
    i = 1
    while i < len(argv) and argv[i].startswith("-") and argv[i] not in ("-m", "-c", "-"):
        i += 2 if argv[i] in ("-X", "-W") else 1
    if argv[i + 1:i + 2] != ["heavy"] or os.path.basename(argv[i]) != "worker.py":
        return ""
    script = os.path.realpath(argv[i])
    target = os.path.join(os.path.dirname(_HERE), "worker.py")
    if os.path.basename(os.path.dirname(script)) != "tools" or script == os.path.realpath(target):
        return ""
    for path, wanted in ((script, False), (target, True)):
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        if ("import heavy as slots" in text) is not wanted or "def heavy(" not in text:
            return ""
    return target


def _install():
    if os.name == "nt" or os.environ.get("HR_HEAVY_GATE", "").strip().lower() == "off":
        return
    try:
        argv = list(getattr(sys, "orig_argv", []))
        target = _old_heavy_target(argv)
        if target:
            rest = argv[argv.index("heavy"):]
            print(f"heavy: this older tree's tools/worker.py waits in another line; running {target}", file=sys.stderr,
                  flush=True)
            os.execv(sys.executable, [sys.executable, target, *rest])
        line = " ".join(argv)
        if "run_all.py" in line or "pytest" in line or "py.test" in line or "unittest" in line:
            heavy = _heavy()
            if "pytest" in line or "py.test" in line:
                code = heavy.offload_automatic(argv, os.getcwd())
                if code is not None:
                    # SystemExit inside sitecustomize is reported by CPython as a fatal startup error.
                    os._exit(128 - code if code < 0 else code)
            why = heavy.classify_python(argv, os.getcwd())
            if why:
                heavy.take_for_process(why)
        sys.addaudithook(_audit)
    except Exception as exc:  # noqa: BLE001
        _fault(exc)


def _chain():
    """Run the interpreter's own sitecustomize, which this file shadows."""
    try:
        import importlib.machinery
        import importlib.util
        rest = [p for p in sys.path if os.path.abspath(p or ".") != _HERE]
        spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
        if spec is not None and spec.origin and os.path.abspath(spec.origin) != os.path.abspath(__file__):
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
    except Exception as exc:  # noqa: BLE001
        _fault(exc)


_install()
_chain()
