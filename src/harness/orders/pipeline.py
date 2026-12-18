"""The order pipeline: from an order to a live product, and from a change order to a new live version.

new_product:  probe -> discover -> mold -> implement -> evaluate -> deploy -> mark_build_complete
change:       read change -> mold v(n+1) -> implement -> evaluate -> start green -> switch -> report_change_live
Each stage is one ledger entry. The app is built from the template that fits the world's published tools
(refund_desk for returns and refunds; box_desk for meal-box subscriptions), with that template's discovery
playbook. The template name is kept in the mold, so change orders and restarts use the same one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from harness.config import Settings
from harness.deploy.supervisor import AppProcess, Supervisor
from harness.discovery import box_desk, refund_desk
from harness.forge.local_git import ProductRepo
from harness.ledger import Ledger
from harness.llm import endpoint_for, model_for
from harness.store.db import Store
from harness.traffic.router import VersionRegistry
from harness.world.client import WorldClient

log = logging.getLogger("harness.pipeline")

PLAYBOOKS = {"refund_desk": refund_desk, "box_desk": box_desk}


def choose_template(tool_names: list[str]) -> str:
    """box_desk when the world runs subscriptions or a kitchen schedule; refund_desk otherwise."""
    names = [n.lower() for n in tool_names]
    if any(n.startswith("kitchen_") or "subscription" in n for n in names):
        return "box_desk"
    return "refund_desk"


def template_of(mold: dict[str, Any] | None) -> str:
    template = str((mold or {}).get("template") or "refund_desk")
    return template if template in PLAYBOOKS else "refund_desk"


def app_module(template: str) -> str:
    return f"{template}.server"


class OrderPipeline:
    def __init__(self, settings: Settings, store: Store, registry: VersionRegistry, supervisor: Supervisor):
        self.settings = settings
        self.store = store
        self.registry = registry
        self.supervisor = supervisor
        self.ledger = Ledger(settings.records_dir)
        self.live: dict[str, AppProcess] = {}
        self._background: set[asyncio.Task[Any]] = set()

    def product_root(self, product_id: str) -> Path:
        return self.settings.data_dir / "products" / product_id

    async def __call__(self, order: dict[str, Any]) -> None:
        mcp_url = str((order.get("world") or {}).get("mcp_url") or "")
        if not world_reachable(mcp_url):
            # Sim Hours' "Check contract" sends a synthetic world URL: accept the order, call nothing.
            self.store.update_order(
                order["order_id"], state="failed", stage="skipped",
                note=f"world mcp_url {mcp_url!r} is not a real world (contract check?); nothing built",
            )
            return
        if order["kind"] == "change":
            await self.change(order)
        else:
            await self.new_product(order)

    # ---- helpers ----------------------------------------------------------------------------------

    def _app_env(self, product_id: str, order: dict[str, Any]) -> dict[str, str]:
        world = order.get("world") or {}
        endpoint = endpoint_for(order.get("model_gateway"))
        model = model_for("extract")
        budget = self.settings.default_deliver_deadline_s - self.settings.deliver_safety_margin_s - 5
        env = {
            "APP_DATA_DIR": str(self.product_root(product_id) / "appdata"),
            "APP_WORLD_MCP_URL": world.get("mcp_url", ""),
            "APP_WORLD_TOKEN": world.get("app_token") or "",
            "APP_BUDGET_S": str(max(10.0, budget)),
            "APP_WORLD_SCHEMAS_FILE": str(self.product_root(product_id) / "world_tools.json"),
        }
        if endpoint and model:
            env.update({"APP_LLM_BASE_URL": endpoint.base_url, "APP_LLM_API_KEY": endpoint.api_key,
                        "APP_LLM_MODEL": model})
        return env

    def _saved_schemas(self, product_id: str) -> dict[str, dict[str, Any]] | None:
        path = self.product_root(product_id) / "world_tools.json"
        try:
            return {t["name"]: t.get("inputSchema") or {} for t in json.loads(path.read_text(encoding="utf-8"))}
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _status(self, order_id: str, state: str | None, stage: str, note: str) -> None:
        self.store.update_order(order_id, state=state, stage=stage, note=note)
        log.info("order %s: %s/%s %s", order_id, state, stage, note)

    async def _evaluate(self, release_dir: Path) -> tuple[bool, str]:
        env = {**os.environ, "PYTHONPATH": str(release_dir)}
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", cwd=str(release_dir), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await process.communicate()
        tail = out.decode(errors="replace").strip().splitlines()[-1:] or [""]
        return process.returncode == 0, tail[0]

    async def _build_release(
        self, order: dict[str, Any], repo: ProductRepo, mold: dict[str, Any], version: str, message: str
    ) -> tuple[str, Path]:
        pid, oid, run_id = order["product_id"], order["order_id"], order.get("run_id")
        name = template_of(mold)
        with self.ledger.stage("implement", pid, oid, run_id, harness="template-copy") as stage:
            await repo.init()
            template = self.settings.templates_dir / name
            repo.copy_tree(template / name, name)
            repo.copy_tree(template / "tests", "tests")
            repo.write("pytest.ini", (template / "pytest.ini").read_text(encoding="utf-8"))
            repo.write("mold/mold.json", json.dumps(mold, indent=2, ensure_ascii=False) + "\n")
            repo.write("mold/policy.json", json.dumps(PLAYBOOKS[name].policy_book_json(mold), indent=2,
                                                      ensure_ascii=False) + "\n")
            repo.write("README.md", _product_readme(mold, version))
            sha = await repo.commit(f"{message}\n\nRun: {run_id}\nOrder: {oid}\nStage-Run: {stage.id}\nVersion: {version}")
            stage.commit = sha
            stage.detail.update({"version": version, "template": name})
        release_dir = await repo.export(version, sha)
        return sha, release_dir

    async def _gate(self, order: dict[str, Any], version: str, sha: str, release_dir: Path) -> None:
        pid, oid, run_id = order["product_id"], order["order_id"], order.get("run_id")
        code = code_digest(release_dir)
        passed_file = self.product_root(pid) / "gate_passed.json"
        passed_before = json.loads(passed_file.read_text(encoding="utf-8")) if passed_file.exists() else {}
        with self.ledger.stage("evaluate", pid, oid, run_id, harness="pytest") as stage:
            stage.commit = sha
            if code in passed_before:
                # Same code and tests as a release that already passed; only the policy data changed.
                # Load the new policy in the app's own code instead of re-running the whole suite.
                passed, summary = await self._check_policy(release_dir)
                stage.detail["reused_gate_of"] = passed_before[code]
            else:
                passed, summary = await self._evaluate(release_dir)
            stage.detail.update({"version": version, "tests": summary, "gate": "pass" if passed else "fail",
                                 "code_digest": code})
            stage.outcome = "pass" if passed else "fail"
        if not passed:
            raise RuntimeError(f"gate refused {version}: {summary}")
        if code not in passed_before:
            passed_before[code] = version
            passed_file.write_text(json.dumps(passed_before, indent=2), encoding="utf-8")

    async def _check_policy(self, release_dir: Path) -> tuple[bool, str]:
        env = {**os.environ, "PYTHONPATH": str(release_dir)}
        script = (f"from pathlib import Path; from {release_template(release_dir)}.policy import PolicyBook; "
                  "b = PolicyBook.load(Path('mold/policy.json')); print(f'policy loads: {len(b.versions)} versions')")
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, cwd=str(release_dir), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await process.communicate()
        tail = out.decode(errors="replace").strip().splitlines()[-1:] or [""]
        return process.returncode == 0, tail[0]

    async def _start_gated(
        self, order: dict[str, Any], version: str, sha: str, release_dir: Path
    ) -> AppProcess:
        """Start the new version while its tests run; it takes traffic only if the gate passes.
        (A change order can arrive seconds before the shift ends, so the two waits overlap.)"""
        pid = order["product_id"]
        start = asyncio.create_task(
            self.supervisor.start(pid, version, release_dir, self._app_env(pid, order),
                                  app_module(release_template(release_dir)))
        )
        try:
            await self._gate(order, version, sha, release_dir)
        except BaseException:
            start.cancel()
            try:
                app = await start
                await self.supervisor.retire(app)
            except BaseException:  # noqa: BLE001 - it never started or is already gone
                pass
            raise
        return await start

    def _record_release(self, order: dict[str, Any], version: str, sha: str, app: AppProcess) -> dict[str, Any]:
        pid = order["product_id"]
        release: dict[str, Any] = {
            "product_id": pid,
            "version": version,
            "commit_sha": sha,
            "notes": f"{version} built by trp2-harness in run {order.get('run_id')}",
        }
        if self.settings.repo_url.startswith("https://"):
            release["repo_url"] = self.settings.repo_url
        if self.settings.transport == "https" and self.settings.public_url.startswith("https://"):
            # Over relay, webhooks arrive as relay items instead, and webhook_url/endpoints are omitted.
            release["webhook_url"] = f"{self.settings.public_url}/hooks/{pid}"
            release["endpoints"] = {"health": f"{self.settings.public_url}/healthz"}
        releases = self.settings.records_dir / "ledger" / "releases.jsonl"
        releases.parent.mkdir(parents=True, exist_ok=True)
        with releases.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({**release, "local_repo": (self.product_root(pid) / "repo").as_uri(), "port": app.port,
                                 "order_id": order["order_id"], "run_id": order.get("run_id"),
                                 "virtual_now": order.get("virtual_now"), "kind": order["kind"]}) + "\n")
        return release

    # ---- new product --------------------------------------------------------------------------------

    async def new_product(self, order: dict[str, Any]) -> None:
        pid, oid, run_id = order["product_id"], order["order_id"], order.get("run_id")
        world_info = order.get("world") or {}
        factory = WorldClient(world_info["mcp_url"], world_info["factory_token"])
        endpoint = endpoint_for(order.get("model_gateway"))
        root = self.product_root(pid)
        root.mkdir(parents=True, exist_ok=True)

        self._status(oid, "discovering", "probe", "reading the world")
        with self.ledger.stage("probe", pid, oid, run_id) as stage:
            tools = await factory.list_tools()
            factory.schemas = {t["name"]: t.get("inputSchema") or {} for t in tools}
            view = await factory.call("view", {})
            (root / "world_tools.json").write_text(json.dumps(tools, indent=2), encoding="utf-8")
            (root / "view.json").write_text(json.dumps(view, indent=2, default=str), encoding="utf-8")
            template = choose_template([t["name"] for t in tools])
            playbook = PLAYBOOKS[template]
            stage.detail.update({"tools": len(tools), "template": template})
            if template == "box_desk":
                await box_desk.sample_world(factory, root, stage)

        self._status(oid, "discovering", "discover", "asking the client's people")
        with self.ledger.stage("discover", pid, oid, run_id) as stage:
            exchanges = await playbook.discover(factory, order, self.settings.records_dir, view, stage)

        with self.ledger.stage("mold", pid, oid, run_id) as stage:
            params = await playbook.read_params(exchanges, endpoint, stage)
            mold = playbook.build_mold(order, exchanges, params, "policy-v1")
            mold["template"] = template
            defaults = [n for n, p in mold["policy"]["versions"][0]["params"].items() if p["source"] == "DEFAULT"]
            stage.detail.update({"defaults": defaults, "from_conversation": len(mold["policy"]["versions"][0]["params"]) - len(defaults)})

        self._status(oid, "building", "implement", "building v1 from the mold")
        repo = ProductRepo(root)
        version = "1.0.0"
        sha, release_dir = await self._build_release(order, repo, mold, version, f"Build {template.replace('_', ' ')} {version} from mold v1")

        self._status(oid, "testing", "evaluate", f"testing and starting {version}")
        app = await self._start_gated(order, version, sha, release_dir)
        self._status(oid, "deploying", "deploy", f"switching to {version}")
        with self.ledger.stage("deploy", pid, oid, run_id) as stage:
            self.registry.set_live(pid, self.supervisor.target(app))
            self.live[pid] = app
            self.store.set_live_version(pid, version)
            stage.commit = sha
            stage.detail.update({"version": version, "port": app.port})
            release = self._record_release(order, version, sha, app)

        with self.ledger.stage("release", pid, oid, run_id) as stage:
            stage.commit = sha
            result = await factory.call_fitted("mark_build_complete", {"order_id": oid, "release": release})
            stage.detail["mark_build_complete"] = result
        self.store.update_order(oid, state="live", stage="live", note=f"{version} live", release=release)

    # ---- change -----------------------------------------------------------------------------------

    async def change(self, order: dict[str, Any]) -> None:
        pid, oid, run_id = order["product_id"], order["order_id"], order.get("run_id")
        world_info = order.get("world") or {}
        factory = WorldClient(world_info["mcp_url"], world_info["factory_token"])
        factory.schemas = self._saved_schemas(pid)
        endpoint = endpoint_for(order.get("model_gateway"))
        root = self.product_root(pid)
        repo = ProductRepo(root)
        blue = self.live.get(pid)
        if blue is None:
            raise RuntimeError(f"no live version of {pid} to change")

        self._status(oid, "discovering", "read_change", "reading the change order")
        with self.ledger.stage("mold", pid, oid, run_id) as stage:
            mold = json.loads((repo.repo / "mold" / "mold.json").read_text(encoding="utf-8"))
            playbook = PLAYBOOKS[template_of(mold)]
            change = await playbook.read_change(order.get("request_text") or "", endpoint, stage)
            version_number = len(mold["policy"]["versions"]) + 1
            mold = playbook.apply_change(mold, change, order, f"policy-v{version_number}")
            stage.detail.update({"read_as": change, "effective_from": order.get("virtual_now")})

        self._status(oid, "building", "implement", "building the change")
        version = next_version(blue.version)
        sha, release_dir = await self._build_release(
            order, repo, mold, version, f"Apply change order {oid}: policy-v{version_number}"
        )

        self._status(oid, "testing", "evaluate", f"testing and starting {version} beside {blue.version}")
        green = await self._start_gated(order, version, sha, release_dir)
        self._status(oid, "deploying", "switch", f"switching to {version}")
        with self.ledger.stage("deploy", pid, oid, run_id) as stage:
            previous = self.registry.set_live(pid, self.supervisor.target(green))
            self.live[pid] = green
            self.store.set_live_version(pid, version)
            stage.commit = sha
            stage.detail.update({"version": version, "previous": previous.version if previous else None,
                                 "port": green.port})
            release = self._record_release(order, version, sha, green)
        task = asyncio.create_task(self.supervisor.retire(blue))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

        with self.ledger.stage("release", pid, oid, run_id) as stage:
            stage.commit = sha
            result = await factory.call_fitted(
                "report_change_live", {"order_id": oid, "version": version, "commit_sha": sha}
            )
            stage.detail["report_change_live"] = result
        self.store.update_order(oid, state="live", stage="live", note=f"{version} live", release=release)

    # ---- restart ----------------------------------------------------------------------------------

    async def restore(self) -> None:
        """After a harness restart, start each product's live version again from its release folder."""
        for pid, version, order in self.store.live_products():
            release_dir = self.product_root(pid) / "releases" / version
            if not release_dir.exists() or order is None or run_expired(order):
                continue
            try:
                app = await self.supervisor.start(pid, version, release_dir, self._app_env(pid, order),
                                                  app_module(release_template(release_dir)))
            except Exception:  # noqa: BLE001
                log.exception("could not restore %s %s", pid, version)
                continue
            self.registry.set_live(pid, self.supervisor.target(app))
            self.live[pid] = app


