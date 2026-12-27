"""Manage running, killing and observing usercode."""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from os import environ
from signal import SIGKILL, SIGTERM
from string import Template
from typing import IO

from astoria.common.code_status import CodeStatus
from astoria.common.config import (
    AstoriaConfig,
    RobotSettings,
    RobotSettingsException,
)
from astoria.common.disks import DiskInfo, DiskUUID
from astoria.common.ipc import LogEventSource, UsercodeLogBroadcastEvent
from astoria.common.metadata import Metadata
from astoria.common.mqtt import BroadcastHelper

LOGGER = logging.getLogger(__name__)


class UsercodeLifecycle:
    """
    Manages the lifecycle of usercode.

    Handles process management and logging.
    """

    def __init__(
        self,
        uuid: DiskUUID,
        disk_info: DiskInfo,
        status_inform_callback: Callable[[CodeStatus], None],
        log_helper: BroadcastHelper[UsercodeLogBroadcastEvent],
        config: AstoriaConfig,
        metadata: Metadata,
    ) -> None:
        self._uuid = uuid
        self._disk_info = disk_info
        self._status_inform_callback = status_inform_callback
        self._log_helper = log_helper
        self._config = config
        self._metadata = metadata

        self._process: asyncio.subprocess.Process | None = None
        self._process_end_event = asyncio.Event()
        self._process_lock = asyncio.Lock()

        self._entrypoint = self._determine_entrypoint()
        self.status = CodeStatus.STARTING

    @property
    def uuid(self) -> DiskUUID:
        """The UUID of the managed Disk."""
        return self._uuid

    @property
    def disk_info(self) -> DiskInfo:
        """Disk Info for the managed disk."""
        return self._disk_info

    @property
    def pid(self) -> int | None:
        """Process ID of the usercode process."""
        if self._process and self._process.returncode is None:
            return self._process.pid
        return None

    @property
    def status(self) -> CodeStatus:
        """Get the status of the executing code."""
        return self._status

    @status.setter
    def status(self, status: CodeStatus) -> None:
        """Set the status of the executing code."""
        self._status = status
        self._status_inform_callback(status)

    def _get_robot_settings(self) -> RobotSettings | None:
        settings_path = self._disk_info.mount_path / "robot-settings.toml"

        if settings_path.exists():
            try:
                return RobotSettings.load_settings_file(settings_path)
            except RobotSettingsException:
                # Note: This is theoretically unreachable as we have already
                # validated the robot settings when determining the disk type.
                pass

        return None

    def _determine_entrypoint(self) -> str:
        """
        Determine the entrypoint for the usercode.

        We have already detected the entrypoint when looking at the disk type.

        :returns: The name of the Python file to execute.
        """
        settings = self._get_robot_settings()
        if settings is not None:
            return settings.usercode_entrypoint

        return self._config.astprocd.default_usercode_entrypoint

    async def run_process(self) -> None:
        """
        Start the execution of the usercode.

        This function will not return until the code has exited.
        """
        if self._process is None:
            async with self._process_lock:
                LOGGER.info(
                    f"Starting usercode execution with entrypoint {self._entrypoint}",
                )
                self._process_end_event.clear()
                self._process = await asyncio.create_subprocess_exec(
                    "python3",
                    "-u",
                    self._entrypoint,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=self.disk_info.mount_path,
                    start_new_session=True,
                    env={**environ.copy(), **self._config.env},
                )
                if self._process is not None:
                    if (
                        self._process.stdout is not None
                        and self._process.stderr is not None
                    ):
                        asyncio.ensure_future(
                            self.logger(
                                {
                                    LogEventSource.STDOUT: self._process.stdout,
                                    LogEventSource.STDERR: self._process.stderr,
                                },
                            ),
                        )
                    else:
                        LOGGER.warning("Unable to start logger task.")
                    self.status = CodeStatus.RUNNING
                    LOGGER.info(
                        f"Usercode pid {self._process.pid} "
                        f"started in {self._disk_info.mount_path}",
                    )

                    # Wait for the subprocess to exit.
                    # This may include if it is killed.
                    rc = await self._process.wait()

                    if rc == 0:
                        self.status = CodeStatus.FINISHED
                    elif rc < 0:
                        self.status = CodeStatus.KILLED
                    elif rc > 0:
                        self.status = CodeStatus.CRASHED
                    LOGGER.info(
                        f"Usercode process exited with code {rc} ({self.status.name})",
                    )

                    self._process = None
                    self._process_end_event.set()
                else:
                    LOGGER.warning("Tried to start process, but failed.")
                    self.status = CodeStatus.CRASHED  # Close enough to indicate error
        else:
            LOGGER.warning("Tried to start process, but one is already running.")

    async def kill_process(self) -> None:
        """Kill the process, if one is running."""
        if self._process is not None and self._process_lock.locked():
            LOGGER.info("Attempting to kill process.")

            LOGGER.info(f"Sent SIGTERM to pid {self._process.pid}")
            self._process.send_signal(SIGTERM)
            try:
                await asyncio.wait_for(self._process_end_event.wait(), timeout=5.0)
            except TimeoutError:
                if self._process is not None:
                    LOGGER.info(f"Sent SIGKILL to pid {self._process.pid}")
                    self._process.send_signal(SIGKILL)
            except AttributeError:
                # Under some circumstances, there is a race condition such that
                # _process becomes None whilst the communicate timeout is running.
                # We want to catch and discard this error.
                pass
        else:
            LOGGER.debug("Tried to kill process, but no process is running.")

    async def logger(
        self,
        proc_outputs: dict[LogEventSource, asyncio.StreamReader],
    ) -> None:
        """
        Logger task.

        Logs the output of the process to a log file and MQTT

        :param proc_outputs: streams of data from the usercode process
        """
        log_path = self._disk_info.mount_path / "log.txt"

        if self._process is not None:
            pid = self._process.pid
        else:
            pid = -1  # Use -1 if unknown

        def log(
            fh: IO[str],
            data: str,
            log_line_idx: int,
            source: LogEventSource = LogEventSource.ASTORIA,
        ) -> None:
            fh.write(data)
            fh.flush()
            self._log_helper.send(
                pid=pid,
                priority=log_line_idx,
                content=data,
                source=source,
            )

        async def read_from_stream(
            outputs: dict[LogEventSource, asyncio.StreamReader],
            source: LogEventSource,
            log_line_idx: int,
        ) -> None:
            output = outputs[source]

            while True:
                data = None
                try:
                    data = await output.readline()
                    if not data:
                        return
                    data_str = data.decode("utf-8", errors="ignore")
                    elapsed = datetime.now(tz=UTC) - start_time
                    line = f"[{elapsed}] {data_str}"
                except Exception as exc:  # noqa: BLE001
                    LOGGER.exception("Failed to process usercode %s", source.value)
                    # Do not rely on the timestamp code to report its own failure.
                    log(
                        fh,
                        f"[Astoria] Error processing {source.value}: "
                        f"{type(exc).__name__}: {exc}\n",
                        log_line_idx,
                    )
                    # readline discards an over-limit line and raises ValueError.
                    # A stored stream exception, however, will recur on every read.
                    if data is None and (
                        not isinstance(exc, ValueError) or output.exception() is not None
                    ):
                        return
                else:
                    log(fh, line, log_line_idx, source)
                log_line_idx += 1

        with log_path.open("w") as fh:
            log_line = 0

            start_time = datetime.now(tz=UTC)
            time_passed = timedelta(0)

            # Print initial lines to the log, if any.
            # This is useful to show a message to the user in every log file.
            if self._config.system.initial_log_lines:
                log(fh, f"[{time_passed}] ---\n", log_line)

                for line in self._config.system.initial_log_lines:
                    template = Template(line)
                    line_substituted = template.safe_substitute(
                        self._metadata.model_dump()
                    )
                    log(fh, f"[{time_passed}] {line_substituted}\n", log_line)

                log(fh, f"[{time_passed}] ---\n", log_line)

            settings = self._get_robot_settings()
            if settings and settings.wifi_enabled and settings.team_tla.startswith("ZZZ"):
                log(
                    fh,
                    f"[{time_passed}] Default WiFi network name is in use.\n",
                    log_line,
                )
                log(
                    fh,
                    f"[{time_passed}] Please update the TLA in robot-settings.toml to "
                    f"your team's TLA.\n",
                    log_line,
                )

            log(fh, f"[{time_passed}] === LOG STARTED ===\n", log_line)
            log_line += 1

            await asyncio.gather(
                read_from_stream(proc_outputs, LogEventSource.STDOUT, log_line),
                read_from_stream(proc_outputs, LogEventSource.STDERR, log_line),
            )
            time_passed = datetime.now(tz=UTC) - start_time
            log(fh, f"[{time_passed}] === LOG FINISHED ===\n", log_line)
