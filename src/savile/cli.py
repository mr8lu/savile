import json
import os
import sys
from pathlib import Path

import anyio
import typer

from savile.core import daemon as daemon_core
from savile.core import harness as harness_core
from savile.core import identity as identity_core
from savile.core import protocol, registry
from savile.mcp import server as mcp_server
from savile.sync import manager

app = typer.Typer(
    help="SAVILE: Single Source of Truth Engine for Agent Prompts & Skills",
    no_args_is_help=False,
)
harness_app = typer.Typer(
    help="Manage skills, subagents, commands, and plugins across agent harnesses."
)
daemon_app = typer.Typer(
    help="Manage the background macOS LaunchAgent daemon for automatic vault sync."
)
app.add_typer(harness_app, name="harness")
app.add_typer(daemon_app, name="daemon")


def print_error(message: str, help_text: str | None = None):
    """Prints a structured error message to stdout per AXI Standard 6."""
    typer.echo(f"error: {message}")
    if help_text:
        typer.echo(f"help: {help_text}")


def run_setup(vault_path: Path, method_path: str | None = None):
    """Run the setup for pre-requisites like the Method core framework."""
    method_link = vault_path / ".method-core"
    if method_link.exists() or method_link.is_symlink():
        typer.echo("✅ Method core link already exists.")
        return

    if method_path is None:
        if sys.stdin.isatty():
            typer.echo("\n--- SAVILE Pre-requisites Setup ---")
            typer.echo("SAVILE's built-in personas rely on the Method framework.")
            typer.echo(
                "Method core not linked. You need a local Method installation (created via framework installation)."
            )
            method_path = typer.prompt(
                "Enter the absolute or relative path to your Method project directory (or leave blank to skip)",
                default="",
            )
        else:
            typer.echo(
                "info: Skipping interactive setup (non-interactive environment)."
            )
            typer.echo(
                "help: To link the Method core, run `savile setup --method-path <path>`"
            )
            return

    if not method_path:
        typer.echo("Skipping setup. You can run 'savile setup' later to configure it.")
        return

    method_dir = Path(method_path).expanduser().resolve()
    core_path = method_dir / ".method-core"

    if not core_path.exists():
        print_error(
            f"Method core not found in {method_dir}",
            "Please ensure you run framework installation in that directory to initialize.",
        )
        return

    try:
        os.symlink(core_path, method_link)
        typer.echo(f"✅ Successfully linked Method core to {core_path}")
    except OSError as e:
        print_error(f"Failed to create symlink: {e}")


@app.command()
def setup(
    method_path: str = typer.Option(
        None,
        "--method-path",
        help="Absolute or relative path to your Method project directory",
    ),
):
    """Configure pre-requisites for the logic vault."""
    vault_path = Path(os.getcwd())
    run_setup(vault_path, method_path=method_path)


@app.command(name="bootstrap")
def bootstrap(
    source: str = typer.Option(None, help="Git URI to logic vault"),
    method_path: str = typer.Option(
        None,
        "--method-path",
        help="Absolute or relative path to your Method project directory",
    ),
):
    """Initialize a new local logic vault or clone from a remote SSoT."""
    vault_path = Path(os.getcwd())
    if source:
        typer.echo(f"Bootstrapping logic vault from {source}...")
        try:
            manager.init_remote(vault_path, source)
            typer.echo("Remote vault cloned successfully.")
        except (OSError, RuntimeError, ValueError) as e:
            print_error(str(e), "Verify the source Git URL or network connection")
            raise typer.Exit(code=1)
    else:
        typer.echo("Bootstrapping new local logic vault...")
        try:
            registry.scaffold_local_vault(vault_path)
            manager.init_local(vault_path)
            typer.echo("Local vault scaffolded and initialized successfully.")
        except (OSError, RuntimeError, ValueError) as e:
            print_error(str(e))
            raise typer.Exit(code=1)

    run_setup(vault_path, method_path=method_path)


