"""argvguard — the one argv check for Stocks' runnable scripts.

Mission Control's back-office rule argv-unsafe (memo stocks-sweep-items-5-6, 2026-12-04) carries
its 10-03 lesson (commit ea7af80) to every project: an argument a script does not know is exit 2
with one usage line, never the live job. Before this, `grunt.py requeue --dry-run` ignored the
misspelt flag and rewrote the queue, and `judge.py adopt-x` fell through to an `else:`.

    args = check_argv(sys.argv[1:], {
        "run":    {"--minutes": 1, "--dry": 0},
        "show":   {POS: 2},
        "status": {},
    }, prog="x.py", default="status")

SPEC     {command: {flag: number_of_values, ..., POS: max_positionals}}. POS defaults to 0;
         None means any number. The command "*" takes any other first word as data
         (fincard.py's TICKER). Values are taken as given, even when they start with "-".
DEFAULT  inserted when the arguments are empty or start with a flag, so `x.py --dry` reads as
         `x.py <default> --dry` and is checked against the default command's flags.
DRY      `--dry-run` and `-n` read as `--dry` wherever the command takes `--dry`, so the
         spelling a person reaches for first never runs the live path.

Returns the checked list (default inserted, dry spellings folded); the caller dispatches on it
exactly as it did on sys.argv[1:]. Anything else prints why plus the usage and exits 2.
"""
import sys

POS = "_pos"
DRY = "--dry"
DRY_SPELLINGS = ("--dry-run", "-n")


def _is_number(x):
    try:
        float(x)
        return True
    except ValueError:
        return False


def usage(spec, prog):
    parts = []
    for cmd, flags in spec.items():
        word = "<arg>" if cmd == "*" else cmd
        bits = [word]
        n = flags.get(POS, 0)
        if n is None:
            bits.append("[ARG ...]")
        elif n:
            bits.append(" ".join(["ARG"] * n))
        for f, k in flags.items():
            if f != POS:
                bits.append(f"[{f}{' V' * k}]")
        parts.append(" ".join(bits))
    return f"usage: {prog} " + " | ".join(parts)


def _die(spec, prog, why):
    print(f"{prog}: {why}\n{usage(spec, prog)}", file=sys.stderr)
    sys.exit(2)


def check_argv(args, spec, prog, default=None):
    args = list(args)
    if default is not None and (not args or args[0].startswith("-")):
        args.insert(0, default)
    if not args:
        _die(spec, prog, "a command is required")
    cmd = args[0]
    if cmd in spec:
        flags = spec[cmd]
    elif "*" in spec and not cmd.startswith("-"):
        flags = spec["*"]
    else:
        _die(spec, prog, f"unknown command {cmd!r}")
    maxpos = flags.get(POS, 0)
    out, rest, pos, i = [cmd], args[1:], 0, 0
    while i < len(rest):
        x = rest[i]
        if x in DRY_SPELLINGS and DRY in flags:
            x = DRY
        if x.startswith("-") and x != "-" and not _is_number(x):
            if x == POS or x not in flags:
                _die(spec, prog, f"unknown flag {x!r} for {cmd!r}")
            n = flags[x]
            if len(rest) - i - 1 < n:
                _die(spec, prog, f"{x} needs {n} value(s)")
            out.append(x)
            out.extend(rest[i + 1:i + 1 + n])
            i += 1 + n
            continue
        pos += 1
        if maxpos is not None and pos > maxpos:
            _die(spec, prog, f"unexpected argument {x!r} for {cmd!r}")
        out.append(x)
        i += 1
    return out
