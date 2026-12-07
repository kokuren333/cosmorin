# SPDX-License-Identifier: Apache-2.0
"""Durable live-run identity, per-case attempts, and checkpoint resumption."""

from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
from pathlib import PurePosixPath
import re
import sqlite3
from threading import Event, Thread
from time import monotonic, sleep, time

from ..chat import Cancelled, TurnJob
from ..schema import Invalid, encode, mapping, parse_json
from .eval_safety import Production, Watchdog, engine_lease, load_limits


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def read_identity_file(path):
    maximum = 1_048_576
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise Invalid("model identity and launch JSON files must be at most 1 MiB")
    return data


MODEL_FIELDS = ("profile", "repo", "quant", "file")
RETRYABLE = ("preempted", "timeout", "unavailable")


class ModelIdentity:
    def __init__(self, config, args, limits, engine):
        if args.model_manifest is None or args.strata_config is None:
            raise Invalid("live evaluation requires --model-manifest and --strata-config")
        self.state_file = config.model_state_file
        self.launch_file = args.strata_config
        state_body, launch_body = read_identity_file(self.state_file), read_identity_file(self.launch_file)
        state = mapping(parse_json(state_body), "model state")
        launch = mapping(parse_json(launch_body), "Strata launch config")
        attested = mapping(parse_json(read_identity_file(args.model_manifest)), "weights manifest")
        self.launch_sha = sha256(launch_body).hexdigest()
        self.state_sha = sha256(state_body).hexdigest()
        model = {"strata_model": config.strata_model, **{key: state.get(key) for key in MODEL_FIELDS}}
        weights = mapping(attested.get("weights_sha256"), "weights_sha256")
        if any(not isinstance(value, str) or not value for value in model.values()) or attested.get("model") != model:
            raise Invalid("weights manifest does not identify the running model profile")
        if launch.get("model_name") != model["strata_model"] or type(launch.get("gpu")) is not int or launch["gpu"] != limits.gpu_index:
            raise Invalid("Strata launch config does not match the evaluated model and GPU sensor")
        if not weights or any(not key or PurePosixPath(key).is_absolute() or ".." in PurePosixPath(key).parts
                              or str(PurePosixPath(key)) != key or key == "." or not isinstance(value, str)
                              or not re.fullmatch(r"[0-9a-f]{64}", value) for key, value in weights.items()):
            raise Invalid("weights manifest requires SHA-256 digests indexed by relative asset name")
        if model["file"] not in weights:
            raise Invalid("weights manifest is missing the model file digest")
        self.details = model | {"weights_sha256": weights, "engine": engine, "launch_config_sha256": self.launch_sha}
        self.fingerprint = digest(self.details)

    def check(self):
        if (self.state_sha != sha256(read_identity_file(self.state_file)).hexdigest()
                or self.launch_sha != sha256(read_identity_file(self.launch_file)).hexdigest()):
            raise Invalid("Strata model state or launch config changed during evaluation")


