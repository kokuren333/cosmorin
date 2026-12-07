# SPDX-License-Identifier: Apache-2.0
"""Read-only setup diagnostics for the CLI and public workflow UI."""

from contextlib import closing
import errno
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit

from . import workflow_configurations as tiers, workflow_defaults
from .adapter import API_WORKERS, allowed_in_mode, minimal_env
from .brain_profiles import CLI_PRESETS, ProfileError, ProfileSettings, workflow_api_profile
from .config import load_config
from .profile import load_profile
from .registry import Registry, SOURCE_NAME
from .schema import Invalid, encode
from .store import STATE_DB
from .template import load_workflow


BLOG = "research-article-ja"
LABELS = dict(zip(tiers.CONFIGURATIONS, ("ベーシック", "推奨", "上級")))
PROBE_TIMEOUT = 2
MODELS_RESPONSE_LIMIT = 65536
CONFIG_ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError)


def check(name, status, message, *, code=None, action=None, state=None):
    result = {"id": name, "status": status, "message": message,
              "state": state or {"ok": "ok", "warn": "optional_missing", "fail": "needs_setup"}[status]}
    if code:
        result["code"] = code
    if action:
        result["action"] = action
    return result


def environment():
    release = platform.release().lower()
    if sys.platform == "linux":
        if Path("/.dockerenv").is_file() or Path("/run/.containerenv").is_file():
            return "docker"
        if "microsoft" in release:
            return "wsl2" if "wsl2" in release or "microsoft-standard" in release else "wsl1"
        return "linux"
    return "macos-native" if sys.platform == "darwin" else "unsupported"


def data_check(path):
    try:
        for parent in (path, *path.parents):
            try:
                parent.stat()
            except FileNotFoundError:
                continue
            break
        fs = os.statvfs(parent)
        if (not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK)
                or fs.f_flag & os.ST_RDONLY or not fs.f_bavail):
            raise PermissionError
    except OSError:
        return check("data", "fail", "データディレクトリに書き込めません。", code="E_DATA_NOT_WRITABLE",
                     action="[paths].data を、実行ユーザーが書き込めるディレクトリに設定してください。")
    message = "データディレクトリに書込み権限があります。" if parent == path else "データディレクトリの親に作成権限があります。"
    return check("data", "ok", message)


def port_check(config, listening_port):
    if listening_port is not None:
        return check("port", "ok", f"ポート {listening_port} で待ち受けています。")
    port = config.server_port
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((config.server_host, port))
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            return check("port", "warn", f"ポート {port} は使用中です。", code="E_PORT_IN_USE",
                         action="新しく起動する場合は [server].port を変更するか 0 に設定してください。")
        return check("port", "fail", "待ち受け用ポートを確保できません。", code="E_PORT_UNAVAILABLE",
                     action="[server].port を、実行ユーザーが使える番号か 0 に設定してください。")
    return check("port", "ok", f"ポート {port} は空いています。" if port else "空きポートを自動で選択できます。")


def local_check(config):
    endpoint = urlsplit(config.strata_url)
    try:
        with closing(HTTPConnection(endpoint.hostname, endpoint.port, timeout=PROBE_TIMEOUT)) as connection:
            connection.request("GET", "/v1/models")
            with connection.getresponse() as response:
                if response.status != 200:
                    message = f"ローカル推論サーバーのモデル一覧が HTTP {response.status} を返しました。"
                else:
                    body = response.read(MODELS_RESPONSE_LIMIT + 1)
                    listing = json.loads(body) if len(body) <= MODELS_RESPONSE_LIMIT else None
                    if isinstance(listing, dict) and isinstance(listing.get("data"), list) and listing["data"]:
                        return check("llm.local", "ok", "ローカル推論サーバーのモデル一覧を取得できました。")
                    message = "ローカル推論サーバーから有効なモデル一覧を取得できません。"
    except (ValueError, RecursionError):
        message = "ローカル推論サーバーのモデル一覧を読み取れません。"
    except (OSError, HTTPException):
        message = "ローカル推論サーバーのモデル一覧に接続できません。"
    return check("llm.local", "warn", message, code="E_CAP_LLM_LOCAL_MISSING",
                 action="推論サーバーを起動し、[server].strata_url と /v1/models を確認してください。")


