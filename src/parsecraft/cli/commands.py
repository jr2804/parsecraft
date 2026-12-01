"""CLI command implementations for ParseCraft."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from parsecraft.backends import coerce_option_value, default_registry
from parsecraft.backends.options import EXTRACT_IMAGES_OPTION
from parsecraft.backends.protocol import GPU_NOT_NEEDED, GPU_REQUIRED, BackendCapabilities
from parsecraft.cache import ConversionCache
from parsecraft.cli import args, config, verbosity
from parsecraft.cli import benchmark as benchmark_module
from parsecraft.cli import inspect as inspect_module
from parsecraft.cli import judges as judges_module
from parsecraft.cli import models as models_module
from parsecraft.cli.convert import (
    _USAGE_EXIT_CODE,
    ConvertError,
    convert_source,
    figure_surface_off,
    render,
    warn_empty_output_notes,
    warn_excluded_backend_notes,
    warn_requested_backend_notes,
    warn_text_encoding_notes,
)
from parsecraft.cli.errors import CliError
from parsecraft.config import ConfigCheckReport, ConfigError
from parsecraft.ir.assets import AssetMode, drop_assets, is_inline, materialize_assets
from parsecraft.ir.models import DocumentResult
from parsecraft.routing import RoutingPreference

# ═══════════════════════════════════════════════════════════════════════════
# Commands are plain top-level functions; registration happens in app.py
# (`app.command()(commands.your_cmd)`). Do NOT add @app.command() decorators
# here and do NOT import `app` from app.py: that creates a circular import
# and makes pyreorder reorder this module into a broken state.
# ═══════════════════════════════════════════════════════════════════════════


def backends(as_json: args.JsonFlag = False) -> None:
    """List registered document backends.

    ``--json`` carries each descriptor plus its derived ``suffixes`` (the
    ``MEDIA_TYPES`` × ``supported_formats`` projection, installed extras only)
    so hosts need not re-derive the join.
    """
    descriptors = default_registry.list_backends()
    for name, error in sorted(default_registry.load_errors.items()):
        typer.echo(f"warning: backend {name!r} failed to load: {error}", err=True)
    if as_json:
        payload = [{**descriptor.model_dump(mode="json"), "suffixes": sorted(default_registry.suffixes_for(descriptor))} for descriptor in descriptors]
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    if not descriptors:
        typer.echo("No backends registered.")
        return
    for descriptor in descriptors:
        caps = descriptor.capabilities
        formats = ",".join(caps.supported_formats) or "-"
        device = _device_label(caps)
        vram = f" vram<={caps.estimated_vram_gb:g}G" if caps.estimated_vram_gb is not None else ""
        typer.echo(f"{descriptor.name:24} {device}{vram:12} {formats}")


def _device_label(capabilities: BackendCapabilities) -> str:
    """The device column: hard-GPU, either, or CPU-only (``gpu_requirement``)."""
    if capabilities.gpu_requirement >= GPU_REQUIRED:
        return "gpu"
    if capabilities.gpu_requirement > GPU_NOT_NEEDED:
        return "cpu/gpu"
    return "cpu"


def config_check(as_json: args.JsonFlag = False, config_file: args.ConfigFileOption = None) -> None:
    """Validate the effective ParseCraft configuration."""
    try:
        engine = config.build_engine([config_file] if config_file is not None else None)
    except ConfigError as exc:
        _emit_config_error(exc, as_json=as_json)
        raise typer.Exit(code=1) from exc
    report = engine.check()
    if report.valid:
        errors = config.routing_settings_errors(engine.load().routing)
        if errors:
            report = ConfigCheckReport(
                valid=False,
                errors=(*report.errors, *errors),
                warnings=report.warnings,
                snapshot=report.snapshot,
            )
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True))
    else:
        for is_error, line in config.check_lines(report):
            typer.echo(line, err=is_error)
    if not report.valid:
        raise typer.Exit(code=1)


def config_show(as_json: args.JsonFlag = False, config_file: args.ConfigFileOption = None) -> None:
    """Show the resolved effective configuration with per-key provenance."""
    try:
        engine = config.build_engine([config_file] if config_file is not None else None)
        entries = config.resolved_entries(engine)
    except ConfigError as exc:
        _emit_config_error(exc, as_json=as_json)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps([entry.model_dump(mode="json") for entry in entries], indent=2, sort_keys=True))
        return
    for line in config.show_lines(entries):
        typer.echo(line)


def _emit_config_error(error: ConfigError, *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return
    typer.echo(f"error: {error}", err=True)


def convert(
    source: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True, help="Source document to convert")],
    *,
    backend: Annotated[
        str | None,
        typer.Option(
            "--backend",
            "-b",
            help=("Prefer this backend for pages where it is eligible; auto routing still serves pages where it is not"),
        ),
    ] = None,
    judge: Annotated[
        str | None,
        typer.Option(
            "--judge",
            help=(
                "Route with a judge provider (`provider/model`, or `provider:model`; the model token is verbatim); mutually exclusive with --backend; "
                "combinable with --classifier; may use the network. Run `parsecraft judges` for the built-in "
                "providers and their model tokens"
            ),
        ),
    ] = None,
    judge_base_url: Annotated[
        str | None,
        typer.Option(
            "--judge-base-url",
            help=(
                "Override the decision-model endpoint base URL (highest precedence; also settable via "
                "PARSECRAFT_JUDGE_BASE_URL or the [providers.<name>] config section)"
            ),
        ),
    ] = None,
    judge_api_key: Annotated[
        str | None,
        typer.Option(
            "--judge-api-key",
            help=(
                "Override the decision-model credential (highest precedence; also settable via "
                "PARSECRAFT_JUDGE_API_KEY or the [providers.<name>] config section); prefer the config file with ${VAR}"
            ),
        ),
    ] = None,
    classifier: Annotated[
        str | None,
        typer.Option("--classifier", help="Fold OCR-need facts from a classifier provider (`provider/model`, or `provider:model`) into the analysis"),
    ] = None,
    auto: Annotated[
        bool,
        typer.Option(
            "--auto/--no-auto",
            help=("Route automatically (default); --no-auto requires --backend, which the planner then prefers"),
        ),
    ] = True,
    preference: Annotated[
        RoutingPreference,
        typer.Option("--preference", help="Ranking axis inside the eligible family: speed, balanced, or quality"),
    ] = RoutingPreference.BALANCED,
    as_json: args.JsonFlag = False,
    max_passes: Annotated[int, typer.Option("--max-passes", min=1, help="Fallback passes per page group")] = 1,
    timeout_s: Annotated[
        float | None,
        typer.Option("--timeout-s", help="Per-request backend deadline in seconds (bounds each attempt, not the whole run)"),
    ] = None,
    no_ocr: Annotated[bool, typer.Option("--no-ocr", help="Forbid OCR harnesses; a parser that OCRs internally stays eligible")] = False,
    use_cache: Annotated[bool, typer.Option("--cache/--no-cache", help="Reuse a content-addressed conversion cache")] = False,
    backend_option: Annotated[
        list[str] | None,
        typer.Option(
            "--backend-option",
            help=("Backend constructor option KEY=VALUE for the --backend backend (repeatable), e.g. --backend mineru --backend-option effort=high"),
        ),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", dir_okay=False, help="Write the result to PATH (UTF-8) instead of stdout; the directory must already exist"),
    ] = None,
    assets_mode: Annotated[
        AssetMode,
        typer.Option(
            "--assets-mode",
            help=(
                "How the document's assets are delivered: 'inline' keeps the payload in the result, "
                "'files' writes it to files (needs --assets-dir), 'none' switches the figure surface off"
            ),
        ),
    ] = AssetMode.INLINE,
    assets_dir: Annotated[
        Path | None,
        typer.Option(
            "--assets-dir",
            help=(
                "Write the document's assets (figures) as files under DIR instead of inlining them; "
                "each document gets its own subdirectory, and the links in the output resolve against "
                "the current directory. Implies '--assets-mode files'"
            ),
        ),
    ] = None,
    config_file: args.ConfigFileOption = None,
    verbose: args.VerboseFlag = False,
) -> None:
    """Convert a document through the auto-mode pipeline."""
    if not auto and backend is None:
        typer.echo("error: --no-auto requires --backend", err=True)
        raise typer.Exit(code=2)
    if backend_option and backend is None:
        typer.echo("error: --backend-option requires --backend (it configures that backend)", err=True)
        raise typer.Exit(code=2)
    # No Typer min=: float has no inclusive bound expressing >0 (min=0 would
    # accept 0); the manual check mirrors --backend-option above.
    if timeout_s is not None and timeout_s <= 0:
        typer.echo("error: --timeout-s must be positive", err=True)
        raise typer.Exit(code=2)
    # --assets-dir says WHERE the files go, so it says WHICH mode: the
    # directory only means something in the 'files' mode.
    mode = AssetMode.FILES if assets_dir is not None else assets_mode
    if mode is AssetMode.FILES and assets_dir is None:
        typer.echo("error: --assets-mode files requires --assets-dir DIR", err=True)
        raise typer.Exit(code=2)
    options: dict[str, dict[str, str | int | float | bool]] = {}
    for raw in backend_option or []:
        key, separator, value = raw.partition("=")
        if not separator or not key:
            typer.echo(f"error: --backend-option expects KEY=VALUE, got {raw!r}", err=True)
            raise typer.Exit(code=2)
        # One coercion for every adapter (pipeline.options): an option value is
        # text from the shell, and adapters validate real types.
        options.setdefault(backend or "", {})[key] = coerce_option_value(value)
    if mode is AssetMode.NONE:
        # The figure surface is OFF, for every backend that honours the
        # shared knob. The caller's own --backend-option wins over this (it
        # is the more specific statement).
        for name in figure_surface_off():
            options.setdefault(name, {}).setdefault(EXTRACT_IMAGES_OPTION, False)
    if output is not None and not output.parent.is_dir():
        # Fail fast as a usage error: never spend minutes converting into a path that cannot be written.
        typer.echo(f"error: output directory does not exist: {output.parent} (create it first)", err=True)
        raise typer.Exit(code=2)
    try:
        # One effective configuration for this run: the judge spec, the judge
        # endpoint, the text-classifier spec and the request timeout all read
        # it, so they cannot disagree with each other (pc-8e6).
        settings = config.build_engine([config_file] if config_file is not None else None).load()
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    try:
        with verbosity.third_party_output(verbose=verbose):
            document = convert_source(
                source,
                backend=backend,
                judge=judge,
                judge_base_url=judge_base_url,
                judge_api_key=judge_api_key,
                classifier=classifier,
                max_passes=max_passes,
                timeout_s=timeout_s,
                allow_ocr=False if no_ocr else None,
                preference=preference,
                use_cache=use_cache,
                backend_options=options or None,
                only_backend=backend if not auto else None,
                settings=settings,
            )
    except ConvertError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    warn_text_encoding_notes(document)
    warn_empty_output_notes(document)
    warn_excluded_backend_notes(document)
    warn_requested_backend_notes(document)
    if mode is AssetMode.NONE:
        # The safety net under the shared knob: a backend that does not
        # honour `extract_images` still cannot leak its pictures into the
        # result, and the figure chunks that linked them go with them.
        document = drop_assets(document)
    elif assets_dir is not None:
        # The figures as FILES: one directory per source document, so two
        # documents never write over each other's assets. The mode is FILES
        # whenever a directory is given (the usage error above rejects the
        # other way round).
        target = assets_dir / source.stem
        try:
            document = materialize_assets(document, target)
        except OSError as exc:
            typer.echo(f"error: cannot write the assets to {target}: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(f"wrote {_written_assets(document)} asset(s) to {target}", err=True)
    rendered = render(document, as_json=as_json)
    if output is None:
        typer.echo(rendered)
        return
    try:
        output.write_text(f"{rendered}\n", encoding="utf-8")  # byte-identical to what typer.echo prints above
    except OSError as exc:
        typer.echo(f"error: cannot write {output}: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _written_assets(document: DocumentResult) -> int:
    """How many of the document's assets now live in a file."""
    return sum(1 for page in document.pages for asset in page.assets if not is_inline(asset.uri))


