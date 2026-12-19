"""Run handoff-guard.py as an imported module, so Python caches its bytecode instead of compiling the whole guard on every
hook event. The cache goes under the user's cache folder, not the plugin's; when it can't be written, Python compiles as before."""
import os
import sys
from importlib.util import module_from_spec, spec_from_file_location

sys.pycache_prefix = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "byte-stack", "pycache")
spec = spec_from_file_location("handoff_guard", os.path.join(os.path.dirname(os.path.abspath(__file__)), "handoff-guard.py"))
guard = module_from_spec(spec)
spec.loader.exec_module(guard)
guard.run()
