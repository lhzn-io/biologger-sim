# Copyright (c) 2025-2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

import argparse
import heapq
import logging
import time
from collections.abc import Generator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pandas as pd

from biologger_sim.io.data_loader import (
    apply_mount_yaw,
    apply_sensor_signs,
    correct_accel_depth_bias,
    load_and_filter_data,
    load_metadata,
)
from biologger_sim.io.stream import SensorStream

from .config import load_config
from .core.entity_meta import build_entity_meta
from .core.georef import GeoReference
from .core.processor_interface import TrackUnavailableError
from .core.registry import EcosystemRegistry
from .core.run_manager import RunManager
from .core.species import max_sustained_speed
from .core.telemetry import TelemetryManager
from .core.types import ProcessingMode
from .io.converter import read_tag_csv
from .io.records import ResultFrames, iter_records
from .io.track_bundle import VEDBA_UNIT_LAB
from .io.track_export import (
    bundle_from_results,
    bundles_from_run,
    resolve_meta_file,
    track_meta_payload,
    write_track_meta,
)
from .io.zmq_publisher import ZMQPublisher
from .processors.lab import PostFactoProcessor
from .processors.streaming import StreamingProcessor


def _publish_entity_meta(
    publisher: ZMQPublisher | None, meta_args: dict[str, Any] | None, t_now: float | None
) -> None:
    """Publishes one entity's georeference/uncertainty message at playback time t_now."""
    if publisher is None or meta_args is None:
        return
    publisher.publish_meta(build_entity_meta(**meta_args, t_now=t_now))


def setup_logging(log_file: Path | None, debug_level: int = 0) -> None:
    """Configures logging to file and console."""
    # Create formatters and handlers
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.handlers = []

    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root_logger.addHandler(stream_handler)

    # Set level based on debug_level
    if debug_level > 0:
        root_logger.setLevel(logging.DEBUG)
    else:
        root_logger.setLevel(logging.INFO)