def inspect(
    source: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True, help="Source document to analyze")],
    *,
    as_json: args.JsonFlag = False,
    max_passes: Annotated[int, typer.Option("--max-passes", min=1, help="Fallback passes per page group")] = 1,
    no_ocr: Annotated[bool, typer.Option("--no-ocr", help="Forbid OCR harnesses; a parser that OCRs internally stays eligible")] = False,
    verbose: args.VerboseFlag = False,
) -> None:
    """Analyze a source and preview the routing decision."""
    try:
        with verbosity.third_party_output(verbose=verbose):
            preview = inspect_module.inspect_source(source, default_registry, max_passes=max_passes, allow_ocr=False if no_ocr else None)
    except CliError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    if as_json:
        typer.echo(json.dumps(inspect_module.preview_payload(preview), indent=2, sort_keys=True))
        return
    for line in inspect_module.render_preview(preview):
        typer.echo(line)


def judges(as_json: args.JsonFlag = False) -> None:
    """List the built-in judge providers and the model tokens they accept."""
    items = judges_module.entries()
    if as_json:
        typer.echo(json.dumps(judges_module.entries_payload(items), indent=2, sort_keys=True))
        return
    for line in judges_module.render_entries(items):
        typer.echo(line)


def models_list(as_json: args.JsonFlag = False) -> None:
    """List registered model assets and local cache state."""
    items = models_module.entries(models_module.available_descriptors(), models_module.manager().inspect_cache())
    if as_json:
        typer.echo(json.dumps(models_module.entries_payload(items), indent=2, sort_keys=True))
        return
    for line in models_module.render_entries(items):
        typer.echo(line)