def run_probe(argv, config, *, cwd=None):
    try:
        return subprocess.run(argv, cwd=cwd, env=minimal_env(path=config.adapter_path, home=Path.home(),
                                                            lang=config.adapter_lang),
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=PROBE_TIMEOUT, check=False).returncode
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def cli_checks(config):
    result = {}
    for cli in (preset.cli for preset in CLI_PRESETS.values()):
        name = f"cli.{cli}"
        command = shutil.which(cli, path=config.adapter_path)
        if command is None:
            item = check(name, "warn", f"{cli} が見つかりません。", code="E_CLI_MISSING",
                         action=f"{cli} を用意し、そのディレクトリを [adapter_env].path に加えてください。")
        elif run_probe([command, "--version"], config) != 0:
            item = check(name, "warn", f"{cli} のバージョン照会に失敗しました。", code="E_CLI_VERSION",
                         action=f"同じユーザーで {cli} --version が成功することを確認してください。")
        elif cli == "agy":
            item = check(name, "warn", "agy は起動できます。ログイン状態は未確認です。", code="E_CLI_AUTH_UNVERIFIED",
                         action="ログイン後に設定 → 頭脳から接続をテストしてください。")
        elif not tiers.cli_ready(cli, config.adapter_path, Path.home(), config.adapter_lang, int(monotonic() // 30)):
            item = check(name, "warn", f"{cli} のログイン状態を確認できません。", code="E_CLI_AUTH_UNVERIFIED",
                         action=f"Cosmorin と同じユーザーで {cli} にログインしてください。")
        else:
            item = check(name, "ok", f"{cli} のバージョン照会とログイン状態の確認が成功しました。")
        result[cli] = item
    return result


def api_check(profile, config):
    name = f"api.{profile.id}"
    try:
        credential = profile.credentials(config.source)
    except ProfileError as error:
        return check(name, "warn", "API キーを読み込めません。", code=error.code,
                     action="キー環境変数か、実行ユーザー所有で権限が 0600 のキーファイルを確認してください。")
    if not credential and not profile.loopback:
        return check(name, "warn", "API キーの参照先が設定されていません。", code="E_API_CREDENTIAL_UNSET",
                     action="設定 → 頭脳でキー環境変数かキーファイルを指定してください。")
    return check(name, "ok", "API 設定とキーの参照先を確認しました。" if credential else "キーなしのループバック API です。")


def l1_check(config, route):
    name = "exec.l1"
    if route not in {"linux", "wsl2", "docker"}:
        return check(name, "warn", "この環境では L1 を使用できません。", code="E_CAP_ROUTE_NO_L1",
                     action="Docker 版を使用してください。", state="unavailable_here")
    if tiers.available_programs(config):
        try:
            with TemporaryDirectory(prefix="orch-doctor-") as scratch:
                if run_probe([str(config.l1), scratch, "--", "true"], config, cwd=scratch) == 0:
                    return check(name, "ok", "L1 内で起動試験が成功しました。")
        except OSError:
            pass
    return check(name, "warn", "L1 ランチャーまたは起動試験を確認できません。", code="E_CAP_L1_PROBE_FAILED",
                 action="[paths].l1、bwrap、ユーザー名前空間の利用可否を確認してください。", state="needs_setup")


def read_blog(config, *, db=None):
    """Use the active workflow when present, otherwise inspect the bundled source."""
    if not config.profile.workflow_enabled(BLOG):
        return None, {}
    if db is not None and db.execute("SELECT 1 FROM workflows WHERE id=?", (BLOG,)).fetchone():
        workflow, _ = Registry(config, None).resolve(BLOG, db=db, render_style=False)
        values, _ = workflow_defaults.bind_inputs(db, workflow, {}, config=config)
        return workflow, values
    if config.profile.templates_enabled():
        sources = []
        for path in config.templates.glob(f"{BLOG}*"):
            match = SOURCE_NAME.fullmatch(path.stem)
            if (match and match[1] == BLOG and path.suffix in {".yaml", ".yml", ".json"}
                    and path.is_file() and path.resolve().is_relative_to(config.templates)):
                sources.append((int(match[2] or 1), path))
        if sources:
            version, path = max(sources)
            workflow = load_workflow(path, config, render_style=False)
            if workflow.id == BLOG and workflow.spec["version"] == version:
                return workflow, {}
    return None, {}


def blog_from_disk(config):
    db_path = config.data / STATE_DB
    if not db_path.is_file():
        return read_blog(config)
    journal = db_path.with_name(db_path.name + "-wal")

    def inspect(options):
        with closing(sqlite3.connect(db_path.as_uri() + options, uri=True, timeout=PROBE_TIMEOUT)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            return read_blog(config, db=db)

    def identity():
        info = db_path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    if not journal.exists():
        # SQLite creates journal sidecars even for mode=ro on an idle WAL database.
        before = identity()
        try:
            snapshot = inspect("?mode=ro&immutable=1")
        except sqlite3.Error:
            if not journal.exists() and identity() == before:
                raise
        else:
            if not journal.exists() and identity() == before:
                return snapshot
    # A live WAL needs ordinary SQLite locking to include committed changes.
    return inspect("?mode=ro")


def diagnose_workflow(config, workflow, supplied, *, local, cli, l1, mode="normal"):
    values = {name: spec.get("default") for name, spec in workflow.inputs.items()}
    values.update(tiers.input_defaults(workflow, config) | supplied)
    api_ready = {}

    def worker_ready(worker):
        if worker is None or not allowed_in_mode(mode, worker["kind"]):
            return False
        kind = worker["kind"]
        if kind == "local-llm":
            return local["status"] == "ok"
        if kind in API_WORKERS:
            if kind not in api_ready:
                try:
                    api_ready[kind] = bool(workflow_api_profile(config, kind).credentials(config.source))
                except CONFIG_ERRORS:
                    api_ready[kind] = False
            return api_ready[kind]
        executable = tiers.PRESETS.get(kind, {}).get("executable")
        return executable in cli and cli[executable]["status"] == "ok"

    statuses = tiers.readiness(workflow, values, config, mode, worker_ready=worker_ready,
                               programs_ready=l1["status"] == "ok", check_modules=True, supplied=supplied)
    writer = worker_ready(values.get("writer"))
    codex = cli.get("codex", {}).get("status") == "ok"
    capabilities = {
        "llm.local": local,
        "exec.l1": l1,
        "llm.cloud": capability("llm.cloud", writer and values["writer"]["kind"] != "local-llm",
                                "執筆用のクラウド頭脳", "E_CAP_WRITER_NOT_READY",
                                "執筆用のクラウド頭脳を設定し、CLI のログインまたは API キーを確認してください。"),
        "web.search": capability("web.search", codex, "Web 検索用の Codex", "E_RESEARCH_NO_WEB",
                                 "Codex CLI を用意してログインするか、資料を使う方式を選んでください。"),
        "image.generate": capability("image.generate", codex, "画像生成用の Codex", "E_IMAGE_UNAVAILABLE",
                                      "Codex CLI を用意してログインしてください。"),
    }
    problems = {
        "exec.l1": l1,
        "writer": capabilities["llm.cloud"],
        "planner": check("planner", "warn", "構成用の頭脳を使えません。", code="E_BRAIN_UNAVAILABLE",
                         action="ローカル推論サーバーか、構成に使える執筆用の頭脳を用意してください。"),
        "research": capabilities["web.search"],
        "tables": check("tables", "warn", "表の生成用の頭脳を使えません。", code="E_BRAIN_UNAVAILABLE",
                        action="表の生成用の頭脳を用意するか、表の画像化をオフにしてください。"),
        "image": capabilities["image.generate"],
        "character": check("character", "warn", "サムネイル用の画像入力がありません。", code="E_IMAGE_NEEDS_CHARACTER",
                           action="キャラクター画像を選ぶか、サムネイルをオフにしてください。"),
    }
    requested = values["configuration"]
    # Match admission's automatic choice even when stronger diagnostic probes flag the choice.
    selected = (tiers.automatic_configuration(tiers.readiness(workflow, values, config, mode, names=("recommended",)))
                if requested == "auto" else requested)
    for name, status in statuses.items():
        items = []
        for role in status["missing"]:
            if role == "writer" and name == "basic":
                items.append(check(role, "warn", "ベーシックで選んだ頭脳を使えません。", code="E_CAP_WRITER_NOT_READY",
                                   action="使える頭脳を選び、その CLI・キー・ローカルサーバーを確認してください。"))
            else:
                items.append(problems[role])
        roles = tiers.assignment(workflow, name, values, config, mode, worker_ready=worker_ready)
        materials = values["research_mode"] == "materials" or (
            values["research_mode"] == "auto" and roles.get("research") is None)
        status.update(label=LABELS[name], issues=items,
                      state="ok" if status["ok"] else
                      "unavailable_here" if any(item["state"] == "unavailable_here" for item in items) else "needs_setup",
                      inputs_needed=[check("materials", "warn", "資料の方式では資料が必要です。",
                                           code="E_RESEARCH_NEEDS_MATERIALS", action="実行時に資料を1件以上添えてください。")]
                      if materials and not values["materials"] else [])
    return {"id": workflow.id, "version": workflow.spec["version"], "requested": requested, "selected": selected,
            "ok": any(status["ok"] for status in statuses.values()), "configurations": statuses}, capabilities


def diagnose(config_path, profile, data, *, config=None, listening_port=None, blog=None):
    route = environment()
    checks = [check("environment", "ok", route) if route not in {"wsl1", "unsupported"} else
              check("environment", "fail", route, code="E_ROUTE_UNSUPPORTED_OS", state="unavailable_here",
                    action="Linux、WSL2、または Docker 版を使用してください。")]
    if config is None:
        try:
            selected = load_profile(profile, config_path=config_path)
        except CONFIG_ERRORS:
            checks.append(check("profile", "fail", "プロファイルを読み込めません。", code="E_PROFILE_LOAD",
                                action="--profile で指定した ID または TOML ファイルを確認してください。"))
            return report(checks)
        checks.append(check("profile", "ok", f"{selected.data['id']} ({selected.data['edition']})"))
        try:
            config = load_config(config_path, data=data, profile=profile)
        except CONFIG_ERRORS:
            checks.append(check("config", "fail", "設定を読み込めません。", code="E_CONFIG_INVALID",
                                action="--config の TOML と [paths] で参照するファイルの形式・権限を確認してください。"))
            return report(checks)
    else:
        checks.append(check("profile", "ok", f"{config.profile.data['id']} ({config.profile.data['edition']})"))
    catalog = None
    try:
        catalog = ProfileSettings(config).read() if config.profile.enabled("brain_selector") else None
        checks.append(check("config", "ok", "設定を読み込みました。"))
    except CONFIG_ERRORS:
        checks.append(check("config", "fail", "頭脳の設定を読み込めません。", code="E_PROVIDER_CONFIG_INVALID",
                            action="[providers] の既定の頭脳と各プロファイルを確認してください。"))
    checks.append(check("auth", "ok", "ログイン用トークンが設定されています。") if config.auth_token.strip() else
                  check("auth", "fail", "ログイン用トークンが空です。", code="E_AUTH_TOKEN_MISSING",
                        action="[auth].token に自分で生成したトークンを設定してください。"))
    checks.extend((data_check(config.data), port_check(config, listening_port)))
    local = local_check(config)
    cli = cli_checks(config)
    l1 = l1_check(config, route)
    checks.extend((local, *cli.values(), l1))
    if catalog:
        checks.extend(api_check(item, config) for item in catalog.configured.values() if item.type == "api")
    capabilities = {"llm.local": local, "exec.l1": l1}
    workflow = None
    if config.profile.workflow_enabled(BLOG):
        try:
            definition, values = blog() if blog is not None else blog_from_disk(config)
            if not definition or not definition.configuration:
                raise Invalid("workflow_has_no_configurations")
            workflow, capabilities = diagnose_workflow(config, definition, values, local=local, cli=cli, l1=l1)
        except (*CONFIG_ERRORS, sqlite3.Error):
            checks.append(check(BLOG, "warn", "ブログ記事ワークフローの3構成を読み込めません。",
                                code="E_WORKFLOW_UNAVAILABLE", state="needs_setup",
                                action="同梱のブログ記事ワークフローを導入し、3構成に対応した版を有効にしてください。"))
    return report(checks, workflow=workflow, capabilities=capabilities)


def capability(name, ready, message, code, action):
    if ready:
        return check(name, "ok", f"{message}の準備ができています。")
    return check(name, "warn", f"{message}の準備が必要です。", code=code, action=action, state="needs_setup")


def report(checks, *, workflow=None, capabilities=None):
    counts = {status: sum(item["status"] == status for item in checks) for status in ("ok", "warn", "fail")}
    return {"ok": counts["fail"] == 0, "summary": counts, "checks": checks,
            "capabilities": capabilities or {}, "workflow": workflow}


def print_check(item, *, indent=""):
    code = f" [{item['code']}]" if "code" in item else ""
    print(f"{indent}{item['status']} {item['id']}{code} — {item['message']}")
    if "action" in item:
        print(f"{indent}  {item['action']}")


def main(args):
    result = diagnose(args.config, args.profile, args.data_dir)
    if args.json:
        print(encode(result))
    else:
        counts = result["summary"]
        print(f"orch doctor — {counts['ok']} ok / {counts['warn']} warn / {counts['fail']} fail")
        for item in result["checks"]:
            print_check(item)
        for name, item in result["capabilities"].items():
            if name not in {"llm.local", "exec.l1"}:
                print_check(item)
        if workflow := result["workflow"]:
            print(f"ブログ記事作成 v{workflow['version']} — 既定の選択 {LABELS[workflow['selected']]}")
            for status in workflow["configurations"].values():
                print(f"  {'ok' if status['ok'] else 'warn'} {status['label']}")
                for item in status["issues"] + status["inputs_needed"]:
                    print_check(item, indent="    ")
                if status.get("alternatives"):
                    labels = [LABELS[item["configuration"]] for item in status["alternatives"]]
                    print(f"    利用できる構成 {'、'.join(labels)}")
    return int(not result["ok"])