def run_lab_mode(
    pipeline_config: Any,
    config_path: Path,
    debug_level: int = 0,
    uncork: bool = False,
    playback_speed: float = 1.0,
    stop_at_s: float | None = None,
    export_rate_hz: float | None = None,
    export_out: Path | None = None,
    exported: list[Path] | None = None,
) -> Path:
    """Executes the pipeline in Lab Mode (Post-Facto Analysis) and returns the run directory.

    ``stop_at_s`` ends each entity's stream that many seconds of record time after its first
    record, so a viewer holds the animal there mid-run (results are saved up to that point).

    With ``export_rate_hz`` each entity's results are written as a track bundle at that rate
    (to ``export_out``, default ``<run_dir>/track``, with a ``<sim_id>`` subdirectory when
    there are several entities) instead of an output CSV; each bundle written is appended to
    ``exported``, so a caller can tell an entity that failed to load from one exported.
    """
    # Setup Run Manager
    # Use config filename stem as context for run directory
    run_context = config_path.stem
    run_manager = RunManager(context=run_context)
    run_dir = run_manager.setup()

    # Setup logging
    setup_logging(run_dir / "messages.log", debug_level)
    logger = logging.getLogger(__name__)

    logger.info("Initializing Lab Mode Pipeline...")
    logger.info(f"Run directory created: {run_dir}")
    run_manager.save_config(pipeline_config)

    sim_config = pipeline_config.simulation

    # Initialize Registry
    registry = EcosystemRegistry()

    # Initialize ZMQ Publisher if configured
    zmq_publisher = None
    telemetry = None
    last_telemetry_time = time.time()

    if getattr(pipeline_config, "publish_zmq", True) and getattr(sim_config, "zmq", None):
        try:
            zmq_publisher = ZMQPublisher(sim_config, debug_level=debug_level)
            telemetry = TelemetryManager()
            logger.info(f"ZMQ Publisher initialized on port {sim_config.zmq.port}")
        except Exception as e:
            logger.error(f"Failed to initialize ZMQ Publisher: {e}")

    # Process each entity sequentially in Lab Mode
    for entity_cfg in sim_config.entities:
        logger.info(f"--- Processing Entity: {entity_cfg.sim_id} (tag: {entity_cfg.tag_id}) ---")

        try:
            # Load and filter data (Restores deployment start/end time logic)
            # R logic: uses metadata to filter by time_start_utc and time_end_utc
            meta_path = getattr(entity_cfg, "metadata_file", None)
            if not meta_path:
                meta_path = getattr(sim_config, "meta_file", None)

            df = None
            meta = {}
            if meta_path:
                try:
                    # Try resolving relative path
                    actual_meta_path = Path(meta_path)
                    if not actual_meta_path.is_absolute():
                        # Try relative to config file
                        config_rel_path = (config_path.parent / actual_meta_path).resolve()
                        if config_rel_path.exists():
                            actual_meta_path = config_rel_path
                        else:
                            # Try as-is (relative to CWD)
                            actual_meta_path = actual_meta_path.resolve()

                    df = load_and_filter_data(
                        entity_cfg.input_file, actual_meta_path, entity_cfg.tag_id
                    )
                    meta = load_metadata(actual_meta_path, entity_cfg.tag_id)
                    registry.load_metadata(actual_meta_path)  # species and position fixes
                    logger.info(
                        f"  Filtered: {len(df)} records "
                        f"({meta['time_start_utc']} to {meta['time_end_utc']})"
                    )
                except Exception as e:
                    logger.warning(f"  Filtering failed: {e}. Falling back to full dataset.")

            if df is None:
                df = read_tag_csv(entity_cfg.input_file, on_bad_lines="warn")
                logger.info(f"  Loaded {len(df)} records without filtering.")

            if entity_cfg.calibration.accel_depth_bias:
                df = correct_accel_depth_bias(df)
            df = apply_sensor_signs(df, entity_cfg.calibration.sensor_signs)
            df = apply_mount_yaw(df, entity_cfg.calibration.mount_yaw_deg)
            # Initialize stream and processor for this entity
            stream = SensorStream(sim_config, file_path=entity_cfg.input_file, data=df)

            processor = PostFactoProcessor(
                freq=entity_cfg.sampling_rate_hz,
                cal_cfg=entity_cfg.calibration,
                depth_cfg=entity_cfg.depth_estimation,
                debug_level=debug_level,
                zmq_publisher=zmq_publisher,
                eid=registry.register(entity_cfg.sim_id, tag_id=entity_cfg.tag_id),
                sim_id=entity_cfg.sim_id,
                r_exact_mode=True,  # Lab Mode always uses acausal filters
                clock_source=entity_cfg.clock_source,
                dr_cfg=entity_cfg.dead_reckoning,
                georef=registry.get_georeference(entity_cfg.sim_id),
            )
        except Exception as e:
            logger.error(f"  Failed to initialize entity {entity_cfg.sim_id}: {e}")
            import traceback

            logger.debug(traceback.format_exc())
            continue

        # Pass 1: Calibration
        logger.info("  Running Pass 1: Calibration...")
        if stream.data is None:
            logger.error(f"  No data available for entity {entity_cfg.sim_id}")
            continue

        # Records are built as dicts a chunk at a time: the whole input as dicts would not fit
        # in memory beside the results for a multi-day deployment.
        data = stream.data
        n_records = len(data)
        for record in iter_records(data):
            processor.process(record)

        processor.calibrate_from_batch_data()
        logger.info("  Calibration complete.")

        # Pass 2: Processing
        logger.info("  Running Pass 2: Processing...")
        processor.reset()

        # Calculate delay for real-time playback if ZMQ is enabled
        playback_delay = 0.0
        if uncork:
            logger.info("  Uncorked mode enabled: Running at maximum speed")
        elif zmq_publisher and entity_cfg.sampling_rate_hz > 0:
            base_delay = 1.0 / entity_cfg.sampling_rate_hz
            playback_delay = base_delay / max(0.1, playback_speed)
            logger.info(
                f"  Real-time playback enabled: {playback_delay * 1000:.1f}ms per record "
                f"(Rate: {entity_cfg.sampling_rate_hz}Hz, Speed: {playback_speed}x)"
            )

        # Georeference and uncertainty for the viz, re-sent each second for late subscribers.
        species = registry.get_species(entity_cfg.sim_id)
        meta_args: dict[str, Any] | None = None
        if processor.eid is not None:
            meta_args = {
                "eid": processor.eid,
                "sim_id": entity_cfg.sim_id,
                "tag_id": entity_cfg.tag_id,
                "species": species,
                "georef": registry.get_georeference(entity_cfg.sim_id),
                "track_model": processor.track_model_used,
                "heading_correction_deg": getattr(processor, "heading_correction_deg", 0.0),
                "v_max": max_sustained_speed(
                    species, entity_cfg.dead_reckoning.max_sustained_speed_m_s
                ),
                "t_last": (
                    float(processor.batch_timestamps[-1]) if processor.batch_timestamps else None
                ),
            }
        _publish_entity_meta(zmq_publisher, meta_args, None)
        # The output CSV holds the placed track and corrected heading only, so record the
        # track model and heading rotation now; a killed run keeps them.
        track_meta = track_meta_payload(
            sim_id=entity_cfg.sim_id,
            tag_id=entity_cfg.tag_id,
            species=species,
            track_model_configured=entity_cfg.dead_reckoning.track_model,
            track_model_used=processor.track_model_used,
            heading_correction_deg=getattr(processor, "heading_correction_deg", 0.0),
            v_max=max_sustained_speed(species, entity_cfg.dead_reckoning.max_sustained_speed_m_s),
            vedba_unit=VEDBA_UNIT_LAB,
            repo_dir=Path(__file__).resolve().parents[2],
            processor_record=processor.provenance_record(),
            input_file=entity_cfg.input_file,
            meta_path=resolve_meta_file(meta_path, config_path.parent) if meta_path else None,
        )
        write_track_meta(run_dir, entity_cfg.sim_id, track_meta)
        t_now: float | None = None
        t_first: float | None = None

        entity_results = ResultFrames()
        pass_start = time.perf_counter()
        try:
            for i, record in enumerate(iter_records(data)):
                start_time = time.time()
                res = processor.process(record)
                if res:
                    entity_results.append(res)
                    if res.get("timestamp"):
                        t_now = float(res["timestamp"])  # record time, for the uncertainty prism
                        t_first = t_now if t_first is None else t_first
                        if stop_at_s is not None and t_now - t_first >= stop_at_s:
                            _publish_entity_meta(zmq_publisher, meta_args, t_now)
                            logger.info(
                                f"  Stopped at {stop_at_s:.0f} s of record time (--stop-at)"
                            )
                            break

                if debug_level >= 1 and i % 2000 == 0:
                    prog = i / n_records * 100
                    if telemetry:
                        m = telemetry.get_metrics()
                        print(
                            f"  Processed {i}/{n_records} ({prog:.1f}%) | "
                            f"{m['sps']} sps | {m['ms_per_record']} ms/rec",
                            end="\r",
                        )
                    else:
                        print(f"  Processed {i}/{n_records} ({prog:.1f}%) records...", end="\r")

                # Update telemetry if streaming
                if telemetry and zmq_publisher:
                    processing_time = time.time() - start_time
                    telemetry.update(processing_time)

                    if time.time() - last_telemetry_time >= 1.0:
                        metrics = telemetry.get_metrics()
                        zmq_publisher.publish("sim/telemetry", metrics)
                        _publish_entity_meta(zmq_publisher, meta_args, t_now)
                        logger.debug(f"Telemetry: {metrics}")
                        last_telemetry_time = time.time()

                        # Save telemetry to CSV
                        telemetry_df = pd.DataFrame([metrics])
                        out_path = run_manager.get_output_path("telemetry.csv")
                        write_header = not out_path.exists()
                        telemetry_df.to_csv(out_path, mode="a", header=write_header, index=False)

                # Throttle playback against the clock: record i is due at i delays after the
                # start, and the loop sleeps only once it is a millisecond ahead. Sleeping after
                # every record instead added each sleep's overhead, capping fast replays (960x
                # ran at about 410x).
                if playback_delay > 0:
                    ahead = pass_start + (i + 1) * playback_delay - time.perf_counter()
                    if ahead > 0.001:
                        time.sleep(ahead)
        except KeyboardInterrupt:
            logger.info("\nProcessing interrupted by user. Saving partial results...")
        if zmq_publisher:
            zmq_publisher.flush()  # the last partial batch

        # Save Results for this entity
        if entity_results and export_rate_hz is not None:
            result_df = entity_results.frame()
            base = export_out if export_out is not None else run_dir / "track"
            dest = base / entity_cfg.sim_id if len(sim_config.entities) > 1 else base
            bundle = bundle_from_results(
                dest,
                result_df,
                registry.get_georeference(entity_cfg.sim_id),
                track_meta,
                run_dir,
                export_rate_hz,
            )
            logger.info(
                f"  Track bundle saved to: {dest} ({bundle['count']} samples at "
                f"{export_rate_hz} Hz)"
            )
            if exported is not None:
                exported.append(dest)
        elif entity_results:
            result_df = entity_results.frame()
            output_path = run_manager.get_output_path(f"{entity_cfg.sim_id}_output.csv")
            result_df.to_csv(output_path, index=False)
            logger.info(f"  Results saved to: {output_path}")
        else:
            logger.warning(f"  No results to save for {entity_cfg.sim_id}.")

    if zmq_publisher:
        zmq_publisher.close()  # delivers what is still queued before exit
    return run_dir