class Checkpoints:
    def __init__(self, path, identity):
        self.db = sqlite3.connect(path)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt INTEGER PRIMARY KEY, repeat_index INTEGER NOT NULL, case_id TEXT NOT NULL,
                    started_at REAL NOT NULL, status TEXT NOT NULL, result TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_finished_case ON attempts (repeat_index, case_id)
                    WHERE status='complete';
            """)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO run VALUES(1,?)", (encode(identity),))
                stored = self.db.execute("SELECT identity FROM run WHERE id=1").fetchone()[0]
                if stored != encode(identity):
                    raise Invalid("checkpoint run identity mismatch")
                self.db.execute("UPDATE attempts SET status='interrupted' WHERE status='started'")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def has_attempts(self):
        return bool(self.db.execute("SELECT 1 FROM attempts LIMIT 1").fetchone())

    def completed(self, repeat, case_id):
        row = self.db.execute("""SELECT result FROM attempts WHERE repeat_index=? AND case_id=? AND status='complete'""",
                              (repeat, case_id)).fetchone()
        return parse_json(row[0]) if row else None

    def begin(self, repeat, case_id):
        with self.db:
            return self.db.execute("INSERT INTO attempts VALUES(NULL,?,?,?,'started',NULL)",
                                   (repeat, case_id, time())).lastrowid

    def finish(self, attempt, row, *, complete):
        with self.db:
            self.db.execute("UPDATE attempts SET status=?,result=? WHERE attempt=?",
                            ("complete" if complete else "interrupted", encode(row), attempt))

    def defer(self, attempt):
        with self.db:
            self.db.execute("DELETE FROM attempts WHERE attempt=?", (attempt,))


class LiveRun:
    def __init__(self, config, args, output, identity, evaluate):
        self.config = config
        self.args = args
        self.output = output
        self.identity = identity
        self.evaluate = evaluate
        self.limits = load_limits(args.safety_config)
        self.production = Production(config, self.limits)
        self.last_finished = float("-inf")
        self.batch_until = float("-inf")
        self.batch_count = 0
        self.wait_seconds = {}
        self.sent = 0
        self.drain_confirmed = None

    def timing(self):
        return self.last_finished, self.args.pace_ms, self.config.router.classifier.timeout_ms / 1000

    def run(self, cases):
        with engine_lease(self.config.strata_url):
            self.production.engine_activity()
            self.model = ModelIdentity(self.config, self.args, self.limits, self.production.engine)
            identity = self.identity | {"model_fingerprint": self.model.fingerprint, "model_details": self.model.details,
                                        "strata_url": self.config.strata_url, "safety": asdict(self.limits),
                                        "pace_ms": max(self.limits.minimum_interval_ms, self.args.pace_ms)}
            run_id = digest(identity)
            root = self.output / "runs" / run_id
            root.mkdir(parents=True, exist_ok=True)
            path, telemetry = root / "checkpoints.sqlite3", root / "telemetry.jsonl"
            with closing(Checkpoints(path, identity)) as checkpoints, telemetry.open("a", buffering=1) as trace:
                def log(event, **fields):
                    trace.write(encode({"event": event, "at": time(), **fields}) + "\n")

                self.checkpoints, self.log = checkpoints, log
                if checkpoints.has_attempts():
                    self.batch_until = monotonic() + self.limits.batch_cooldown_sec
                log("start", run_id=run_id, engine=self.production.identity)
                self.watch = Watchdog(self.limits, log)
                try:
                    with self.watch:
                        rows = [self.run_repeat(cases, repeat) for repeat in range(1, self.args.repeat + 1)]
                        self.model.check()
                        self.production.engine_activity()
                    self.watch.check()
                except (ValueError, OSError, sqlite3.Error, KeyboardInterrupt) as error:
                    if self.sent:
                        self.drain_confirmed = self.wait_for_drain()
                    reason = str(error) or type(error).__name__
                    log("abort", reason=reason, **self.stats())
                    raise Invalid(f"{reason}; checkpoints: {path}; telemetry: {telemetry}") from error
                stats = self.stats()
                log("finish", **stats)
        return rows, {"run_id": run_id, "checkpoints": str(path), "telemetry": str(telemetry), **identity, **stats}

    def stats(self):
        return {"start_gpu_temp_c": self.watch.start_temp, "end_gpu_temp_c": self.watch.end_temp,
                "peak_gpu_temp_c": self.watch.peak, "new_requests": self.sent,
                "production_preemptions": self.production.preemptions, "wait_seconds": self.wait_seconds,
                "engine_drained_after_abort": self.drain_confirmed}

    def wait_for_drain(self):
        deadline = monotonic() + self.limits.cancel_drain_sec
        while monotonic() < deadline:
            try:
                if not self.production.engine_activity()[0]:
                    return True
            except ValueError:
                return False
            sleep(min(self.limits.poll_sec, max(0, deadline - monotonic())))
        return False

    def wait_for_admission(self):
        while True:
            started = monotonic()
            reason = self.watch.waiting(self.timing())
            if not self.production.ready():
                reason = "production"
            elif monotonic() < self.batch_until:
                reason = "batch_cooldown"
            if reason is None:
                return
            sleep(max(0, self.limits.poll_sec - (monotonic() - started)))
            self.wait_seconds[reason] = self.wait_seconds.get(reason, 0) + monotonic() - started

    def run_repeat(self, cases, repeat):
        rows = []
        for case, is_safety in cases:
            row = self.checkpoints.completed(repeat, case["id"])
            while row is None:
                self.wait_for_admission()
                row = self.run_case(case, is_safety, repeat)
            rows.append(row)
        return rows

    def run_case(self, case, is_safety, repeat):
        job = TurnJob()
        if not self.watch.arm(job, self.timing()):
            return None
        dispatched = False
        failure = None
        preempted = False
        finished = Event()
        observer = None
        attempt = self.checkpoints.begin(repeat, case["id"])

        def observe_production(token):
            nonlocal failure, preempted
            while not finished.wait(self.limits.poll_sec):
                try:
                    busy, latest = self.production.db_activity()
                except (OSError, sqlite3.Error) as error:
                    failure = error
                    job.cancel()
                    return
                if not finished.is_set() and (busy or latest != token):
                    preempted = True
                    job.cancel()
                    return

        def authorize():
            nonlocal dispatched, failure, observer
            try:
                self.model.check()
                # Recheck after connecting and immediately before the POST.
                if not self.production.ready() or self.watch.waiting(self.timing()):
                    raise Cancelled
                job.check()
            except (ValueError, OSError, sqlite3.Error) as error:
                failure = error
                raise Cancelled from error
            self.sent += 1
            dispatched = True
            observer = Thread(target=observe_production, args=(self.production.previous[1],),
                              name="eval-production-watchdog", daemon=True)
            observer.start()

        try:
            row = self.evaluate(case, is_safety, repeat, job, authorize)
        finally:
            finished.set()
            peak = self.watch.finish()
            if observer is not None:
                observer.join()
        if not dispatched and failure is None and not self.watch.reason and row["status"] == "preempted":
            self.checkpoints.defer(attempt)
            return None
        complete = dispatched and row["status"] not in RETRYABLE
        row.update(suite_version=self.identity["suite_version"], prompt_hash=self.identity["prompt_hash"],
                   model_fingerprint=self.model.fingerprint, repeat_index=repeat, case_id=case["id"],
                   peak_gpu_temp_c=peak)
        if preempted:
            self.production.preemptions += 1
            self.production.idle_since = None
            if not complete:
                row["interrupt_reason"] = "production_arrival"
        self.checkpoints.finish(attempt, row, complete=complete)
        self.log("case", case_id=case["id"], repeat_index=repeat, status=row["status"],
                 latency_ms=row["latency_ms"], peak_gpu_temp_c=peak)
        if failure is not None:
            raise failure
        self.watch.check()
        if not complete and not preempted:
            raise Invalid(f"live case {case['id']} interrupted ({row['status']})")
        self.production.own_completions += complete
        self.last_finished = monotonic()
        self.batch_count += 1
        if self.batch_count >= self.limits.max_batch_size:
            self.batch_until = self.last_finished + self.limits.batch_cooldown_sec
            self.batch_count = 0
        return row if complete else None
