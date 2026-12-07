# SPDX-License-Identifier: Apache-2.0
"""Structured decisions and execution traces from the persisted audit trail."""

from pathlib import Path

from .adapter import LUNA
from .router.audit import trace_view as router_trace
from .schema import parse_json
from .adapter import CHAT_PROVIDER
from .workflow_contract import KINDS_POLICY

SCHEMA = """CREATE TABLE IF NOT EXISTS run_attempt_trace (
    run_id TEXT NOT NULL, node_id TEXT NOT NULL, attempt INTEGER NOT NULL,
    inputs_json TEXT NOT NULL, outputs_json TEXT, style_json TEXT, finished_at REAL, refused INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(run_id,node_id,attempt), FOREIGN KEY(run_id,node_id) REFERENCES nodes(run_id,node_id))"""

CHAT_SCHEMA = """CREATE TABLE IF NOT EXISTS chat_local_spans (
    turn_id TEXT NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, model TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL NOT NULL, outcome TEXT NOT NULL,
    in_tok INTEGER, out_tok INTEGER, cached_tok INTEGER, wall_ms INTEGER NOT NULL, refused INTEGER NOT NULL)"""

TEXT = {
    "input_defaulted": "{input}: 既定の「{value}」",
    "worker_selected": "{node_id}: {source}の {kind} {model}",
    "node_skipped": "{node_id}: {detail}のため省略",
    "node_reused": "{node_id}: 前のランの成果物を再利用",
    "retry_scheduled": "{node_id}: {error_class} のため再試行（{attempt}/{max}）",
    "escalation_proposed": "{node_id}: 失敗したため {to} への格上げを提案",
    "escalation_disabled_secret": "{node_id}: シークレットのため格上げを使わない",
    "quota_wait": "{node_id}: {pool} の利用枠の空きを待つ",
    "style_resolved": "{node_id}: 文体 {pack} v{version}（除外: {excluded}）",
    "egress_refused": "{node_id}: 送信前の検査で停止（{rule}）",
    "search_requested": "Web 検索: 発言で検索が指定されたため実行",
    "model_tool_search": "モデルが要求した Web 検索を既存の検索経路に渡しました",
    "model_tool_stripped": "モデルのツール呼び出しを回答から除きました（{reason}）",
    "router_decided": "委任の判定 {decision}（{capability}・{necessity}）",
    "auto_delegation_fired": "Auto が @{tool} に調査を委任（{reason}）",
    "auto_delegation_withdrawn": "Auto が委任を取り下げて直接回答（{reason}）",
    "delegation_requested_auto": "@{tool}: Auto が指定（{model}）",
    "delegation_requested": "@{tool}: 発言で指定（{model}）",
    "delegation_policy_checked": "モード {chat_mode}: 明示の指定を確認",
    "payload_minimized": "送る内容を組み立てました（{total_chars} 字）",
    "egress_screened": "送信前の検査（拒否: {deny}、確認: {review}）",
    "egress_approval_required": "送信の確認が必要です（{reasons}）",
    "egress_approved": "送信を承認しました",
    "delegation_followup": "結果の引継ぎ（{mode}）",
    "delegation_failed": "@{tool}: {error_class}",
    "refs_included": "参照 {count} 件を文脈に含めた（切り詰め {truncated} 件）",
}


def decision(store, db, scope, identity, subject, code, *, node_id=None, **params):
    args = ({"node_id": node_id} if node_id is not None else {}) | params
    display = args.copy()
    if code == "worker_selected":
        display["node_id"] = node_id or "delegate"
        display["source"] = "既定" if params["source"] in {"default", "role_default"} else "入力"
    if code == "egress_refused":
        display.setdefault("node_id", "委任")
    if code == "model_tool_stripped":
        display["reason"] = {
            "recovery_limit": "回答の再試行は1回まで",
            "secret": "シークレットモード",
            "search_off": "この発言の Web 検索はオフ",
            "unsupported": "対応していないツール",
            "budget_spent": "この発言の検索枠は使用済み",
            "not_tail": "回答の途中に出現",
            "invalid_query": "検索語が無効",
            "delegation_result": "委任結果に含まれるツール呼び出し",
            "additional_call": "同じ回答内の追加呼び出し",
        }[params["reason"]]
    text_code = "delegation_requested_auto" if code == "delegation_requested" and args.get("source") == "auto_router" else code
    payload = {"subject": subject, "code": code, "params": args, "text": TEXT[text_code].format(**display)}
    if node_id is not None:
        payload["node_id"] = node_id
    if scope == "run":
        store.event(db, identity, "decision", **payload)
    else:
        store.emit(db, scope, identity, "decision", **payload)


def decisions(db, scope, identity):
    return [{"seq": row["seq"], "ts": row["ts"], **parse_json(row["payload_json"])}
            for row in db.execute("""SELECT seq,ts,payload_json FROM events WHERE scope=? AND scope_id=?
                                     AND type='decision' ORDER BY seq""", (scope, identity))]


def counters(row):
    return {key: row[key] for key in ("calls", "in_tok", "out_tok", "cached_tok", "wall_ms")}


