"""Installed as pycpu/sitecustomize.py on PYTHONPATH (argus-cpu-count.sh).

Python before 3.13 ignores PYTHON_CPU_COUNT, so os.cpu_count() would report every
host CPU inside a CPU quota. This makes it report PYTHON_CPU_COUNT instead
(docs/specs/agent-resource-hygiene.spec.md 3.2). Newer Python honours the
variable itself. Anything but a positive integer leaves os.cpu_count() alone.

Python imports only one `sitecustomize`, so this one then runs the one it hides
(the distribution's, a virtual environment's or the project's).
"""

import os
import sys
from importlib.machinery import PathFinder
from importlib.util import module_from_spec

_raw = os.environ.get("PYTHON_CPU_COUNT", "")
if sys.version_info < (3, 13) and _raw.isascii() and _raw.isdigit() and int(_raw) >= 1:
    _count = int(_raw)
    os.cpu_count = lambda: _count

_here = os.path.dirname(os.path.abspath(__file__))
_spec = PathFinder.find_spec(
    "sitecustomize", [d for d in sys.path if os.path.abspath(d) != _here]
)
if _spec and _spec.loader:
    _module = module_from_spec(_spec)
    sys.modules["sitecustomize"] = _module
    _spec.loader.exec_module(_module)
