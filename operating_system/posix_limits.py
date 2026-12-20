"""Apply CPU, address-space and output limits in the isolated reader itself."""

import json


APPLY_LIMITS = """\
import json
import resource
import runpy
import sys

limits = json.loads(sys.argv.pop(1))
if limits.pop("relative_address_space") and limits["RLIMIT_AS"] is not None:
    # Darwin maps its shared cache at startup. Budget new mappings above the
    # interpreter's inherited virtual size, preserving any tighter host ceiling.
    import psutil
    limits["RLIMIT_AS"] += psutil.Process().memory_info().vms
for name, maximum in limits.items():
    if maximum is None:
        continue
    kind = getattr(resource, name)
    soft, hard = resource.getrlimit(kind)
    if hard != resource.RLIM_INFINITY:
        maximum = min(maximum, hard)
    if soft == resource.RLIM_INFINITY or soft > maximum:
        resource.setrlimit(kind, (maximum, hard))
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def worker_command(spec, *, relative_address_space=False):
    if spec.cpu_seconds is None:
        return spec.argv
    limits = {"RLIMIT_CPU": spec.cpu_seconds, "RLIMIT_AS": spec.memory_bytes,
              "RLIMIT_FSIZE": spec.file_bytes, "relative_address_space": relative_address_space}
    return (*spec.argv[:-1], "-c", APPLY_LIMITS, json.dumps(limits), spec.argv[-1])
