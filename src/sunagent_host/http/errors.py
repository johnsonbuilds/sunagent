"""Mapping host-domain failures to HTTP responses."""

from __future__ import annotations

from fastapi import HTTPException

from agent_runtime.model_catalog import ModelCatalog, ModelCatalogError

from ..runner import AgentRunner, OrchestrationError


def orchestration_http_error(exc: OrchestrationError) -> HTTPException:
    """Map a turn-orchestration failure to its response."""
    return HTTPException(status_code=exc.status, detail=exc.message)


def require_model(catalog: ModelCatalog, model_id: str) -> None:
    """Reject a catalog id the picker does not offer."""
    try:
        catalog.require(model_id)
    except ModelCatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def require_harness(runner: AgentRunner, harness_id: str) -> None:
    """Reject a harness id the picker does not offer."""
    try:
        runner.require_harness(harness_id)
    except OrchestrationError as exc:
        raise orchestration_http_error(exc) from exc


__all__ = ["orchestration_http_error", "require_harness", "require_model"]
