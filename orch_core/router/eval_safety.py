# SPDX-License-Identifier: Apache-2.0
"""Read-only production admission and a thermal watchdog for live router evaluation."""

from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
import socket
import sqlite3
import subprocess
from threading import Event, Lock, Thread
from time import monotonic, time
import tomllib
from urllib.parse import urlsplit

from ..schema import Invalid, finite_number, parse_json

DEFAULT_SAFETY = Path(__file__).resolve().parents[2] / "config/router-eval.toml"
ENGINE_SETTINGS = ("context", "kv", "kv_resident", "spec", "mtp_max", "lookup", "batch_slots", "batch_groups",
                   "prefill_cap", "prefill_stages", "prefill_pipe", "slot_cache", "drafting", "spec_min_p")


@dataclass(frozen=True)
class Limits:
    gpu_index: int
    poll_interval_ms: int
    sensor_timeout_ms: int
    production_idle_sec: int
    minimum_interval_ms: int
    warm_interval_ms: int
    max_batch_size: int
    batch_cooldown_sec: int
    start_below_c: int
    throttle_c: int
    pause_c: int
    abort_c: int
    resume_c: int
    resume_stable_sec: int
    rise_window_sec: int
    strata_timeout_ms: int
    cancel_drain_sec: int

    @property
    def poll_sec(self):
        return self.poll_interval_ms / 1000


def load_limits(path):
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    if raw.keys() != Limits.__dataclass_fields__.keys() or any(type(v) is not int for v in raw.values()):
        raise Invalid("evaluation safety config requires all documented integer settings")
    limits = Limits(**raw)
    if not (limits.gpu_index >= 0 and 0 < limits.sensor_timeout_ms <= limits.poll_interval_ms <= 1000
            and 0 < limits.strata_timeout_ms <= 1000 and limits.cancel_drain_sec > 0
            and 0 <= limits.resume_c <= 73
            and limits.resume_c < limits.start_below_c <= limits.throttle_c <= 78
            and limits.throttle_c <= limits.pause_c <= 80
            and limits.pause_c < limits.abort_c < 82
            and limits.resume_stable_sec >= 60 and limits.rise_window_sec >= limits.poll_sec
            and limits.production_idle_sec >= 30 and limits.minimum_interval_ms >= 5000
            and limits.warm_interval_ms >= max(limits.minimum_interval_ms, 15000)
            and 0 < limits.max_batch_size <= 10 and limits.batch_cooldown_sec >= 60):
        raise Invalid("evaluation safety config is outside the allowed safety limits")
    return limits


@contextmanager
def engine_lease(url):
    endpoint = urlsplit(url)
    # A Linux abstract socket scopes the lease to the engine, even across result
    # directories, and the kernel releases it if the runner is killed.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as lease:
        try:
            lease.bind(f"\0orch-router-eval:{endpoint.hostname}:{endpoint.port}")
        except OSError as error:
            raise Invalid("cannot acquire the local Strata evaluation lease") from error
        yield


def gpu_sample(limits):
    result = subprocess.run(
        ["nvidia-smi", "-i", str(limits.gpu_index), "--query-gpu=temperature.gpu,power.draw,utilization.gpu",
         "--format=csv,noheader,nounits"],
        check=True, capture_output=True, text=True, timeout=limits.sensor_timeout_ms / 1000,
    )
    temperature, power, utilization = (part.strip() for part in result.stdout.strip().split(","))
    temperature = float(temperature)
    if not 0 < temperature <= 120:
        raise Invalid("invalid GPU temperature")

    def optional(value):
        try:
            number = float(value)
        except ValueError:
            return None
        return number if finite_number(number) and number >= 0 else None

    return temperature, optional(power), optional(utilization)


