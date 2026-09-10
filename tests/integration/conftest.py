"""Integration-test setup.

The Docker client library leaves an abandoned HTTP response behind whenever a
socket-based exec is used, and its ``__del__`` raises long after the call has
returned. pytest surfaces that as PytestUnraisableExceptionWarning, which is noise
attached to whichever test happens to be running when the collector fires. The CLI
filters the same thing at its own entry point.
"""

from testguard.sandbox.runner import silence_docker_teardown_noise

silence_docker_teardown_noise()