def models_path(as_json: args.JsonFlag = False) -> None:
    """Print the local model cache location and size."""
    report = models_module.manager().inspect_cache()
    if as_json:
        typer.echo(json.dumps({"location": report.location, "total_bytes": report.total_bytes}, indent=2, sort_keys=True))
        return
    typer.echo(f"{report.location} ({models_module.human_bytes(report.total_bytes)})")


def models_install(
    name: Annotated[str, typer.Argument(help="Backend name or model id to install")],
    *,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Confirm the network download")] = False,
    accept_license: Annotated[bool, typer.Option("--accept-license", help="Accept the model license terms")] = False,
) -> None:
    """Download and verify a pinned model asset (needs `--yes`)."""
    try:
        descriptor = models_module.resolve_asset(name, models_module.available_descriptors())[1]
        paths = models_module.install(descriptor, models_module.manager(), confirmed=yes, accept_license=accept_license)
    except CliError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    for path in paths:
        typer.echo(f"installed {path}")


def models_remove(name: Annotated[str, typer.Argument(help="Backend name or model id to remove")]) -> None:
    """Delete every cached revision of one model."""
    try:
        descriptor = models_module.resolve_asset(name, models_module.available_descriptors())[1]
    except CliError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    removed = models_module.remove(descriptor, models_module.manager())
    if not removed:
        typer.echo(f"{descriptor.model_id} is not cached.")
        return
    for revision in removed:
        typer.echo(f"removed {descriptor.model_id}@{revision}")


