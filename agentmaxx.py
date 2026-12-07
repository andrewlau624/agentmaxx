#!/usr/bin/env python3

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from providers import PROVIDERS


ROOT = Path(__file__).resolve().parent


def detect_providers():
    return [
        provider
        for provider in PROVIDERS.values()
        if provider.is_installed()
    ]


def _resolve_providers(provider_name: str | None) -> list:
    if provider_name:
        return [PROVIDERS[provider_name]]
    return detect_providers()


def install_global(provider_name: str | None) -> None:
    """Install the contract and tools into every detected provider's global config."""
    providers = _resolve_providers(provider_name)

    if not providers:
        print("No supported agent providers detected.")
        return

    for provider_type in providers:
        print(f"Installing agent maxx globally for {provider_type.name}")

        provider_type(source_root=ROOT).install_global()

    if provider_name is None:
        skipped = sorted(
            p.name for p in PROVIDERS.values() if p not in providers
        )
        if skipped:
            print(f"skipped (not detected): {', '.join(skipped)}")

    print("agent maxx global installation complete.")


def init(provider_name: str | None) -> None:
    """Inject the output-contract template into the current repo's rules file."""
    providers = _resolve_providers(provider_name)

    if not providers:
        print("No supported agent providers detected.")
        return

    repo_root = Path.cwd()

    for provider_type in providers:
        if not provider_type.supports_local_rules:
            print(
                f"skip  {provider_type.name}: no per-repo personal rules file; "
                "global install covers every repo"
            )
            continue

        print(f"Initializing agent maxx for {provider_type.name} in {repo_root}")

        provider_type(source_root=ROOT).install_repo(repo_root)

    print("agent maxx repo initialization complete.")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="agentmaxx",
        description="Agent productivity tools and workflows.",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
    )

    install_parser = subparsers.add_parser(
        "install",
        help="Install agent maxx contract/tools into detected providers' global config.",
    )

    install_parser.add_argument(
        "--provider",
        choices=sorted(PROVIDERS),
        help="Install for a specific provider.",
    )

    init_parser = subparsers.add_parser(
        "init",
        help="Add the agent maxx output contract to the current repo.",
    )

    init_parser.add_argument(
        "--provider",
        choices=sorted(PROVIDERS),
        help="Initialize a specific provider.",
    )

    subparsers.add_parser(
        "doctor",
        help="Show where your Claude Code tokens go and what to change. Extra args pass through to evals/doctor.py.",
    )

    # `doctor` forwards everything after it (argparse can't express "the rest
    # is opaque" after a subcommand), so split before parsing.
    argv, passthrough = sys.argv[1:], []
    if argv[:1] == ["doctor"]:
        argv, passthrough = ["doctor"], argv[1:]
    args = parser.parse_args(argv)

    if args.command == "install":
        install_global(args.provider)
    elif args.command == "init":
        init(args.provider)
    elif args.command == "doctor":
        import runpy

        sys.argv = [sys.argv[0], *passthrough]
        runpy.run_path(str(ROOT / "evals" / "doctor.py"), run_name="__main__")


if __name__ == "__main__":
    main()