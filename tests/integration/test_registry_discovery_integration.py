"""Registry-discovery tests that are meaningful only with the domain modules installed."""

import subprocess
import sys

# The test runs in a subprocess; these imports make a missing domain module a collection error.
import httk.atomistic
import httk.serve
import httk.store
import httk.workflow  # noqa: F401


def test_discovery_does_not_import_domain_modules() -> None:
    # The real import-weight property: importing httk.core runs discovery over
    # every installed registration shim, and none of that may pull a domain
    # module. Registration is lazy strings; domains load only on resolution.
    code = """
import sys
import httk.core
heavy = [name for name in sys.modules
         if name.startswith(('httk.atomistic', 'httk.store', 'httk.serve', 'httk.workflow'))]
assert not heavy, f'discovery imported domain modules: {heavy}'
"""
    subprocess.run([sys.executable, "-c", code], check=True)