# Alias init to bootstrap for backwards compatibility
@app.command(name="init", hidden=True)
def init_alias(
    source: str = typer.Option(None, help="Git URI to logic vault"),
    method_path: str = typer.Option(
        None, "--method-path", help="Path to Method project"
    ),
):
    bootstrap(source, method_path)


@app.command(name="import")
def import_cmd(
    source: str = typer.Argument(..., help="Git URI to logic module repository"),
    alias: str = typer.Option(
        None, "--alias", "-a", help="Alias for the logic module filename"
    ),
):
    """Import logic modules/skills from outside sources into the local vault."""
    vault_path = Path(os.getcwd())
    typer.echo(f"Importing logic modules from {source}...")
    try:
        modules = protocol.add_remote_module(vault_path, source, alias)
        if not modules:
            print_error(
                "No valid modules found in the source repository.",
                "Ensure the repository has valid logic modules",
            )
            raise typer.Exit(code=1)

        for m in modules:
            typer.echo(f"✅ Imported module: {m}")
        typer.echo("Successfully imported all logic modules.")
    except (OSError, RuntimeError, ValueError) as e:
        print_error(str(e))
        raise typer.Exit(code=1)


# Alias add to import
@app.command(name="add", hidden=True)
def add_alias(source: str, alias: str | None = None):
    import_cmd(source, alias)


@app.command(name="import-system")
def import_system_cmd(
    name: str = typer.Argument(
        ..., help="Name of the system skill or agent to import (e.g. 'sprint-status')"
    ),
    alias: str = typer.Option(
        None,
        "--alias",
        "-a",
        help="Alias to rename the imported persona/framework file",
    ),
    source_dir: Path = typer.Option(
        None,
        "--dir",
        "-d",
        help="Custom local system directory to look for the skill/agent instead of default ~/.gemini or ~/.agents",
    ),
):
    """Import a custom skill/agent from the system-wide ~/.gemini or ~/.agents directory into the local vault."""
    vault_path = Path(os.getcwd())
    typer.echo(f"Importing system module '{name}' into local vault...")
    try:
        p_file, f_file = registry.import_from_system(
            vault_path, name, alias, source_dir
        )
        typer.echo(f"✅ Imported persona -> {p_file}")
        typer.echo(f"✅ Imported framework -> {f_file}")
        typer.echo("Successfully imported system module.")
    except (OSError, RuntimeError, ValueError) as e:
        print_error(str(e))
        raise typer.Exit(code=1)


@app.command()
def create(
    name: str = typer.Argument(
        ..., help="Functional name of the agent/persona (e.g., ux-designer)"
    ),
    description: str = typer.Option(
        "A new functional persona", "--desc", help="Brief description of the role"
    ),
):
    """Create a new persona/function using strict de-anthropomorphized naming conventions."""
    vault_path = Path(os.getcwd())
    try:
        p_file, f_file = registry.create_persona(vault_path, name, description)
        typer.echo(f"✅ Created persona: {p_file}")
        typer.echo(f"✅ Created framework: {f_file}")
    except ValueError as e:
        print_error(str(e))
        raise typer.Exit(code=1)


@app.command()
def update(
    name: str = typer.Argument(..., help="Name of the existing persona to update"),
):
    """Update an existing persona/function/skill (refreshes metadata)."""
    vault_path = Path(os.getcwd())
    personas_root = (vault_path / "personas").resolve()
    p_file = (personas_root / f"{name}.md").resolve()

    if not p_file.is_relative_to(personas_root):
        print_error(
            f"Invalid persona name '{name}': Path traversal sequences are not allowed."
        )
        raise typer.Exit(code=1)

    if not p_file.exists():
        print_error(
            f"Persona '{name}' not found.", f"Run `savile create {name}` to create it."
        )
        raise typer.Exit(code=1)

    # Touch the file to update modification time (simulating a refresh/update)
    p_file.touch()
    typer.echo(f"✅ Refreshed metadata for persona: {name}")


