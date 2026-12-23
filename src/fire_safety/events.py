"""One run, one ordered event stream. No image or completion text in audit metadata."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from time import perf_counter
from uuid import uuid4

from fire_safety.image import PreparedImage
from fire_safety.schemas import Failure, OriginalView, ToolResult


@dataclass(frozen=True)
class RunEvent:
    run_id: str
    seq: int
    attempt_id: str | None
    type: str
    elapsed_ms: int
    status: str | None = None


@dataclass
class Run:
    on_event: Callable[[RunEvent], None] | None = None
    run_id: str = field(default_factory=lambda: uuid4().hex)
    started: float = field(default_factory=perf_counter)
    events: list[RunEvent] = field(default_factory=list)
    prepared: PreparedImage | None = None
    view: OriginalView | None = None
    snapshot_id: str | None = None
    pack_versions: dict[str, str] = field(default_factory=dict)
    attempt_id: str | None = None
    prompt_sha256: str | None = None
    schema_sha256: str | None = None
    response_sha256: str | None = None
    finish_reason: str | None = None
    failure: Failure | None = None
    focus: str | None = None
    protocol: str = "off"
    requested_protocol: str = "auto"
    fallback_reason: str | None = None
    idempotency_key_sha256: str | None = None
    idempotency_reused: bool = False
    attempts: list[dict] = field(default_factory=list)
    tools: list[ToolResult] = field(default_factory=list)
    review_error: str | None = None
    outputs: list[str] = field(default_factory=list, repr=False)

    @property
    def mode(self) -> str:
        return "single_pass" if self.protocol == "off" else "agent"

    @property
    def finished(self) -> bool:
        return bool(self.events and self.events[-1].type == "terminal")

    def emit(self, kind: str, status: str | None = None) -> None:
        if self.finished:
            raise RuntimeError("run already terminated")
        event = RunEvent(
            self.run_id,
            len(self.events) + 1,
            self.attempt_id,
            kind,
            round((perf_counter() - self.started) * 1000),
            status,
        )
        self.events.append(event)
        if self.on_event:
            self.on_event(event)

    def audit(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "input_sha256": self.view.source_image_id if self.view else None,
            "snapshot_id": self.snapshot_id,
            "pack_versions": self.pack_versions,
            "prompt_sha256": self.prompt_sha256,
            "schema_sha256": self.schema_sha256,
            "response_sha256": self.response_sha256,
            "finish_reason": self.finish_reason,
            "failure_reason": self.failure.reason if self.failure else None,
            "failure_stage": self.failure.stage if self.failure else None,
            "retryable": self.failure.retryable if self.failure else None,
            "mode": self.mode,
            "protocol": self.protocol,
            "requested_protocol": self.requested_protocol,
            "selected_protocol": self.protocol,
            "fallback_reason": self.fallback_reason,
            "idempotency_key_sha256": self.idempotency_key_sha256,
            "idempotency_reused": self.idempotency_reused,
            "phases": [attempt.get("phase") for attempt in self.attempts],
            "attempts": self.attempts,
            "tools": [t.model_dump() for t in self.tools],
            "review_error": self.review_error,
            "events": [asdict(event) for event in self.events],
        }
