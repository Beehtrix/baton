"""Single Python entry for systemd, manual invocations and chained passes."""
import argparse
from pathlib import Path
import sys

from . import session
from .config import ConfigError, check_app_key, default_config_path, load
from .initialization import prepare


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=default_config_path())
    parser.add_argument('--validate', action='store_true')
    parser.add_argument('--preflight', action='store_true', help='Check local dependencies without starting tasks')
    parser.add_argument('--chain', type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument('--serve-child', action='store_true', help=argparse.SUPPRESS)   # `serve`'s tick
    parser.add_argument('--issue', default='', metavar='N', help=argparse.SUPPRESS)   # serve child assignment
    parser.add_argument('--no-new-issue', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--resume-rank', metavar='R', help=argparse.SUPPRESS)   # serve child's resume bar
    parser.add_argument('--repo', default='', metavar='OWNER/NAME',
                        help='The repository a command is for; needed when several are configured')
    parser.add_argument('command', nargs='*', help='serve | ISSUE | pr N | review N | verify-queue')
    args = parser.parse_args(argv)
    serving = args.command[:1] == ['serve']
    if serving and (len(args.command) > 1 or args.repo or args.serve_child):
        print('usage: python -m baton serve (no --repo, no further arguments)', file=sys.stderr)
        return 2
    if args.serve_child and (not args.repo or args.command):
        print('usage: python -m baton --repo OWNER/NAME --serve-child (no command)', file=sys.stderr)
        return 2
    if (args.issue or args.no_new_issue) and not args.serve_child:
        print('usage: --issue N and --no-new-issue only with --serve-child', file=sys.stderr)
        return 2
    if args.issue and args.no_new_issue:
        print('usage: --issue N and --no-new-issue cannot be combined', file=sys.stderr)
        return 2
    if args.issue and not args.issue.isdecimal():
        print('usage: --issue N needs an issue number', file=sys.stderr)
        return 2
    if args.resume_rank is not None and (not args.serve_child or args.resume_rank not in ('0', '1', '2', '3', '4')):
        print('usage: --resume-rank 0-4 only with --serve-child', file=sys.stderr)
        return 2
    try:
        config = load(args.config)
        if args.validate:
            check_app_key(config)
        if args.chain < 0 or args.chain > config.scheduling.chain_max:
            raise ConfigError('chain count outside configured bounds')
        if args.repo:
            config.repo(args.repo)
        elif args.command and not serving and len(config.repos) > 1:
            raise ConfigError('repos: several repositories are configured; pass --repo OWNER/NAME')
    except ConfigError as error:
        print(f'Invalid configuration: {error}', file=sys.stderr)
        return 2
    if args.validate:
        print('Configuration valid')
        return 0
    if args.preflight:
        import subprocess
        invocation = session.create(config, repo=config.repos[0])
        from . import maintenance
        state = config.paths.state
        locked = maintenance.repositories(state)   # a held lock has a file
        nights = maintenance.nightly_repositories(state)
        if locked or nights:
            with maintenance.admission(state):
                busy = any([*(maintenance.held(maintenance.repository_lock(state, name)) for name in locked),
                            *(maintenance.held(maintenance.nightly_lock(state, name)) for name in nights)])
            if busy:
                print('Pipeline is busy', file=sys.stderr)
                return 75
        from . import agents
        enabled = (*config.quota.vendor_pool, *config.quota.vendor_extra)
        for command in [['gh', 'auth', 'status'],
                        *(list(check) for v in enabled for check in agents.ADAPTERS[v].PREFLIGHT_CHECKS)]:
            try:
                done = subprocess.run(command, env=invocation.tools, capture_output=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                print(f'Preflight failed: {command[0]}', file=sys.stderr)
                return 1
            if done.returncode:
                print(f'Preflight failed: {command[0]}', file=sys.stderr)
                return 1
        print('Preflight passed: configuration, locks, GitHub authentication and agent executables')
        return 0
    if args.command[:1] == ['verify-queue']:
        if len(args.command) > 1 or args.chain:
            print('usage: python -m baton [--repo OWNER/NAME] verify-queue', file=sys.stderr)
            return 2
        from . import needs_verify
        repo = config.repo(args.repo) if args.repo else config.repos[0]
        session.bind(session.create(config, repo=repo))
        return needs_verify.list_command(repo)
    from . import migrate
    from .tick import Tick, Stop, run
    if legacy := migrate.pending(config):
        print(f'Single-repository state found ({legacy}); run python -m baton.migrate OWNER/NAME first', file=sys.stderr)
        return 2
    if not args.serve_child:
        from . import vendor_rename
        if refusals := vendor_rename.refused(config):
            print(*refusals, sep='\n', file=sys.stderr)
            return 2
        vendor_rename.drop(config)
    if serving:
        from . import serve
        # The listing's gh calls resolve a session; with several repositories none could be chosen
        # and every listing failed. They only need the tools environment, which is shared.
        session.bind(session.create(config, repo=config.repos[0]))
        return serve.main(config)
    # By hand and for `serve`'s child: the named (or only) repository. The timer: every configured
    # repository, in turn.
    one = args.command or args.serve_child
    repos = [config.repo(args.repo) if args.repo else config.repos[0]] if one else list(config.repos)
    invocations = []
    for repo in repos:
        invocation = session.create(config, repo=repo)
        invocation.runtime.chain = args.chain
        invocation.runtime.manual = bool(args.command)
        invocation.runtime.serve_child = args.serve_child
        invocation.runtime.assign_issue = args.issue
        invocation.runtime.no_new_issue = args.no_new_issue
        invocation.runtime.resume_rank = None if args.resume_rank is None else int(args.resume_rank)
        invocations.append(invocation)
    session.bind(invocations[0])
    # Parse manual usage before creating state directories or opening a run.
    try:
        ticks = [Tick(invocation, args.command) for invocation in invocations]
    except Stop as error:
        return error.rc
    prepare(config)
    return run(ticks)
