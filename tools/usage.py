"""Local usage reporting and optional efficiency tooling."""
import argparse
import subprocess
import sys


def main(argv):
    parser = argparse.ArgumentParser(prog='agent-kit usage', description=__doc__, allow_abbrev=False)
    parser.add_argument('command', choices=('report', 'context-audit', 'quota', 'weekly'))
    if not argv or argv[0] not in ('report', 'context-audit', 'quota', 'weekly'):
        parser.parse_args(argv)
        return 2
    command, *args = argv
    if command == 'report':
        from tools.usage_report import main as run
    elif command == 'context-audit':
        from tools.context_audit import main as run
    elif command == 'weekly':
        from tools.weekly_usage import main as run
    else:
        quota = argparse.ArgumentParser(prog='agent-kit usage quota', allow_abbrev=False)
        quota.add_argument('command', choices=('record', 'uninstall'))
        if args[:1] == ['uninstall']:
            from tools.setup_efficiency import uninstall as run
        elif args[:1] == ['record']:
            from tools.quota_log import main as run
        else:
            quota.parse_args(args)
            return 2
        args = args[1:]
    try:
        return run(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'agent-kit usage {command}: {error}', file=sys.stderr)
        return 2