@app.command()
def export(
    out: Path = typer.Option(
        Path("dist/skills"), "--out", "-o", help="Output directory for Vercel Skills"
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Overwrite existing output directory"
    ),
):
    """Compile and export logic into portable Vercel Labs SKILL.md format artifacts."""
    vault_path = Path(os.getcwd())
    try:
        exported_files = registry.export_skills(vault_path, out, force)
        for skill_file in exported_files:
            typer.echo(f"  Exported skill -> {skill_file}")
        typer.echo(
            f"\n✅ Successfully exported {len(exported_files)} Vercel-compatible skills to {out}/"
        )
    except ValueError as e:
        print_error(str(e))
        raise typer.Exit(code=1)


@app.command()
def serve(
    vault: Path | None = typer.Option(
        None, "--vault", "-v", help="Path to the logic vault"
    ),
    sse: bool = typer.Option(
        False, "--sse", help="Run the server over HTTP SSE instead of stdio"
    ),
    port: int = typer.Option(
        8000, "--port", "-p", help="Port to run the SSE server on (if --sse is used)"
    ),
):
    """Start the local MCP server to dynamically supply skills to IDEs."""
    resolved_vault = vault if vault is not None else Path(os.getcwd())
    if sse:
        typer.echo(
            f"Starting MCP server over SSE at http://127.0.0.1:{port}/sse", err=True
        )
        anyio.run(mcp_server.run_sse_server, resolved_vault, port)
    else:
        anyio.run(mcp_server.run_stdio_server, resolved_vault)


@app.command()
def evaluate():
    """Run the Crucible evaluation loop against logic changes."""
    vault_path = Path(os.getcwd())
    typer.echo("Evaluating logic changes using The Crucible...")
    from savile.evals import crucible as crucible_runner

    success = crucible_runner.run_evaluations(vault_path)
    if not success:
        print_error(
            "Crucible evaluations failed. Commit rejected.",
            "Verify that all evaluations are defined correctly.",
        )
        raise typer.Exit(code=1)

    typer.echo("All logical assertions passed.")


@app.command()
def install_hook():
    """Install the pre-push Git hook to enforce evaluate before push."""
    vault_path = Path(os.getcwd())
    if not (vault_path / ".git").exists():
        print_error(
            "Current directory is not a Git repository. Cannot install hook.",
            "Initialize Git using `git init` or initialize the vault using `savile bootstrap` first.",
        )
        raise typer.Exit(code=1)

    try:
        manager.install_pre_push_hook(vault_path)
        typer.echo("Pre-push hook installed successfully.")
    except (OSError, RuntimeError, ValueError) as e:
        print_error(str(e))
        raise typer.Exit(code=1)


@app.command()
def sync():
    """Sync the local logic vault with the remote repository."""
    vault_path = Path(os.getcwd())
    typer.echo("Syncing logic vault...")
    try:
        res = manager.sync_vault(vault_path)
        if res:
            typer.echo(res)
        typer.echo("Sync complete.")
    except (OSError, RuntimeError, ValueError) as e:
        print_error(str(e))


@app.command()
def audit(
    vault: Path | None = typer.Option(
        None, "--vault", "-v", help="Path to the logic vault"
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON output"
    ),
):
    """Audit all personas, frameworks, skills, agents, and commands for human identity violations."""
    vault_path = vault.resolve() if vault else Path(os.getcwd())
    violations = identity_core.audit_vault_identities(vault_path)
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "clean": len(violations) == 0,
                    "violation_count": len(violations),
                    "violations": [v.to_dict() for v in violations],
                },
                indent=2,
            )
        )
    elif not violations:
        typer.echo("identity-audit: PASS (0 human-identity violations found)")
    else:
        print_error(f"Found {len(violations)} human-identity violation(s):")
        for v in violations:
            typer.echo(f"  {v.path}:{v.line} [{v.rule}] {v.snippet}")

    if violations:
        raise typer.Exit(code=1)


