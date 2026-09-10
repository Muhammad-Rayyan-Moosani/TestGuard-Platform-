"""Exception hierarchy for TestGuard."""


class TestGuardError(Exception):
    """Base class for every error TestGuard raises deliberately."""


class SpecError(TestGuardError):
    """The project's testguard.yml is missing, malformed, or invalid."""


class SandboxError(TestGuardError):
    """The sandbox could not be created, started, or cleaned up."""


class SuiteTimeout(SandboxError):
    """A suite exceeded its wall-clock budget and was killed."""


class ArchiveError(TestGuardError):
    """Project source could not be packaged for, or extracted from, the sandbox."""


class ResultsError(TestGuardError):
    """A suite produced no parseable results."""