def models_clean() -> None:
    """Delete every cached model revision."""
    removed = models_module.clean(models_module.manager())
    typer.echo(f"removed {removed} cached revision(s)")


def cache(
    action: Annotated[
        str | None,
        typer.Argument(help="Optional action: `clear` deletes every cached conversion"),
    ] = None,
    as_json: args.JsonFlag = False,
    *,
    clear: Annotated[bool, typer.Option("--clear", help="Delete every cached conversion")] = False,
) -> None:
    """Inspect or clear the content-addressed conversion cache.

    `cache clear` (positional) is an ergonomic alias for `cache --clear`.
    """
    store = ConversionCache()
    if action is not None and action != "clear":
        typer.echo(f"error: unknown cache action {action!r}: only `clear` is supported", err=True)
        raise typer.Exit(code=_USAGE_EXIT_CODE)
    if action == "clear" or clear:
        removed = store.clear()
        typer.echo(f"removed {removed} conversion cache entries from {store.root}")
        return
    entries = store.entries()
    if as_json:
        payload = {
            "location": str(store.root),
            "entries": len(entries),
            "total_bytes": store.total_bytes(),
            "keys": [entry.key for entry in entries],
        }
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    typer.echo(f"location: {store.root}")
    typer.echo(f"entries: {len(entries)}")
    typer.echo(f"size: {store.total_bytes()} bytes")


def benchmark(
    paths: Annotated[list[Path], typer.Argument(exists=True, dir_okay=False, readable=True, help="Local documents to benchmark")],
    *,
    as_json: args.JsonFlag = False,
    markdown: Annotated[bool, typer.Option("--markdown", help="Force the Markdown report (the default)")] = False,
    output: Annotated[Path | None, typer.Option("--output", "-o", file_okay=False, help="Directory for benchmark.json and benchmark.md")] = None,
    max_passes: Annotated[int, typer.Option("--max-passes", min=1, help="Fallback passes per page group")] = 1,
    timeout_s: Annotated[
        float | None,
        typer.Option("--timeout-s", help="Per-request backend deadline in seconds (bounds each attempt, not the whole run)"),
    ] = None,
    no_ocr: Annotated[bool, typer.Option("--no-ocr", help="Forbid OCR harnesses; a parser that OCRs internally stays eligible")] = False,
    config_file: args.ConfigFileOption = None,
    verbose: args.VerboseFlag = False,
) -> None:
    """Benchmark eligible backends over local documents (offline)."""
    if as_json and markdown:
        typer.echo("error: --json and --markdown are mutually exclusive", err=True)
        raise typer.Exit(code=2)
    # Same positive-only rule as convert: float has no inclusive bound expressing >0.
    if timeout_s is not None and timeout_s <= 0:
        typer.echo("error: --timeout-s must be positive", err=True)
        raise typer.Exit(code=2)
    try:
        # The same effective configuration `convert` reads (pc-8e6): the
        # harness bounds the same `backend.convert` calls, so the deadline
        # comes from the same layer set.
        settings = config.build_engine([config_file] if config_file is not None else None).load()
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    try:
        with verbosity.third_party_output(verbose=verbose), config.config_scope(settings):
            report = benchmark_module.benchmark_report(paths, max_passes=max_passes, allow_ocr=False if no_ocr else None, timeout_s=timeout_s)
            written = benchmark_module.write_reports(report, output) if output is not None else []
    except CliError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    for path in written:
        typer.echo(f"wrote {path}", err=True)
    typer.echo(benchmark_module.render(report, as_json=as_json))
