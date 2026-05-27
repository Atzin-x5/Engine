"""FastAPI application entrypoint."""

from __future__ import annotations

import time
import uuid
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ..domain.exceptions import (
    GeographicAreaNotFoundError,
    SimulationCancellationError,
    SimulationConfigurationError,
    SimulationNotFoundError,
    SimulationNotReadyError,
)
from ..domain.models import SimulationExecutionMode
from ..infrastructure import configure_logging, get_logger
from .dependencies import Container, get_container
from .schemas import (
    BoundingBoxResponse,
    CancelSimulationResponse,
    CreateSimulationRequest,
    GeographicAreaTopologyResponse,
    GeographicAreaSummaryResponse,
    SimulationRecordResponse,
    SimulationStepResponse,
    TopologyEdgeResponse,
    TopologyNodeResponse,
    TopologyResponse,
)


logger = get_logger("api")


def _record_response(record: Any) -> SimulationRecordResponse:
    return SimulationRecordResponse(
        simulation_id=record.simulation_id,
        area_id=record.area_id,
        status=record.status.value,
        latest_step=record.latest_step,
        created_at=record.created_at,
        updated_at=record.updated_at,
        config=record.config.to_dict(),
    )


def _topology_response(area: Any) -> GeographicAreaTopologyResponse:
    return GeographicAreaTopologyResponse(
        area_id=area.area_id,
        name=area.name,
        created_at=area.created_at,
        node_count=area.node_count,
        edge_count=area.edge_count,
        topology=TopologyResponse(
            nodes={
                node_id: TopologyNodeResponse(**node.to_dict())
                for node_id, node in area.topology.nodes.items()
            },
            edges=[
                TopologyEdgeResponse(**edge.to_dict(edge_id))
                for edge_id, edge in area.topology.edges.items()
            ],
            bbox=BoundingBoxResponse(**area.topology.bbox.to_dict()),
        ),
    )


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Logs every HTTP request/response with a correlation id and latency."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = request_id
        client_host = request.client.host if request.client else "-"
        start = time.perf_counter()
        logger.info(
            "request.start id=%s method=%s path=%s client=%s",
            request_id,
            request.method,
            request.url.path,
            client_host,
        )
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - start) * 1000
            logger.exception(
                "request.error id=%s method=%s path=%s elapsed_ms=%.2f",
                request_id,
                request.method,
                request.url.path,
                elapsed_ms,
            )
            raise

        elapsed_ms = (time.perf_counter() - start) * 1000
        response.headers["x-request-id"] = request_id
        logger.info(
            "request.end id=%s method=%s path=%s status=%s elapsed_ms=%.2f",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        return response


def create_app() -> FastAPI:
    configure_logging()
    logger.info("Initialising Traffic Engine API")
    app = FastAPI(title="Traffic Engine API", version="0.1.0")
    app.add_middleware(RequestLoggingMiddleware)

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        logger.info("Shutting down Traffic Engine API")
        container = get_container()
        await container.shutdown()
        get_container.cache_clear()

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "-")
        logger.exception(
            "unhandled.exception id=%s method=%s path=%s error=%s",
            request_id,
            request.method,
            request.url.path,
            exc.__class__.__name__,
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error", "request_id": request_id},
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/geographic-areas", response_model=list[GeographicAreaSummaryResponse])
    async def list_geographic_areas(
        container: Container = Depends(get_container),
    ) -> list[GeographicAreaSummaryResponse]:
        logger.debug("list_geographic_areas.start")
        areas = container.list_geographic_areas.execute()
        logger.info("list_geographic_areas.success count=%d", len(areas))
        return [
            GeographicAreaSummaryResponse(
                area_id=area.area_id,
                name=area.name,
                created_at=area.created_at,
                node_count=area.node_count,
                edge_count=area.edge_count,
                bbox=BoundingBoxResponse(**area.topology.bbox.to_dict()),
            )
            for area in areas
        ]

    @app.get(
        "/geographic-areas/{area_id}/topology",
        response_model=GeographicAreaTopologyResponse,
    )
    async def get_geographic_area_topology(
        area_id: str,
        container: Container = Depends(get_container),
    ) -> GeographicAreaTopologyResponse:
        logger.debug("get_geographic_area_topology.start area_id=%s", area_id)
        try:
            area = container.get_geographic_area.execute(area_id)
        except GeographicAreaNotFoundError as exc:
            logger.warning("get_geographic_area_topology.not_found area_id=%s", area_id)
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        logger.info(
            "get_geographic_area_topology.success area_id=%s nodes=%d edges=%d",
            area_id,
            area.node_count,
            area.edge_count,
        )
        return _topology_response(area)

    @app.post(
        "/simulations",
        response_model=SimulationRecordResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def create_simulation(
        request: CreateSimulationRequest,
        container: Container = Depends(get_container),
    ) -> SimulationRecordResponse:
        logger.info(
            "create_simulation.start area_id=%s initial_vehicles=%s max_vehicles=%s max_steps=%s execution_mode=%s",
            request.area_id,
            request.initial_vehicles,
            request.max_vehicles,
            request.max_steps,
            request.execution_mode,
        )
        try:
            record = container.create_simulation.execute(
                area_id=request.area_id,
                initial_vehicles=request.initial_vehicles,
                max_vehicles=request.max_vehicles,
                max_steps=request.max_steps,
                spawn_rate=request.spawn_rate,
                noise_prob=request.noise_prob,
                seed=request.seed,
                tick_interval_ms=request.tick_interval_ms,
                execution_mode=SimulationExecutionMode(request.execution_mode),
                default_lanes=request.default_lanes,
                traffic_light_percentage=request.traffic_light_percentage,
                traffic_light_green_steps=request.traffic_light_green_steps,
                traffic_light_red_steps=request.traffic_light_red_steps,
                enable_lane_changes=request.enable_lane_changes,
            )
        except GeographicAreaNotFoundError as exc:
            logger.warning(
                "create_simulation.area_not_found area_id=%s detail=%s",
                request.area_id,
                exc,
            )
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SimulationConfigurationError as exc:
            logger.warning(
                "create_simulation.invalid_config area_id=%s detail=%s",
                request.area_id,
                exc,
            )
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        logger.info(
            "create_simulation.success area_id=%s simulation_id=%s",
            request.area_id,
            record.simulation_id,
        )
        return _record_response(record)

    @app.get("/simulations/{simulation_id}", response_model=SimulationRecordResponse)
    async def get_simulation(
        simulation_id: str,
        container: Container = Depends(get_container),
    ) -> SimulationRecordResponse:
        logger.debug("get_simulation.start simulation_id=%s", simulation_id)
        try:
            record = container.get_simulation.execute(simulation_id)
        except SimulationNotFoundError as exc:
            logger.warning("get_simulation.not_found simulation_id=%s", simulation_id)
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        logger.info(
            "get_simulation.success simulation_id=%s status=%s latest_step=%s",
            simulation_id,
            record.status.value,
            record.latest_step,
        )
        return _record_response(record)

    @app.post(
        "/simulations/{simulation_id}/cancel",
        response_model=CancelSimulationResponse,
    )
    async def cancel_simulation(
        simulation_id: str,
        container: Container = Depends(get_container),
    ) -> CancelSimulationResponse:
        logger.info("cancel_simulation.start simulation_id=%s", simulation_id)
        try:
            container.cancel_simulation.execute(simulation_id)
        except SimulationNotFoundError as exc:
            logger.warning("cancel_simulation.not_found simulation_id=%s", simulation_id)
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SimulationCancellationError as exc:
            logger.warning(
                "cancel_simulation.conflict simulation_id=%s detail=%s",
                simulation_id,
                exc,
            )
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        logger.info("cancel_simulation.success simulation_id=%s", simulation_id)
        return CancelSimulationResponse(simulation_id=simulation_id, requested=True)

    @app.get(
        "/simulations/{simulation_id}/steps",
        response_model=list[SimulationStepResponse],
    )
    async def list_simulation_steps(
        simulation_id: str,
        container: Container = Depends(get_container),
    ) -> list[SimulationStepResponse]:
        logger.debug("list_simulation_steps.start simulation_id=%s", simulation_id)
        try:
            steps = container.list_simulation_steps.execute(simulation_id)
        except SimulationNotFoundError as exc:
            logger.warning("list_simulation_steps.not_found simulation_id=%s", simulation_id)
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SimulationNotReadyError as exc:
            logger.warning(
                "list_simulation_steps.not_ready simulation_id=%s detail=%s",
                simulation_id,
                exc,
            )
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        logger.info(
            "list_simulation_steps.success simulation_id=%s steps=%d",
            simulation_id,
            len(steps),
        )
        return [
            SimulationStepResponse(
                simulation_id=step.simulation_id,
                step_number=step.step_number,
                metrics=step.metrics.to_dict(),
                state=step.state.to_dict(),
                recorded_at=step.recorded_at,
            )
            for step in steps
        ]

    @app.websocket("/simulations/{simulation_id}/ws")
    async def simulation_ws(websocket: WebSocket, simulation_id: str) -> None:
        logger.info("simulation_ws.connect simulation_id=%s", simulation_id)
        container = get_container()
        try:
            record = container.get_simulation.execute(simulation_id)
        except SimulationNotFoundError:
            logger.warning("simulation_ws.not_found simulation_id=%s", simulation_id)
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        if record.status.value != "running":
            logger.warning(
                "simulation_ws.invalid_state simulation_id=%s status=%s",
                simulation_id,
                record.status.value,
            )
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        await websocket.accept()
        logger.info("simulation_ws.accepted simulation_id=%s", simulation_id)
        try:
            async for event in container.event_bus.subscribe(simulation_id):
                await websocket.send_json(jsonable_encoder(event))
        except WebSocketDisconnect:
            logger.info("simulation_ws.disconnected simulation_id=%s", simulation_id)
            return
        except Exception:
            logger.exception("simulation_ws.error simulation_id=%s", simulation_id)
            raise

    return app


app = create_app()


def main() -> None:
    """Console script entrypoint placeholder for local development."""