class SimulationEntity:
    """Helper class to manage the processing pipeline for a single entity."""

    def __init__(
        self,
        entity_cfg: Any,
        eid: int,
        sim_config: Any,
        debug_level: int = 0,
        zmq_publisher: Any | None = None,
        run_manager: Any | None = None,
        start_location: tuple[float, float] | None = None,
        georef: GeoReference | None = None,
    ) -> None:
        self.config = entity_cfg
        self.eid = eid
        self.georef = georef
        self.offset = entity_cfg.start_time_offset
        self.debug_level = debug_level
        self.run_manager = run_manager
        self.collected_results: list[dict[str, Any]] = []

        # Initialize stream and processor
        # Use centralized data loader to ensure filtering (meta start/end time) matches Lab mode
        # This prevents NaN data (pre-deployment) and ensures correct start times.
        df_filtered = load_and_filter_data(
            entity_cfg.input_file, sim_config.meta_file, entity_cfg.tag_id
        )
        if entity_cfg.calibration.accel_depth_bias:
            df_filtered = correct_accel_depth_bias(df_filtered)
        df_filtered = apply_sensor_signs(df_filtered, entity_cfg.calibration.sensor_signs)
        df_filtered = apply_mount_yaw(df_filtered, entity_cfg.calibration.mount_yaw_deg)
        self.stream = SensorStream(sim_config, file_path=entity_cfg.input_file, data=df_filtered)
        if entity_cfg.strict_r_parity:
            logger = logging.getLogger(__name__)
            logger.info(
                f"  [{entity_cfg.sim_id}] Selected PostFactoProcessor "
                "(strict_r_parity=True, r_exact_mode=True)"
            )
            self.processor: Any = PostFactoProcessor(
                freq=entity_cfg.sampling_rate_hz,
                cal_cfg=entity_cfg.calibration,
                depth_cfg=entity_cfg.depth_estimation,
                debug_level=debug_level,
                zmq_publisher=zmq_publisher,
                eid=eid,
                sim_id=entity_cfg.sim_id,
                tag_id=entity_cfg.tag_id,
                r_exact_mode=True,
                clock_source=entity_cfg.clock_source,
                dr_cfg=entity_cfg.dead_reckoning,
                georef=georef,
            )
        else:
            logger = logging.getLogger(__name__)
            logger.info(
                f"  [{entity_cfg.sim_id}] Selected StreamingProcessor "
                "(strict_r_parity=False, Causal/Real-Time)"
            )
            self.processor = StreamingProcessor(
                freq=entity_cfg.sampling_rate_hz,
                debug_level=debug_level,
                locked_attachment_roll_deg=entity_cfg.calibration.locked_attachment_roll_deg,
                locked_attachment_pitch_deg=entity_cfg.calibration.locked_attachment_pitch_deg,
                locked_mag_offset_x=entity_cfg.calibration.locked_mag_offset_x,
                locked_mag_offset_y=entity_cfg.calibration.locked_mag_offset_y,
                locked_mag_offset_z=entity_cfg.calibration.locked_mag_offset_z,
                locked_mag_sphere_radius=entity_cfg.calibration.locked_mag_sphere_radius,
                dead_reckoning_speed_model=entity_cfg.dead_reckoning.speed_model.value,
                dead_reckoning_constant_speed=entity_cfg.dead_reckoning.constant_speed_m_s,
                dead_reckoning_odba_factor=entity_cfg.dead_reckoning.odba_speed_factor,
                zmq_publisher=zmq_publisher,
                eid=eid,
                sim_id=entity_cfg.sim_id,
                tag_id=entity_cfg.tag_id,
                start_location=start_location,
                topobathykit_url=getattr(sim_config, "topobathykit_url", None),
                mount_yaw_deg=entity_cfg.calibration.mount_yaw_deg,
                mount_segments=entity_cfg.calibration.mount_segments,
            )
        self.iter = self.stream.stream()
        self.next_record: dict[str, Any] | None = None
        self.next_adj_ts: float = float("inf")

    def fetch_next(self) -> float:
        """Fetches the next record and calculates its adjusted timestamp."""
        try:
            self.next_record = next(self.iter)
            ts = float(self._extract_ts(self.next_record))
            self.next_adj_ts = ts + self.offset
            return float(self.next_adj_ts)
        except StopIteration:
            self.next_record = None
            self.next_adj_ts = float("inf")
            return self.next_adj_ts

    def _extract_ts(self, record: dict[str, Any]) -> float:
        """Extracts Unix timestamp from record."""
        ts_obj = record.get("DateTimeP")
        if isinstance(ts_obj, pd.Timestamp):
            return float(ts_obj.timestamp())

        date_val = record.get("Date", record.get('"Date"'))
        if date_val is not None:
            try:
                base_date = datetime(1899, 12, 30, tzinfo=timezone.utc)
                return (base_date + timedelta(days=float(date_val))).timestamp()
            except (ValueError, TypeError):
                pass
        return 0.0

    def yield_records(self, index: int) -> Generator[tuple[float, int, dict[str, Any]], None, None]:
        """
        Yields records decorated with timestamp and entity index.
        Format: (timestamp, entity_index, record)

        This generator is the key enabler for sublinear multi-animal scaling.
        By yielding a tuple where the first element is the timestamp, we can feed
        multiple instances of this generator directly into `heapq.merge()`.

        `heapq.merge` is implemented in C and performs a specialized heap sort
        on pre-sorted iterators. This avoids the massive overhead of managing a
        manual priority queue in the Python interpreter loop (push/pop per record).
        """
        first = True
        for record in self.stream.stream():
            if first and self.debug_level > 0:
                logger = logging.getLogger(__name__)
                logger.debug(
                    f"First raw record for eid {index}: keys={list(record.keys())}, "
                    f"DateTimeP={record.get('DateTimeP')}"
                )
                first = False

            # Calculate timestamp
            # Use pre-calculated timestamp from SensorStream if available
            ts = record.get("timestamp")
            if ts is None:
                ts_val = record.get("DateTimeP", record.get('"DateTimeP"'))
                ts = pd.Timestamp(ts_val).timestamp() if ts_val is not None else time.time()

            adj_ts = ts + self.offset

            # Inject timestamp into record so Processor has access to it
            # This fixes the issue where StreamingProcessor output has ts=0.0
            record["timestamp"] = adj_ts

            yield (adj_ts, index, record)