@harness_app.command("status")
def harness_status_cmd(
    vault: Path | None = typer.Option(None, "--vault", "-v", help="Path to the logic vault"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output"),
):
    """Show drift, versions, and plugin status across all configured harnesses."""
    vault_path = vault.resolve() if vault else Path(os.getcwd())
    status = harness_core.get_harness_status(vault_path)
    if json_output:
        typer.echo(json.dumps(status, indent=2))
        return

    typer.echo(f"vault: {status['vault']}")
    typer.echo(f"skills: {len(status['skills'])} tracked | {len(status['untracked_local_skills'])} untracked local | {status['upstream_locked_count']} upstream locked")
    for name, info in sorted(status["skills"].items()):
        targets_str = ", ".join(f"{k}={v}" for k, v in sorted(info["targets"].items()))
        typer.echo(f"  {name} v{info['version']} [{info['vault_sha256']}] ({targets_str})")

    if status["untracked_local_skills"]:
        typer.echo("\nuntracked local skills:")
        for name, harnesses in sorted(status["untracked_local_skills"].items()):
            typer.echo(f"  {name} ({', '.join(harnesses)})")

    if status["agents"]:
        typer.echo(f"\nagents: {len(status['agents'])}")
        for key, info in sorted(status["agents"].items()):
            typer.echo(f"  {key} v{info['version']} [{info['status']}]")

    if status["commands"]:
        typer.echo(f"\ncommands: {len(status['commands'])}")
        for key, info in sorted(status["commands"].items()):
            typer.echo(f"  {key} v{info['version']} [{info['status']}]")


@harness_app.command("capture")
def harness_capture_cmd(
    vault: Path | None = typer.Option(None, "--vault", "-v", help="Path to the logic vault"),
    item: list[str] | None = typer.Option(None, "--item", "-i", help="Specific item name(s) to capture"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview capture without writing"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output"),
):
    """Capture new or updated skills, subagents, and commands from live harnesses into the vault."""
    vault_path = vault.resolve() if vault else Path(os.getcwd())
    res = harness_core.capture_from_harnesses(vault_path, items=item, dry_run=dry_run)
    if json_output:
        typer.echo(json.dumps(res, indent=2))
    else:
        typer.echo(
            f"captured: {len(res['captured'])} | unchanged: {res['skipped_count']} | rejected: {len(res['rejected'])}"
        )
        for c in res["captured"]:
            typer.echo(f"  + [{c['type']}] {c['name']} v{c['version']} ({c['action']})")
        for r in res["rejected"]:
            print_error(f"Rejected [{r['type']}] {r['name']}: {r['reason']}")
    if res["rejected"]:
        raise typer.Exit(code=1)


@harness_app.command("deploy")
def harness_deploy_cmd(
    vault: Path | None = typer.Option(None, "--vault", "-v", help="Path to the logic vault"),
    item: list[str] | None = typer.Option(None, "--item", "-i", help="Specific item name(s) to deploy"),
    symlink: bool = typer.Option(False, "--symlink", help="Symlink into live harnesses instead of copying"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview deployment without writing"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output"),
):
    """Deploy vault skills, subagents, and commands into live harness directories."""
    vault_path = vault.resolve() if vault else Path(os.getcwd())
    res = harness_core.deploy_to_harnesses(
        vault_path, items=item, symlink=symlink, dry_run=dry_run
    )
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    typer.echo(f"deployed: {len(res['deployed'])} | unchanged: {res['unchanged_count']}")
    for d in res["deployed"]:
        typer.echo(f"  -> [{d['type']}] {d['name']} -> {d['target']} ({d['mode']})")


@harness_app.command("hydrate")
def harness_hydrate_cmd(
    vault: Path | None = typer.Option(None, "--vault", "-v", help="Path to the logic vault"),
    with_upstream: bool = typer.Option(
        False, "--with-upstream", help="Also install upstream skill packs via npx skills add"
    ),
    symlink: bool = typer.Option(False, "--symlink", help="Symlink vault items instead of copying"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview actions without mutating"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output"),
):
    """Bootstrap a new or migrated machine from the SAVILE vault (deploy + git skills + plugins)."""
    vault_path = vault.resolve() if vault else Path(os.getcwd())
    res = harness_core.hydrate_workspace(
        vault_path, with_upstream=with_upstream, symlink=symlink, dry_run=dry_run
    )
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    typer.echo(
        f"hydrated: deployed={len(res['deploy']['deployed'])}, "
        f"unchanged={res['deploy']['unchanged_count']}, "
        f"git_skills={len(res['git_skills'])}, "
        f"opencode_plugins_added={len(res['opencode_plugins_added'])}, "
        f"upstream_packs={len(res['upstream_skill_packs'])}"
    )


@harness_app.command("bump")
def harness_bump_cmd(
    name: str = typer.Argument(..., help="Managed item key (e.g. 'architect' or 'opencode/comment-sicko')"),
    part: str = typer.Option("patch", "--part", "-p", help="patch | minor | major"),
    vault: Path | None = typer.Option(None, "--vault", "-v", help="Path to the logic vault"),
):
    """Bump semantic version of a tracked skill, agent, or command."""
    vault_path = vault.resolve() if vault else Path(os.getcwd())
    try:
        res = harness_core.bump_item_version(vault_path, name, part=part)
        typer.echo(f"{res['section']}/{res['name']}: {res['old_version']} -> {res['new_version']}")
    except ValueError as e:
        print_error(str(e))
        raise typer.Exit(code=1)


@daemon_app.command("install")
def daemon_install_cmd(
    vault: Path | None = typer.Option(None, "--vault", "-v", help="Path to the logic vault"),
    interval: int = typer.Option(900, "--interval", help="Sync interval in seconds (default 900)"),
    no_capture: bool = typer.Option(False, "--no-capture", help="Disable auto-capture of local edits"),
    no_push: bool = typer.Option(False, "--no-push", help="Disable automatic git commit/push"),
    no_load: bool = typer.Option(False, "--no-load", help="Write plist without calling launchctl bootstrap"),
):
    """Install and start the background macOS LaunchAgent for automatic vault sync."""
    vault_path = vault.resolve() if vault else Path(os.getcwd())
    try:
        plist_path = daemon_core.install_launch_agent(
            vault_path=vault_path,
            interval_seconds=interval,
            auto_capture=not no_capture,
            auto_push=not no_push,
            load=not no_load,
        )
        typer.echo(f"LaunchAgent installed: {plist_path}")
    except (OSError, RuntimeError) as e:
        print_error(str(e))
        raise typer.Exit(code=1)


@daemon_app.command("uninstall")
def daemon_uninstall_cmd():
    """Stop and remove the background macOS LaunchAgent."""
    removed = daemon_core.uninstall_launch_agent()
    if removed:
        typer.echo("LaunchAgent uninstalled.")
    else:
        typer.echo("LaunchAgent was not installed.")


@daemon_app.command("status")
def daemon_status_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output"),
):
    """Inspect background LaunchAgent health and last sync heartbeat."""
    status = daemon_core.get_daemon_status()
    if json_output:
        typer.echo(json.dumps(status, indent=2))
        return
    typer.echo(f"label: {status['label']}")
    typer.echo(f"installed: {status['installed']} | loaded: {status['loaded']}")
    typer.echo(f"plist: {status['plist_path']}")
    typer.echo(f"log: {status['log_path']}")
    if status["last_run"]:
        lr = status["last_run"]
        typer.echo(f"last_run: {lr.get('timestamp')} status={lr.get('status')} git={lr.get('git')}")


