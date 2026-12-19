"""Run handoff-guard.py from cached bytecode, so Python does not compile the whole guard on every hook event.
The cache goes under the user's cache folder, never the plugin's; when it can't be used, Python compiles as before."""
import os
import sys
from importlib.machinery import SourceFileLoader

source = os.path.join(os.path.dirname(os.path.abspath(__file__)), "handoff-guard.py")
cache = os.environ.get("XDG_CACHE_HOME", "")
if not os.path.isabs(cache):  # XDG: ignore a relative path, so the cache never lands in (or loads from) the working folder
    cache = os.path.join(os.path.expanduser("~"), ".cache")
prefix, writes = sys.pycache_prefix, sys.dont_write_bytecode
if os.path.isabs(cache):  # the prefix covers only the guard's own compile; its stdlib imports keep their usual caches
    sys.pycache_prefix = os.path.join(cache, "byte-stack", "pycache")
else:
    sys.dont_write_bytecode = True
code = SourceFileLoader("handoff_guard", source).get_code("handoff_guard")
sys.pycache_prefix, sys.dont_write_bytecode = prefix, writes
guard = {"__name__": "handoff_guard", "__file__": source}
exec(code, guard)
guard["run"]()