def run_simulation_mode(
    pipeline_config: Any,
    debug_level: int = 0,
    uncork: bool = False,
    playback_speed: float = 1.0,
    stop_at_s: float | None = None,
) -> None:
    """Executes the pipeline in Simulation Mode (Real-Time Streaming for multiple entities).

    ``stop_at_s`` ends the merged stream that many seconds after its first record.
    """
    # Setup Run Manager
    run_manager = RunManager(context="simulation")
    run_dir = run_manager.setup()

    # Setup logging (console only)
    setup_logging(run_dir / "messages.log", debug_level)
    logger = logging.getLogger(__name__)

    sim_config = pipeline_config.simulation

    logger.info(f"Starting simulation in {pipeline_config.mode.value} mode")
    logger.info(f"Streaming {len(sim_config.entities)} entities on port {sim_config.zmq.port}")

    registry = EcosystemRegistry(meta_file=sim_config.meta_file)
    publisher = ZMQPublisher(sim_config, debug_level=debug_level)
    telemetry = TelemetryManager()

    # Initialize and Calibrate all entities
    pipelines: list[SimulationEntity] = []
    for entity_cfg in sim_config.entities:
        logger.info(f"Initializing entity: {entity_cfg.sim_id}")
        eid = registry.register(entity_cfg.sim_id, tag_id=entity_cfg.tag_id)

        # We use the view 'sim_id' as the primary key for ZMQ baggage reduction
        start_location = registry.get_start_location(entity_cfg.sim_id)
        pipe = SimulationEntity(
            entity_cfg,
            eid,
            sim_config,
            debug_level,
            zmq_publisher=publisher if pipeline_config.publish_zmq else None,
            run_manager=run_manager,
            start_location=start_location,
            georef=registry.get_georeference(entity_cfg.sim_id),
        )

        # Pass 1: Calibration (Acausal processor needs full dataset first)
        if isinstance(pipe.processor, PostFactoProcessor):
            logger.info(f"  Performing calibration pass for {entity_cfg.sim_id}...")
            if pipe.stream.data is not None:
                for record in iter_records(pipe.stream.data):
                    pipe.processor.process(record)
                pipe.processor.calibrate_from_batch_data()
                pipe.processor.reset()
            else:
                logger.warning(f"  No data found for {entity_cfg.sim_id}, skipping calibration.")
        else:
            logger.info(f"  Skipping calibration pass for {entity_cfg.sim_id} (Streaming/Causal)")

        pipe.fetch_next()
        pipelines.append(pipe)

    # Initialize generators for C-optimized merging
    # yields: (adjusted_timestamp, entity_index, record)
    streams = [pipe.yield_records(i) for i, pipe in enumerate(pipelines)]

    # Use heapq.merge to create a single time-ordered stream
    merged_stream = heapq.merge(*streams)

    sim_start_time: float | None = None
    wall_start_time = time.time()
    last_telemetry_time = time.time()
    records_processed_total = 0

    # Per-entity georeference and uncertainty, re-sent each second for late subscribers.
    entity_t_now: list[float | None] = [None] * len(pipelines)
    entity_t_last: list[float | None] = []
    for pipe in pipelines:
        batch_ts = getattr(pipe.processor, "batch_timestamps", None)
        entity_t_last.append(float(batch_ts[-1]) if batch_ts else None)

    def publish_entity_meta() -> None:
        if not pipeline_config.publish_zmq:
            return
        for i, p in enumerate(pipelines):
            cfg = p.config
            species = registry.get_species(cfg.sim_id)
            publisher.publish_meta(
                build_entity_meta(
                    eid=p.eid,
                    sim_id=cfg.sim_id,
                    tag_id=cfg.tag_id,
                    species=species,
                    georef=p.georef,
                    track_model=getattr(
                        p.processor, "track_model_used", cfg.dead_reckoning.track_model
                    ),
                    v_max=max_sustained_speed(species, cfg.dead_reckoning.max_sustained_speed_m_s),
                    t_now=entity_t_now[i],
                    t_last=entity_t_last[i],
                    heading_correction_deg=getattr(p.processor, "heading_correction_deg", 0.0),
                )
            )

    publish_entity_meta()

    # --- Vectorized Processor Setup ---
    inertial_processor: Any | None = None
    use_parallel_mode = False

    # Check config for backend override
    backend = getattr(sim_config, "backend", None)

    # Auto-detect heuristic: If > 1000 entities, default to "warp" if available and not specified?
    # For now, stick to explicit config or explicit auto-detect check if implemented later.
    # User requested explicit flag mostly.

    if backend == "warp":
        try:
            import warp as wp

            from .processors.inertial_tensor import InertialTensorProcessor

            if wp.is_cuda_available():
                logger.info("Initializing InertialTensorProcessor (Back-end: WARP/GPU)...")
                inertial_processor = InertialTensorProcessor(
                    num_entities=len(pipelines),
                    freq=16,  # TODO: Handle variable frequencies? For now assume uniform or max.
                    debug_level=debug_level,
                )
                use_parallel_mode = True
            else:
                logger.warning(
                    "Backend 'warp' requested but CUDA not available. "
                    "Falling back to CPU/StreamingProcessor."
                )
        except ImportError:
            logger.warning(
                "Backend 'warp' requested but 'warp-lang' not installed. "
                "Falling back to CPU/StreamingProcessor."
            )
    elif backend == "mlx":
        try:
            from .processors.mlx_tensor import MLXInertialTensorProcessor

            logger.info("Initializing MLXInertialTensorProcessor (Back-end: MLX/Metal)...")
            inertial_processor = MLXInertialTensorProcessor(
                num_entities=len(pipelines),
                freq=16,  # TODO: Handle variable frequencies? For now assume uniform or max.
                debug_level=debug_level,
            )
            use_parallel_mode = True
        except ImportError as e:
            logger.warning(
                f"Backend 'mlx' requested but import failed: {e}. "
                "Falling back to CPU/StreamingProcessor."
            )

    # GPU Buffers
    gpu_buffer_size = 1024
    gpu_indices: list[int] = []
    gpu_accel: list[list[float]] = []
    gpu_records: list[dict[str, Any]] = []  # Keep ref to update with results

    if use_parallel_mode:
        if inertial_processor is None:
            logger.warning(
                "Parallel/Vectorized mode requested but processor not initialized. "
                "Falling back to individual mode."
            )
            use_parallel_mode = False
        else:
            logger.info(f"  -> Vectorized/GPU Mode ENABLED (Buffer Size: {gpu_buffer_size})")

    try:
        import math

        def flush_gpu_buffer() -> None:
            if not gpu_indices:
                return

            assert inertial_processor is not None
            # A. Execute Vectorized Block
            block_results = inertial_processor.process_vectors(gpu_indices, gpu_accel)

            # B. Distribute Results
            rolls = block_results["roll_rad"]
            pitchs = block_results["pitch_rad"]
            wzs = block_results["world_z"]

            for b_i, b_idx in enumerate(gpu_indices):
                r_rad = rolls[b_i]
                p_rad = pitchs[b_i]

                p_pipe = pipelines[b_idx]

                res_dict = {
                    "record_count": records_processed_total,  # approximate
                    "timestamp": gpu_records[b_i].get("timestamp", 0.0),
                    "Depth": 0.0,  # TODO: Vectorized Depth
                    "roll_degrees": math.degrees(r_rad),
                    "pitch_degrees": math.degrees(p_rad),
                    "heading_degrees": 0.0,  # TODO: Vectorized Mag
                    "pseudo_x": 0.0,
                    "pseudo_y": 0.0,
                    "ODBA": 0.0,
                    "VeDBA": 0.0,
                    "velocity": 0.0,
                    "vertical_velocity": 0.0,
                    "vertical_accel_g": float(wzs[b_i]),
                }

                # Save/Publish
                if p_pipe.config.save_telemetry:
                    p_pipe.collected_results.append(res_dict)

            # C. Publish Buffer to ZMQ?
            # if publisher: pass

            # Reset Buffers
            gpu_indices.clear()
            gpu_accel.clear()
            gpu_records.clear()

        stream_t_first: float | None = None
        for adj_ts, idx, record in merged_stream:  # type: ignore
            pipe = pipelines[idx]
            entity_t_now[idx] = adj_ts - pipe.offset  # record time, for the uncertainty prism
            stream_t_first = adj_ts if stream_t_first is None else stream_t_first
            if stop_at_s is not None and adj_ts - stream_t_first >= stop_at_s:
                publish_entity_meta()
                logger.info(f"Stopped at {stop_at_s:.0f} s of record time (--stop-at)")
                break

            # Real-time pacing
            if not uncork:
                if sim_start_time is None:
                    sim_start_time = adj_ts

                sim_elapsed = (adj_ts - sim_start_time) / playback_speed
                wall_elapsed = time.time() - wall_start_time

                sleep_time = sim_elapsed - wall_elapsed
                if sleep_time > 0:
                    time.sleep(sleep_time)

            # --- Logic Split: Parallel vs Individual ---
            if use_parallel_mode:
                # 1. Extract Data
                # Need [ax, ay, az] in raw units (usually 0.1g in input?)
                # StreamingProcessor logic:
                # ax_m = get_field(record, '"int aX"', "int aX")
                # We replicate raw extraction.
                def get_val(r: dict[str, Any], k1: str, k2: str) -> float:
                    v = r.get(k1, r.get(k2, 0.0))
                    try:
                        return float(v)
                    except (ValueError, TypeError):
                        return 0.0

                ax = get_val(cast(dict[str, Any], record), '"int aX"', "int aX")
                ay = get_val(cast(dict[str, Any], record), '"int aY"', "int aY")
                az = get_val(cast(dict[str, Any], record), '"int aZ"', "int aZ")

                gpu_indices.append(idx)
                gpu_accel.append([ax, ay, az])
                gpu_records.append(cast(dict[str, Any], record))

                # 2. Check Flush
                if len(gpu_indices) >= gpu_buffer_size:
                    flush_gpu_buffer()

            else:
                # --- Individual Mode (Original) ---
                # Process record (Pass 2)
                # Safe as yielded record is valid
                start_proc = time.time()
                res = pipe.processor.process(cast(dict[str, Any], record))
                proc_duration = time.time() - start_proc

                # Collect results for CSV export if enabled
                if pipe.config.save_telemetry:
                    pipe.collected_results.append(res)

                # Run telemetry updates
                telemetry.update(proc_duration)

            # Common Telemetry Reporting (Batched or Single)
            if time.time() - last_telemetry_time >= 1.0:
                metrics = telemetry.get_metrics()
                publisher.publish("sim/telemetry", metrics)
                publish_entity_meta()
                last_telemetry_time = time.time()

                # Save telemetry to CSV
                telemetry_df = pd.DataFrame([metrics])
                # Append if exists, else write header
                out_path = run_manager.get_output_path("telemetry.csv")
                write_header = not out_path.exists()
                telemetry_df.to_csv(out_path, mode="a", header=write_header, index=False)

            # Progress Indicator (Match Lab Mode: Update every 1000 records)
            records_processed_total += 1
            if records_processed_total % 2000 == 0:
                metrics = telemetry.get_metrics()
                logger.info(
                    f"Simulation Progress: {records_processed_total} records "
                    f"({metrics['sps']} sps, {metrics['ms_per_record']} ms/rec)"
                )

        if use_parallel_mode:
            flush_gpu_buffer()

    except KeyboardInterrupt:
        logger.info("\nSimulation interrupted by user.")
    finally:
        # Save results for entities that requested it
        for pipe in pipelines:
            if pipe.config.save_telemetry and pipe.collected_results:
                result_df = pd.DataFrame(pipe.collected_results)
                output_path = run_manager.get_output_path(f"{pipe.config.sim_id}_output.csv")
                result_df.to_csv(output_path, index=False)
                logger.info(f"  [{pipe.config.sim_id}] Telemetry saved to: {output_path}")

        publisher.close()
        logger.info("Simulation shut down.")


