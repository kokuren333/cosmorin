# SPDX-License-Identifier: Apache-2.0
"""HTTP adapter for authenticated Runner Pull requests."""

from ipaddress import ip_address
from time import monotonic

from . import gateway
from .job_contract import HASH, MAX_TRANSFER, execution_class, integer, is_production, matches
from .schema import parse_json
from .workflow_contract import keys


def direct_loopback(request):
    # Tailnet Serve reaches orchd over loopback too. Only accept the direct
    # listener authority and reject forwarded requests for local credentials.
    host = request.headers.get_all("Host", [])
    port = request.server.server_address[1]
    forwarded = ("forwarded", "x-forwarded-", "tailscale-", "x-real-ip", "via")
    return (ip_address(request.client_address[0]).is_loopback
            and host == [f"127.0.0.1:{port}"]
            and not any(name.lower().startswith(forwarded) for name in request.headers))


def reported_peer(request):
    address = request.client_address[0]
    chain = request.headers.get("X-Forwarded-For", "")
    if ip_address(address).is_loopback and chain:
        try:
            return str(ip_address(chain.split(",")[-1].strip()))
        except ValueError:
            pass
    return address


def node_credentials(request):
    authorization = request.headers.get_all("Authorization", [])
    if len(authorization) == 1 and authorization[0].startswith("Bearer "):
        return authorization[0].removeprefix("Bearer ")
    return None


def route(app, request, path, reply):
    method = request.command
    local = direct_loopback(request)
    store = app.store
    if path == ["enroll"] and method == "POST":
        body = keys(request.body(), "code", "enroll")
        with store.connection(write=True) as db:
            return reply(201, gateway.enroll(db, body, local=local))
    credential = node_credentials(request)
    with store.connection() as db:
        gateway.authenticate(db, credential, local=local)
    if path == ["lease"] and method == "POST":
        body = request.body()
        wait = integer(body.get("wait_s", 25), "wait_s", upper=25)
        deadline = monotonic() + wait
        while True:
            with store.connection(write=True) as db:
                node = gateway.authenticate(db, credential, local=local)
                leased = gateway.lease(store, db, node, body, app.config)
                if leased is not None:
                    app.scheduler.wakeup.set()
                    return reply(200, leased)
            remaining = deadline - monotonic()
            if remaining <= 0 or app.stopping.wait(min(remaining, 0.25)):
                return reply(204)
    if path == ["heartbeat"] and method == "POST":
        body = request.body()
        with store.connection(write=True) as db:
            node = gateway.authenticate(db, credential, local=local)
            result = gateway.heartbeat(store, db, node, body, reported_peer(request), app.config)
            return reply(200, result)
    if len(path) == 3 and path[0] == "capabilities" and method == "GET":
        if not matches(path[2], r"[1-9][0-9]{0,18}"):
            raise gateway.GatewayError(404, "capability_not_found")
        version = integer(int(path[2]), "version", lower=1)
        with store.connection() as db:
            gateway.authenticate(db, credential, local=local)
            return reply(200, gateway.capability(db, path[1], version, config=app.config))
    if len(path) >= 3 and path[0] == "jobs":
        return job_request(app, request, path[1], path[2:], credential, local, reply)
    raise gateway.GatewayError(404, "not_found")


def active_job(app, db, node, identity):
    job = gateway.owned_job(db, node, identity)
    if not app.config.capability_enabled(job["capability_id"], parse_json(job["envelope_json"])["resources"]):
        raise gateway.GatewayError(404, "job_not_found")
    return job


def job_request(app, request, identity, rest, credential, local, reply):
    store = app.store
    method = request.command
    if len(rest) == 2 and (rest[0], method) in {("inputs", "GET"), ("uploads", "PUT")}:
        lease_id = request.headers.get("X-Lease-ID")
        epoch = request.headers.get("X-Lease-Epoch")
        if not matches(epoch, r"[1-9][0-9]{0,18}"):
            raise gateway.GatewayError(409, "stale_lease")
        epoch = int(epoch)
        with store.connection() as db:
            db.execute("BEGIN")
            node = gateway.authenticate(db, credential, local=local)
            job = active_job(app, db, node, identity)
            gateway.fence(job, lease_id, epoch)
            if job["cancel_requested"]:
                raise gateway.GatewayError(409, "cancel_requested")
            if rest[0] == "inputs":
                return reply(200, gateway.input_artifact(store, db, node, job, rest[1]), "application/octet-stream")
        if not matches(rest[1], HASH):
            raise gateway.GatewayError(422, "invalid_upload_checksum")
        maximum = parse_json(job["envelope_json"])["resources"]["max_upload_bytes"]
        body = request.read_body(min(maximum, MAX_TRANSFER), "application/octet-stream")
        with store.connection(write=True) as db:
            node = gateway.authenticate(db, credential, local=local)
            job = active_job(app, db, node, identity)
            gateway.fence(job, lease_id, epoch)
            gateway.upload(store, db, job, rest[1], body)
        return reply(204)
    if len(rest) != 1 or method != "POST" or rest[0] not in {"start", "progress", "complete", "reconcile", "wait", "defer"}:
        raise gateway.GatewayError(404, "not_found")
    action = rest[0]
    body = request.body()
    accepted = True
    with store.connection(write=True) as db:
        node = gateway.authenticate(db, credential, local=local)
        job = active_job(app, db, node, identity)
        if action == "complete":
            accepted = gateway.complete(store, db, node, job, body, app.scheduler.finalize_job)
        elif action == "reconcile":
            accepted = gateway.reconcile(store, db, node, job, body, app.scheduler.finalize_job)
        else:
            keys(body, "lease_id epoch progress" if action == "progress" else "lease_id epoch", action)
            gateway.fence(job, body.get("lease_id"), body.get("epoch"))
            if action in {"wait", "defer"}:
                gateway.release_before_start(store, db, job, human=action == "wait")
            elif action == "start":
                if job["state"] == "leased":
                    envelope = parse_json(job["envelope_json"])
                    if is_production(envelope["resources"]) and not gateway.storage_available(app.config):
                        raise gateway.GatewayError(503, "production_storage_unavailable")
                    selected = execution_class(envelope)
                    if (selected == "gpu.exclusive" or selected == "gpu.codec" and not app.config.gpu_codec_allowed
                            or selected == "gpu.compute" and not app.config.gpu_compute_allowed):
                        gateway.requeue(store, db, job)
                        return reply(409, {"error": "gpu_policy_changed"})
                gateway.start(store, db, node, job)
            else:
                gateway.progress(store, db, node, job, body)
    app.scheduler.wakeup.set()
    if not accepted:
        raise gateway.GatewayError(409, "completion_conflict")
    if action in {"complete", "reconcile"}:
        return reply(200, {"status": "ok"})
    return reply(204)
