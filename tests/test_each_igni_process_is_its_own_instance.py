"""Each igni process reports as its own instance, whatever its host is called.

Every cloud VM's guest is named ``igni``. With the host name as
``service.instance.id``, every VM's igni was one instance to the collector, so
their counters overwrote each other in Prometheus; and on a laptop the host
name may name its person.
"""

from __future__ import annotations

import os
import subprocess
import sys

from igni_core.otlp.resource import IgniResource

_PRINT_INSTANCE = (
    "from igni_core.otlp.resource import IgniResource;"
    "print(IgniResource.build(service_name='igni', version='0').attributes['service.instance.id'])"
)


def _instance_in_a_new_process() -> str:
    env = {**os.environ, "HOSTNAME": "igni", "PYTHONPATH": os.pathsep.join(sys.path)}
    return subprocess.run(
        [sys.executable, "-c", _PRINT_INSTANCE], env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_two_processes_on_hosts_of_the_same_name_are_two_instances() -> None:
    assert _instance_in_a_new_process() != _instance_in_a_new_process()


def test_one_process_keeps_one_instance_and_never_names_its_host() -> None:
    first = IgniResource.build(service_name="igni", version="0").attributes
    second = IgniResource.build(service_name="igni-decisions", version="0").attributes

    assert first["service.instance.id"] == second["service.instance.id"]
    assert "host.name" not in first, "a laptop's name may name its person"