def run_detect_mounts(args: argparse.Namespace) -> None:
    """detect-mounts: prints the proposed calibration block and the evidence tables."""
    import json

    from .functions.mount_moves import (
        DetectSettings,
        apply_signs,
        detect_mounts,
        detection_dict,
        evidence_table,
        proposal_yaml,
        read_seconds,
    )

    if args.cache is not None and args.cache.exists():
        seconds = pd.read_parquet(args.cache)
    else:
        seconds = read_seconds(args.input)
        if args.cache is not None:
            seconds.to_parquet(args.cache)

    def utc(text: str) -> pd.Timestamp:
        t = pd.Timestamp(text)
        out: pd.Timestamp = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
        return out

    if args.start:
        seconds = seconds[seconds.index >= utc(args.start)]
    if args.end:
        seconds = seconds[seconds.index < utc(args.end)]
    settings = DetectSettings(
        penalty=args.penalty,
        min_segment_h=args.min_segment_h,
        min_angle_deg=args.min_angle_deg,
        yaw_tol_deg=args.yaw_tol_deg,
        bootstrap=args.bootstrap,
        seed=args.seed,
        posture_by_depth=not args.no_depth_posture,
        max_depth_m=args.max_depth_m,
    )
    det = detect_mounts(apply_signs(seconds, args.sensor_signs), settings)
    print(f"# detect-mounts {args.input.name} (sensor_signs {args.sensor_signs})")
    print(proposal_yaml(det, include_tilts=args.include_tilts))
    print()
    print(evidence_table(det))
    if args.json is not None:
        payload = {"input": str(args.input), "sensor_signs": args.sensor_signs}
        payload.update(detection_dict(det))
        args.json.write_text(json.dumps(payload, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Biologger Simulation Runner")
    subparsers = parser.add_subparsers(dest="command", help="Command to execute")

    # Run command
    run_parser = subparsers.add_parser("run", help="Run the pipeline")
    run_parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="Path to the YAML configuration file",
    )
    run_parser.add_argument(
        "--debug-level",
        type=int,
        default=0,
        help="Debug level (0=INFO, 1=DEBUG, 2=VERBOSE)",
    )
    run_parser.add_argument(
        "--set",
        action="append",
        help="Override config values (e.g. --set simulation.playback_speed=2.0)",
    )
    run_parser.add_argument(
        "--uncork",
        action="store_true",
        help="Run without rate limiting (max speed). Equivalent to --speed <very high>",
    )
    run_parser.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="Playback speed multiplier (default: 1.0). e.g. 2.0 = 2x real-time.",
    )
    run_parser.add_argument(
        "--stop-at",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "End the stream this many seconds of record time after the first record, so the "
            "viewer holds the animal mid-run (e.g. at a dive found with /agent/time)."
        ),
    )
    run_parser.add_argument(
        "--publish-zmq",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable/Disable ZMQ publishing (default: True). Use --no-publish-zmq to disable.",
    )
    run_parser.add_argument(
        "--topobathykit-url",
        type=str,
        default=None,
        help=(
            "URL endpoint for the topobathykit service "
            "(default: simulation.topobathykit_url, http://garnet.internal:9595)"
        ),
    )

    # Export-track command
    export_parser = subparsers.add_parser(
        "export-track",
        help="Write a georeferenced track bundle (track.json, samples/ chunks, track.geojson)",
    )
    export_source = export_parser.add_mutually_exclusive_group(required=True)
    export_source.add_argument(
        "--config",
        type=Path,
        help="Run this LAB-mode config at full speed, without ZMQ, and export its track",
    )
    export_source.add_argument(
        "--from-run",
        type=Path,
        metavar="RUN_DIR",
        help="Back-fill from a finished run (pipeline-runs/<run>) and its output CSV",
    )
    export_parser.add_argument(
        "--rate", type=float, default=1.0, help="Bundle sample rate in Hz (default: 1)"
    )
    export_parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Bundle directory (default: <run_dir>/track)",
    )
    export_parser.add_argument(
        "--set",
        action="append",
        help="Override config values with --config (e.g. --set simulation.meta_file=...)",
    )
    export_parser.add_argument("--debug-level", type=int, default=0, help="Debug level")

    # Diff-bundles command
    diff_parser = subparsers.add_parser(
        "diff-bundles",
        help="Compare a re-exported track bundle with the original, column by column",
        description=(
            "Prints the largest difference of each column that differs, the columns, "
            "pipeline steps and recipe entries that changed, and exits 1 when a column "
            "differs by more than its tolerance (default: any difference), a column is "
            "missing, or the sample count changed."
        ),
    )
    diff_parser.add_argument("original", type=Path, help="Original bundle directory")
    diff_parser.add_argument("new", type=Path, help="Re-exported bundle directory")
    diff_parser.add_argument(
        "--atol",
        action="append",
        default=[],
        metavar="COLUMN=VALUE",
        help="Tolerance for one column (repeatable), e.g. --atol east_m=0.01",
    )
    diff_parser.add_argument(
        "--default-atol",
        type=float,
        default=0.0,
        help="Tolerance for the other columns (default: 0, bit for bit)",
    )

    # Convert command
    convert_parser = subparsers.add_parser("convert", help="Convert CSV to Feather")
    convert_parser.add_argument("input", type=Path, help="Input CSV file")
    convert_parser.add_argument("--output", type=Path, help="Output Feather file")

    # Score-track command
    score_parser = subparsers.add_parser(
        "score-track",
        help="Score track bundles against their fixes, a speed bound and the seafloor",
        description=(
            "Writes score.json into each bundle and prints a table: fix misses, the share "
            "outside the space-time prism and the speed the track needs, implied speed over "
            "ground, and with --dem the share of samples below the seafloor."
        ),
    )
    score_parser.add_argument("bundles", type=Path, nargs="+", help="Track bundle directories")
    score_parser.add_argument(
        "--dem",
        type=Path,
        default=None,
        help="DEM crop directory (meta.json, elevation.bin) covering the tracks",
    )
    score_parser.add_argument(
        "--fixes",
        type=Path,
        default=None,
        help="Further fixes: CSV with time_utc, lat, lon, source and optional error_m (m)",
    )
    score_parser.add_argument(
        "--v-max",
        type=float,
        default=None,
        help="Speed bound in m/s (default: the bundle's v_max_m_s, else the species default)",
    )
    score_parser.add_argument(
        "--no-write", action="store_true", help="Print only; do not write score.json"
    )

    # Detect-mounts command
    detect_parser = subparsers.add_parser(
        "detect-mounts",
        help="Find tag package moves and propose calibration.mount_segments",
        description=(
            "Reads a standard export (datetime_utc, depth_m, accelX_total_raw[_g] ...) at 1 Hz, "
            "finds changes in the resting gravity direction, fits each segment's mount yaw "
            "from the climb rate and checks each change. Prints the proposed calibration "
            "block and the evidence."
        ),
    )
    detect_parser.add_argument("--input", type=Path, required=True, help="Standard export CSV")
    detect_parser.add_argument(
        "--sensor-signs",
        choices=["r_script", "negated"],
        default="r_script",
        help="calibration.sensor_signs of the deployment (default: r_script)",
    )
    detect_parser.add_argument("--start", default=None, help="Ignore records before (UTC)")
    detect_parser.add_argument("--end", default=None, help="Ignore records from (UTC)")
    detect_parser.add_argument(
        "--penalty",
        type=float,
        default=4.0,
        help="Per changepoint, times ln(blocks), in noise-variance units (default: 4)",
    )
    detect_parser.add_argument(
        "--min-segment-h", type=float, default=2.0, help="Shortest segment, h (default: 2)"
    )
    detect_parser.add_argument(
        "--min-angle-deg",
        type=float,
        default=5.0,
        help="Smallest gravity step kept, deg (default: 5)",
    )
    detect_parser.add_argument(
        "--yaw-tol-deg",
        type=float,
        default=20.0,
        help="Yaw change that makes a turn rather than a tilt, deg (default: 20)",
    )
    detect_parser.add_argument(
        "--bootstrap", type=int, default=500, help="Bootstrap replicates (default: 500)"
    )
    detect_parser.add_argument("--seed", type=int, default=0, help="Bootstrap seed")
    detect_parser.add_argument(
        "--max-depth-m",
        type=float,
        default=None,
        help="Segment on records at most this deep only (yaw fit and checks use all)",
    )
    detect_parser.add_argument(
        "--no-depth-posture",
        action="store_true",
        help="Leave out the shared posture offset per depth class",
    )
    detect_parser.add_argument(
        "--include-tilts",
        action="store_true",
        help="Make tilts (yaw unchanged) mount_segments entries too (default: commented out)",
    )
    detect_parser.add_argument(
        "--cache",
        type=Path,
        default=None,
        help="Parquet file for the 1 Hz means: read if present, else written",
    )
    detect_parser.add_argument("--json", type=Path, default=None, help="Also write JSON here")

    # Backward compatibility: if --config is passed without a subcommand, assume 'run'
    import sys

    if len(sys.argv) > 1 and sys.argv[1].startswith("--config"):
        args = parser.parse_args(["run", *sys.argv[1:]])
    else:
        args = parser.parse_args()

    if args.command == "convert":
        from .io.converter import convert_csv_to_feather

        # Configure logging for convert command if not already done
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logger = logging.getLogger(__name__)

        logger.info(f"Converting {args.input} to Feather...")
        try:
            out_path = convert_csv_to_feather(args.input, args.output)
            logger.info(f"Conversion complete: {out_path}")
        except Exception as e:
            logger.error(f"Error converting file: {e}")
            return

    elif args.command == "export-track":
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logger = logging.getLogger(__name__)
        if args.rate <= 0:
            parser.error("--rate must be positive")
        if args.from_run is not None:
            written = bundles_from_run(args.from_run, args.out, args.rate)
            if not written:
                logger.error(f"No output CSV with results in {args.from_run}")
                sys.exit(1)
            return
        try:
            pipeline_config = load_config(args.config, overrides=args.set)
        except Exception as e:
            logger.error(f"Error loading configuration: {e}")
            sys.exit(1)
        if pipeline_config.mode != ProcessingMode.LAB:
            parser.error("export-track --config needs a LAB-mode config")
        # Full speed, nothing published: the bundle is the only output.
        pipeline_config.publish_zmq = False
        exported: list[Path] = []
        try:
            run_lab_mode(
                pipeline_config,
                args.config,
                args.debug_level,
                uncork=True,
                export_rate_hz=args.rate,
                export_out=args.out,
                exported=exported,
            )
        except TrackUnavailableError as e:
            logger.error(f"No track exported: {e}")
            sys.exit(2)
        entities = len(pipeline_config.simulation.entities)
        if len(exported) < entities:
            # An entity that fails to load is logged and skipped; without this the command
            # would succeed with no bundle written.
            logger.error(f"No track exported for {entities - len(exported)} of {entities} entities")
            sys.exit(2)

    elif args.command == "diff-bundles":
        import json as json_module

        from .io.bundle_diff import diff_bundles, problems

        logging.basicConfig(level=logging.INFO, format="%(message)s")
        atol = {}
        for item in args.atol:
            name, sep, value = item.partition("=")
            if not sep:
                parser.error(f"--atol {item}: expected COLUMN=VALUE")
            atol[name] = float(value)
        try:
            diff = diff_bundles(args.original, args.new)
        except (OSError, ValueError) as e:
            logging.getLogger(__name__).error(f"diff-bundles: {e}")
            sys.exit(2)
        print(json_module.dumps(diff.as_dict(), indent=1, default=str))
        found = problems(diff, atol, args.default_atol)
        for line in found:
            print(f"DIFFERS: {line}")
        if found:
            sys.exit(1)
        print("SAME within tolerance")

    elif args.command == "score-track":
        from .io.score_track import score_bundle, table

        logging.basicConfig(level=logging.INFO, format="%(message)s")
        if args.v_max is not None and args.v_max <= 0:
            parser.error("--v-max must be positive")
        rows = []
        for bundle in args.bundles:
            try:
                scored = score_bundle(bundle, args.dem, args.fixes, args.v_max, not args.no_write)
            except (OSError, ValueError, KeyError) as e:
                logging.getLogger(__name__).error(f"score-track: {bundle}: {e}")
                sys.exit(1)
            rows.append((f"{scored['deployment_id']}/{scored['run_id']}", scored))
        print(table(rows))

    elif args.command == "detect-mounts":
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        try:
            run_detect_mounts(args)
        except ValueError as e:
            logging.getLogger(__name__).error(f"detect-mounts: {e}")
            sys.exit(1)

    elif args.command == "run":
        # Setup basic logging to stderr before full configuration
        logging.basicConfig(level=logging.INFO)
        logger = logging.getLogger(__name__)

        try:
            pipeline_config = load_config(args.config, overrides=args.set)
            # Propagate CLI arguments to config
            pipeline_config.publish_zmq = args.publish_zmq
            if args.topobathykit_url is not None:
                pipeline_config.simulation.topobathykit_url = args.topobathykit_url
        except Exception as e:
            logger.error(f"Error loading configuration: {e}")
            return

        if pipeline_config.mode == ProcessingMode.LAB:
            try:
                run_lab_mode(
                    pipeline_config,
                    args.config,
                    args.debug_level,
                    args.uncork,
                    args.speed,
                    args.stop_at,
                )
            except TrackUnavailableError as e:
                logger.error(f"Stopped: {e}")
                sys.exit(2)
        else:
            run_simulation_mode(
                pipeline_config, args.debug_level, args.uncork, args.speed, args.stop_at
            )
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