class Thermal:
    def __init__(self, limits):
        self.limits = limits
        self.state = "starting"
        self.cool_since = None
        self.samples = deque()
        self.rise_c_per_s = 0

    def record(self, now, temperature):
        first = not self.samples
        self.samples.append((now, temperature))
        while now - self.samples[0][0] > self.limits.rise_window_sec:
            self.samples.popleft()
        then, earlier = self.samples[0]
        self.rise_c_per_s = max(0, (temperature - earlier) / (now - then)) if now > then else 0
        if temperature >= self.limits.abort_c:
            self.state = "aborted"
        if self.state == "aborted":
            return
        if temperature >= self.limits.pause_c or (first and temperature >= self.limits.start_below_c):
            self.state = "paused"
        elif self.state != "paused" and temperature >= self.limits.throttle_c:
            self.state = "warm"
        elif first:
            self.state = "normal"

        if temperature > self.limits.resume_c:
            self.cool_since = None
        elif self.cool_since is None:
            self.cool_since = now
        elif now - self.cool_since >= self.limits.resume_stable_sec:
            self.state = "normal"

    def waiting(self, now, last_finished, pace_ms, request_sec):
        if self.state in ("starting", "paused", "aborted") or now - self.samples[-1][0] > 2 * self.limits.poll_sec:
            return "thermal"
        temperature = self.samples[-1][1]
        if temperature + self.rise_c_per_s * request_sec >= self.limits.abort_c:
            return "thermal_forecast"
        interval = max(self.limits.minimum_interval_ms, pace_ms)
        if self.state == "warm":
            interval = max(interval, self.limits.warm_interval_ms)
        return "pacing" if now - last_finished < interval / 1000 else None


class Watchdog:
    def __init__(self, limits, log, *, sensor=gpu_sample):
        self.thermal = Thermal(limits)
        self.limits = limits
        self.log = log
        self.sensor = sensor
        self.lock = Lock()
        self.stop = Event()
        self.thread = Thread(target=self._monitor, name="eval-gpu-watchdog", daemon=True)
        self.reason = None
        self.job = None
        self.case_peak = self.peak = self.start_temp = self.end_temp = None

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()

    def _monitor(self):
        while not self.stop.is_set():
            started = monotonic()
            try:
                temperature, power, utilization = self.sensor(self.limits)
                if not finite_number(temperature) or not 0 < temperature <= 120:
                    raise Invalid("invalid GPU temperature")
            except (OSError, ValueError, subprocess.SubprocessError):
                self._abort("gpu_sensor_failure")
                return
            now = monotonic()
            with self.lock:
                if self.thermal.samples and now - self.thermal.samples[-1][0] > 2 * self.limits.poll_sec:
                    self._abort_locked("gpu_sample_gap")
                    return
                self.thermal.record(now, temperature)
                if self.start_temp is None:
                    self.start_temp = temperature
                self.end_temp = temperature
                self.peak = temperature if self.peak is None else max(self.peak, temperature)
                if self.job is not None:
                    self.case_peak = max(self.case_peak, temperature)
                if self.thermal.state == "aborted":
                    self._abort_locked("gpu_abort_temperature")
            try:
                self.log("gpu_sample", temperature_c=temperature, power_w=power, utilization_pct=utilization,
                         rise_c_per_s=self.thermal.rise_c_per_s, thermal_state=self.thermal.state)
            except (OSError, ValueError):
                self._abort("telemetry_write_failure")
            if self.reason:
                return
            self.stop.wait(max(0, self.limits.poll_sec - (monotonic() - started)))

    def _abort(self, reason):
        with self.lock:
            self._abort_locked(reason)

    def _abort_locked(self, reason):
        self.reason = self.reason or reason
        if self.job is not None:
            self.job.cancel()

    def waiting(self, timing):
        with self.lock:
            self.check()
            return self.thermal.waiting(monotonic(), *timing)

    def arm(self, job, timing):
        with self.lock:
            self.check()
            if self.thermal.waiting(monotonic(), *timing):
                return False
            self.job = job
            self.case_peak = self.end_temp
            return True

    def finish(self):
        with self.lock:
            self.job = None
            peak, self.case_peak = self.case_peak, None
            return peak

    def check(self):
        if self.reason:
            raise Invalid(self.reason)