@daemon_app.command("run-once")
def daemon_run_once_cmd(
    vault: Path | None = typer.Option(None, "--vault", "-v", help="Path to the logic vault"),
    no_capture: bool = typer.Option(False, "--no-capture", help="Skip capturing local edits"),
    no_push: bool = typer.Option(False, "--no-push", help="Skip committing/pushing changes"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output"),
):
    """Run one background sync cycle immediately (capture -> audit -> pull -> deploy -> push)."""
    vault_path = vault.resolve() if vault else Path(os.getcwd())
    res = daemon_core.run_daemon_cycle(
        vault_path=vault_path,
        auto_capture=not no_capture,
        auto_push=not no_push,
    )
    if json_output:
        typer.echo(json.dumps(res, indent=2))
    else:
        typer.echo(f"daemon-cycle: status={res['status']} git={res['git']}")
    if res["status"] != "ok":
        raise typer.Exit(code=1)


def show_home_view():
    """Renders the Content-First AXI Home View on standard output."""
    vault_path = Path(os.getcwd())

    # Identify the tool
    typer.echo("bin: savile")
    typer.echo("description: Single Source of Truth Engine for Agent Prompts & Skills")
    typer.echo()

    # Check if this is a valid local vault
    is_vault = (
        (vault_path / "personas").exists()
        or (vault_path / "frameworks").exists()
        or (vault_path / "evals").exists()
    )

    if not is_vault:
        typer.echo("vault: 0 logic vaults found in this directory")
        typer.echo()
        typer.echo("help[1]:")
        typer.echo(
            "  Run `savile bootstrap` to initialize a local logic vault or pull from remote"
        )
        return

    # List Personas
    personas_path = vault_path / "personas"
    personas = []
    if personas_path.exists():
        personas = [
            p.stem
            for p in personas_path.iterdir()
            if p.is_file() and p.suffix == ".md" and p.name != ".gitkeep"
        ]

    if personas:
        typer.echo(f"personas[{len(personas)}]{{name}}:")
        for p in sorted(personas):
            typer.echo(f"  {p}")
    else:
        typer.echo("personas: 0 personas found in this repository")
    typer.echo()

    # List Frameworks
    frameworks_path = vault_path / "frameworks"
    frameworks = []
    if frameworks_path.exists():
        frameworks = [
            f.stem
            for f in frameworks_path.iterdir()
            if f.is_file() and f.suffix == ".md" and f.name != ".gitkeep"
        ]

    if frameworks:
        typer.echo(f"frameworks[{len(frameworks)}]{{name}}:")
        for f in sorted(frameworks):
            typer.echo(f"  {f}")
    else:
        typer.echo("frameworks: 0 frameworks found in this repository")
    typer.echo()

    # List Evaluations
    evals_path = vault_path / "evals"
    evals = []
    if evals_path.exists():
        evals = [
            e.stem
            for e in evals_path.iterdir()
            if e.is_file() and e.suffix in [".yaml", ".yml"] and e.name != ".gitkeep"
        ]

    if evals:
        typer.echo(f"evals[{len(evals)}]{{name}}:")
        for e in sorted(evals):
            typer.echo(f"  {e}")
    else:
        typer.echo("evals: 0 evaluations found in this repository")
    typer.echo()

    # Contextual disclosures
    typer.echo("help[4]:")
    typer.echo("  Run `savile create <name>` to scaffold a new persona")
    typer.echo("  Run `savile export` to compile Vercel-compatible SKILL.md files")
    typer.echo("  Run `savile serve` to start the local MCP server")
    typer.echo("  Run `savile evaluate` to run Crucible evaluations")


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: bool = typer.Option(
        False, "--version", "-V", help="Show version and exit"
    ),
):
    """SAVILE: Single Source of Truth Engine for Agent Prompts & Skills"""
    if version:
        typer.echo("savile 1.5.0")
        raise typer.Exit()

    if ctx.invoked_subcommand is None:
        show_home_view()


if __name__ == "__main__":
    app()
