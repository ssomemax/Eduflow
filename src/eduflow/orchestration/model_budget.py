"""Model output limits and conservative, invocation-local budget accounting."""

from dataclasses import dataclass
from enum import StrEnum
import os

from eduflow.api.schemas import TokenUsage


class ReviewReason(StrEnum):
    TOKEN_BUDGET_EXHAUSTED = "TOKEN_BUDGET_EXHAUSTED"
    COST_BUDGET_EXHAUSTED = "COST_BUDGET_EXHAUSTED"
    NON_PROGRESS = "NON_PROGRESS"
    REPEATED_TOOL_CALL = "REPEATED_TOOL_CALL"
    MAX_TURNS_REACHED = "MAX_TURNS_REACHED"
    MAX_ATTEMPTS_REACHED = "MAX_ATTEMPTS_REACHED"
    MAX_STEP_ATTEMPTS_REACHED = "MAX_STEP_ATTEMPTS_REACHED"
    MAX_REPLANS_REACHED = "MAX_REPLANS_REACHED"


class ReviewRequired(Exception):
    def __init__(self, reason: ReviewReason):
        self.reason = reason
        super().__init__(reason.value)


def _configured_integer(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class ModelLimits:
    context: int
    output: int

    @classmethod
    def from_environment(cls):
        context = _configured_integer("EDUFLOW_MODEL_CONTEXT_TOKENS", 4096, 128, 32768)
        output = _configured_integer("EDUFLOW_MODEL_OUTPUT_TOKENS", 2048, 1, min(4096, context))
        return cls(context, output)

    def options(self) -> dict[str, int]:
        return {"num_ctx": self.context, "num_predict": self.output}


@dataclass(frozen=True)
class CostLimit:
    budget: int
    input_rate: int
    output_rate: int

    @classmethod
    def from_environment(cls):
        budget = _configured_integer("EDUFLOW_RUN_COST_LIMIT_MICROS", 0, 0, 10**12)
        if budget == 0:
            return None
        input_rate = _configured_integer("EDUFLOW_INPUT_COST_MICROS_PER_TOKEN", 0, 0, 10**6)
        output_rate = _configured_integer("EDUFLOW_OUTPUT_COST_MICROS_PER_TOKEN", 0, 0, 10**6)
        if input_rate == output_rate == 0:
            raise ValueError("A cost limit requires a positive input or output token rate")
        return cls(budget, input_rate, output_rate)

    def estimate(self, input_tokens: int, output_tokens: int) -> int:
        return input_tokens * self.input_rate + output_tokens * self.output_rate


class RunBudget:
    def __init__(self):
        self.limits = ModelLimits.from_environment()
        self.tokens_remaining = _configured_integer("EDUFLOW_RUN_TOKEN_BUDGET", 49152, 1, 10**6)
        self.cost = CostLimit.from_environment()
        self.cost_used = 0
        self._sent_input_bound = None

    def check_next_call(self) -> None:
        self._check_capacity(self.limits.context, self.limits.output)

    def check_cloud_send(self, input_upper_bound: int) -> None:
        """Cloud APIs bill whatever input they accept, so the cost ceiling is checked against the assembled
        request's input bound before sending; check_next_call alone assumed input fits the context limit."""
        if self.cost is not None and self.cost_used + self.cost.estimate(
                max(input_upper_bound, self.limits.context), self.limits.output) > self.cost.budget:
            raise ReviewRequired(ReviewReason.COST_BUDGET_EXHAUSTED)
        self._sent_input_bound = input_upper_bound

    def record(self, usage: TokenUsage) -> None:
        sent_bound, self._sent_input_bound = self._sent_input_bound, None
        input_tokens = self.limits.context if usage.input_tokens is None else usage.input_tokens
        # A cloud reply without input usage is charged at the request's pre-send bound, which can exceed the
        # context limit; charging only the context would let later calls pass a ceiling already spent.
        billed_input = input_tokens if usage.input_tokens is not None or sent_bound is None else max(
            input_tokens, sent_bound)
        output_tokens = self.limits.output if usage.output_tokens is None else usage.output_tokens
        if input_tokens > self.limits.context or output_tokens > self.limits.output:
            raise ReviewRequired(ReviewReason.TOKEN_BUDGET_EXHAUSTED)
        self._check_capacity(input_tokens, output_tokens)
        self.tokens_remaining -= input_tokens + output_tokens
        if self.cost is not None:
            self.cost_used += self.cost.estimate(billed_input, output_tokens)

    def _check_capacity(self, input_tokens: int, output_tokens: int) -> None:
        if input_tokens + output_tokens > self.tokens_remaining:
            raise ReviewRequired(ReviewReason.TOKEN_BUDGET_EXHAUSTED)
        if self.cost is not None and self.cost_used + self.cost.estimate(input_tokens, output_tokens) > self.cost.budget:
            raise ReviewRequired(ReviewReason.COST_BUDGET_EXHAUSTED)