def run_trace(db, run_id, root):
    spans = []
    rows = db.execute("""SELECT u.*,t.inputs_json,t.outputs_json,t.style_json,t.finished_at,t.refused,n.effort,l.id egress_id
                        FROM usage u JOIN nodes n USING(run_id,node_id)
                        LEFT JOIN run_attempt_trace t USING(run_id,node_id,attempt)
                        LEFT JOIN egress_log l USING(run_id,node_id,attempt)
                        WHERE u.run_id=? ORDER BY u.ts,u.node_id,u.attempt""", (run_id,))
    for row in rows:
        outcome = row["outcome"]
        egress = (row["provider"] if row["kind"] == CHAT_PROVIDER
                  else next(iter(KINDS_POLICY.get(row["kind"], ((), ()))[1]), None))
        finished = row["finished_at"]
        if finished is None and row["wall_ms"] is not None:
            finished = row["ts"] + row["wall_ms"] / 1000
        directory = Path(root) / "runs" / run_id / row["node_id"] / str(row["attempt"])
        spans.append({"node_id": row["node_id"], "attempt": row["attempt"], "kind": row["kind"],
                      "model": row["model"], "provider": row["provider"], "started_at": row["ts"], "finished_at": finished,
                      "outcome": outcome, "error_class": outcome if outcome not in (None, "ok") else None,
                      "usage": counters(row), "egress": {"cloud": bool(row["cloud"]), "provider": egress,
                                                        "refused": bool(row["refused"]) or outcome == "refused",
                                                        "egress_id": row["egress_id"]},
                      "style": parse_json(row["style_json"] or "null"),
                      "inputs": parse_json(row["inputs_json"] or "[]"),
                      "outputs": parse_json(row["outputs_json"] or "[]"),
                      "log_available": (directory / "stderr.log").is_file()})
    return {"decisions": decisions(db, "run", run_id), "spans": spans}


def chat_trace(db, chat_id, turn_id, root=None):
    spans = []
    for row in db.execute("""SELECT k.*,COALESCE(u.calls,0) calls,u.in_tok,u.out_tok,u.cached_tok,u.wall_ms,
                            u.provider,u.model,u.outcome FROM chat_tool_calls k
                            JOIN chat_turns t ON t.id=k.turn_id LEFT JOIN usage u ON u.call_id=k.id
                            WHERE t.chat_id=? AND t.id=? ORDER BY k.started_at""", (chat_id, turn_id)):
        error = row["error_class"]
        span = {"kind": "codex-search", "model": row["model"] or LUNA, "provider": row["provider"] or "openai-codex",
                "started_at": row["started_at"], "finished_at": row["finished_at"],
                "outcome": row["outcome"] or error, "error_class": error, "usage": counters(row),
                "egress": {"cloud": True, "provider": "openai", "refused": error == "refused"}}
        event = db.execute("""SELECT payload_json FROM events WHERE scope='chat' AND scope_id=? AND type='tool_result'
                              AND json_extract(payload_json,'$.call_id')=? ORDER BY seq DESC LIMIT 1""",
                           (turn_id, row["id"])).fetchone()
        payload = parse_json(event["payload_json"]) if event else {}
        span.update(query=row["query"], source_count=len(payload.get("sources", [])))
        spans.append(span)
    for row in db.execute("SELECT * FROM chat_local_spans WHERE turn_id=?", (turn_id,)):
        provider = "strata" if row["provider_id"] == "local" else row["provider_id"]
        kind = "local-llm" if row["provider_id"] == "local" else "chat-provider"
        spans.append({"kind": kind, "phase": row["kind"], "model": row["model"], "provider": provider,
                      "started_at": row["started_at"], "finished_at": row["finished_at"], "outcome": row["outcome"],
                      "error_class": row["outcome"] if row["outcome"] != "ok" else None,
                      "usage": {"calls": 1, **{key: row[key] for key in
                                                ("in_tok", "out_tok", "cached_tok", "reasoning_tok", "total_tok", "wall_ms")
                                                if row[key] is not None}},
                      "egress": {"cloud": bool(row["cloud"]), "provider": provider, "refused": bool(row["refused"])}})
    linked = db.execute("SELECT delegate_run_id FROM chat_turns WHERE id=?", (turn_id,)).fetchone()
    if root is not None and linked and linked["delegate_run_id"]:
        cloud = run_trace(db, linked["delegate_run_id"], root)["spans"]
        event = db.execute("""SELECT payload_json FROM events WHERE scope='chat' AND scope_id=?
                              AND type='tool_result' ORDER BY seq DESC LIMIT 1""", (turn_id,)).fetchone()
        if event:
            data = parse_json(event["payload_json"])
            for span in cloud:
                if span["kind"] == "codex-search":
                    span.update(query=data["query"], source_count=len(data["sources"]))
        spans.extend(cloud)
    for row in db.execute("""SELECT * FROM egress_log WHERE turn_id=? AND run_id IS NULL
                             ORDER BY ts""", (turn_id,)):
        spans.append({"kind": row["kind"], "model": row["model"], "provider": row["provider"],
                      "started_at": row["ts"], "finished_at": row["ts"], "outcome": row["outcome"],
                      "usage": parse_json(row["usage_json"] or "{}"),
                      "egress": {"cloud": True, "provider": row["provider"],
                                 "refused": row["outcome"] == "refused", "egress_id": row["id"]}})
    spans.sort(key=lambda row: row["started_at"])
    entry = db.execute("""SELECT payload_json FROM events WHERE scope='chat' AND scope_id=? AND type='refs_resolved'
                          ORDER BY seq DESC LIMIT 1""", (turn_id,)).fetchone()
    return {"decisions": decisions(db, "chat", turn_id), "spans": spans,
            "refs": parse_json(entry["payload_json"])["refs"] if entry else [], "router": router_trace(db, turn_id)}
