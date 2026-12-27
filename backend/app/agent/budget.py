"""Synchronous counters for a single investigation. Only application code admits work."""

from dataclasses import dataclass

from google.genai import interactions

MAX_REQUESTS = 4
MAX_ATTEMPTS = 5
MAX_OPERATIONS = 8
MAX_REFINEMENTS = 2
MAX_RETRIES = 1
TIMEOUT_SECONDS = 30


class BudgetExhausted(Exception):
    """A reservation was refused before work began."""


@dataclass(frozen=True)
class Metrics:
    logical_calls: int
    api_attempts: int
    tool_executions: int
    refinements: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    usage_complete: bool
    elapsed_seconds: float


@dataclass
class InvestigationBudget:
    logical_calls: int = 0
    api_attempts: int = 0
    tool_executions: int = 0
    refinements: int = 0
    _finalizing: bool = False
    _input: int | None = None
    _output: int | None = None
    _total: int | None = None
    _usage_reports: int = 0

    def request(self, *, final: bool = False) -> None:
        """Admit a logical request before send or structured. Finalization is terminal."""
        reserve = 0 if final else 1
        refining = not final and self.logical_calls > 0
        if (self._finalizing or self.logical_calls >= MAX_REQUESTS - reserve
                or self.api_attempts >= MAX_ATTEMPTS - reserve
                or refining and self.refinements >= MAX_REFINEMENTS):
            raise BudgetExhausted
        self._finalizing = final
        self.logical_calls += 1
        if refining:
            self.refinements += 1

    def check_attempt(self) -> None:
        if self.api_attempts >= MAX_ATTEMPTS - (0 if self._finalizing else 1):
            raise BudgetExhausted

    def attempt(self) -> None:
        self.check_attempt()
        self.api_attempts += 1

    def banking(self, *, search: bool) -> None:
        if self.tool_executions >= MAX_OPERATIONS - (2 if search else 0):
            raise BudgetExhausted
        self.tool_executions += 1

    def record_usage(self, usage: interactions.Usage | None) -> None:
        """Keep known subtotals. A retry or a missing field makes totals incomplete."""
        if usage is None:
            return
        if usage.total_input_tokens is not None:
            self._input = (self._input or 0) + usage.total_input_tokens
        if usage.total_output_tokens is not None:
            self._output = (self._output or 0) + usage.total_output_tokens
        if usage.total_tokens is not None:
            self._total = (self._total or 0) + usage.total_tokens
        if None not in (usage.total_input_tokens, usage.total_output_tokens, usage.total_tokens):
            self._usage_reports += 1

    def metrics(self, elapsed: float) -> Metrics:
        return Metrics(
            self.logical_calls, self.api_attempts, self.tool_executions, self.refinements,
            self._input, self._output, self._total,
            0 < self._usage_reports == self.api_attempts, elapsed,
        )