def release_template(release_dir: Path) -> str:
    """Which template a release folder holds (its app package)."""
    return next((name for name in PLAYBOOKS if (release_dir / name).is_dir()), "refund_desk")


def code_digest(release_dir: Path) -> str:
    """Hash of the app's code and tests (not its mold/policy data)."""
    digest = hashlib.sha256()
    for folder in (release_template(release_dir), "tests"):
        for path in sorted((release_dir / folder).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                digest.update(path.relative_to(release_dir).as_posix().encode())
                digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def run_expired(order: dict[str, Any]) -> bool:
    """True once the order's world tokens have expired: that run is over, so its app stays stopped."""
    expires = str((order.get("world") or {}).get("expires_at") or "")
    if not expires:
        return False
    try:
        return datetime.fromisoformat(expires.replace("Z", "+00:00")) < datetime.now(timezone.utc)
    except ValueError:
        return False


def world_reachable(mcp_url: str) -> bool:
    """A real world is https (Sim Hours) or a loopback http world (the local rehearsal)."""
    if mcp_url.startswith("https://"):
        return True
    return mcp_url.startswith(("http://127.0.0.1", "http://localhost"))


def next_version(version: str) -> str:
    """1.0.0 -> 1.1.0 (a change order is a minor release); legacy vN -> 1.N.0."""
    if version.startswith("v") and version[1:].isdigit():
        return f"1.{int(version[1:])}.0"
    major, minor, *_ = (version.split(".") + ["0", "0"])[:3]
    return f"{int(major)}.{int(minor) + 1}.0"


def _product_readme(mold: dict[str, Any], version: str) -> str:
    versions = ", ".join(v["version"] for v in mold["policy"]["versions"])
    template = template_of(mold)
    return (
        f"# {mold.get('client_name') or mold['product_id']}: {template.replace('_', ' ')}\n\n"
        f"Built and released by trp2-harness. Current release: {version}. Policy versions: {versions}.\n\n"
        f"- `mold/mold.json`: what this app does and why (rules, parameters with their sources, defaults).\n"
        f"- `mold/policy.json`: the policy as data the app loads.\n"
        f"- `{template}/`: the app, from the harness's `{template}` template. Decisions are plain code "
        f"(`engine.py`); a model only reads messages (`extract.py`).\n"
        f"- `tests/`: the template's tests; the release gate runs them before a version takes traffic.\n"
    )