def production_db_activity(path, timeout):
    # mode=ro uses the live WAL. immutable=1 would miss production arrivals.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)) as db:
        db.execute("BEGIN")
        chat = db.execute("""SELECT MAX(started_at), MAX(finished_at),
                            MAX(finished_at IS NULL AND state!='waiting_approval') FROM chat_turns""").fetchone()
        workflow = db.execute("""SELECT MAX(ts), MAX(outcome IS NULL) FROM usage
                                WHERE kind='local-llm' AND provider!='fake'""").fetchone()
        shadow = db.execute("""SELECT MAX(started_at), MAX(state='running') FROM router_decisions
                              WHERE phase='shadow'""").fetchone()
    return bool(chat[2] or workflow[1] or shadow[1]), (chat[:2], workflow[0], shadow[0])


def strata_metrics(endpoint, timeout):
    with closing(HTTPConnection(endpoint.hostname, endpoint.port, timeout=timeout)) as conn:
        try:
            conn.request("GET", "/metrics")
            with conn.getresponse() as response:
                if response.status != 200:
                    raise Invalid(f"Strata metrics HTTP {response.status}")
                return parse_json(response.read(1_048_576))
        except (OSError, HTTPException) as error:
            raise Invalid("Strata metrics unavailable") from error


class Production:
    """Require a continuous quiet window across Strata and the production scheduler."""

    def __init__(self, config, limits):
        self.config = config
        self.limits = limits
        self.endpoint = urlsplit(config.strata_url)
        self.timeout = limits.strata_timeout_ms / 1000
        self.identity = self.engine = self.idle_since = self.previous = None
        self.own_completions = 0
        self.preemptions = 0

    def engine_activity(self):
        metrics = strata_metrics(self.endpoint, self.timeout)
        try:
            engine, live, totals = (metrics[key] for key in ("engine", "live", "totals"))
            identity = (totals["since"], engine["gen"], engine["model"], engine["version"])
            counters = [live[key] for key in ("running", "queued", "waiting", "admitting", "outside_slots")]
            state = live["state"]
            completed = totals["requests"]
            if (any(type(n) is not int or n < 0 for n in [*counters, completed])
                    or state not in ("idle", "reading", "generating")
                    or identity[2] != self.config.strata_model or not finite_number(identity[0])
                    or type(identity[1]) is not int or identity[1] <= 0
                    or not isinstance(identity[3], str) or not identity[3]):
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise Invalid("Strata did not report a loaded model and valid production activity") from error
        build = {"build": identity[3], "settings": {key: engine[key] for key in ENGINE_SETTINGS if key in engine}}
        if self.identity is None:
            self.identity, self.engine = identity, build
        elif identity != self.identity or build != self.engine:
            raise Invalid("Strata instance, model, or inference settings changed during evaluation")
        return state != "idle" or any(counters), completed

    def ready(self):
        busy, completed = self.engine_activity()
        db_busy, token = self.db_activity()
        return self.observe(monotonic(), busy or db_busy, completed, token)

    def db_activity(self):
        return production_db_activity(self.config.data / "state.sqlite", self.timeout)

    def observe(self, now, busy, completed, token):
        new_work = busy
        if self.previous is not None:
            before, previous_token = self.previous
            delta = completed - before
            if delta < 0:
                raise Invalid("Strata completion counter reset during evaluation")
            new_work |= token != previous_token or delta > self.own_completions
            self.own_completions = max(0, self.own_completions - delta)
        self.previous = completed, token
        if new_work:
            self.preemptions += self.idle_since is not None
            self.idle_since = None
            return False
        if self.idle_since is None:
            self.idle_since = now
        return now - self.idle_since >= self.limits.production_idle_sec
