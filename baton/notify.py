"""runner.log and Telegram for the bash runner (migration slice 3b, #263).

Telegram is optional ([telegram], #328). The bot token is read here (baton.credentials) and
only goes into the request URL inside this process: never into argv or an agent's environment.
"""

from . import credentials as runner_credentials, session
import argparse
import json
import locale
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import checks as check_items, pr as pr_helpers
from .common import defang_markers_counted

SHOT_NAME = re.compile(r"[0-9]{2}-[a-z0-9-]+\.png")
PNG = b"\x89PNG\r\n\x1a\n"
SHOT_MAX_BYTES = 10 * 1024 * 1024
SHOTS_MAX = 20
ALBUM = 10          # Telegram's sendMediaGroup limit
CAPTION_MAX = 1024
# curl --retry: transient HTTP answers that are retried even without --fail.
TRANSIENT = {408, 429, 500, 502, 503, 504}


def label(env=None):
    """How runner.log, shared by every repository, names the one a line is about."""
    return f"[{session.resolve(env).repo.gh_repo}]"


def append(logs, line):
    """A timestamped line in LOGS/runner-YYYY-MM-DD.log (#599). The line's time and its file's date come from
    one reading of the local clock. One O_APPEND write, so concurrent lines stay whole."""
    now = time.localtime()
    data = f"{time.strftime('%F %T', now)} {line}\n".encode(locale.getpreferredencoding(False))
    fd = os.open(Path(str(logs), time.strftime("runner-%F.log", now)), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def log(message, config=None, name=None):
    """A runner-log line for the session's repository, or, given CONFIG, for NAME (no session)."""
    if config is not None:
        append(config.paths.logs, f"[{name}] {message}" if name else message)
        return
    env = session.resolve()
    append(env.config.paths.logs, f"{label(env)} {message}")


def defang_logged(text, what):
    """defang_markers(TEXT), logging how many standalone marker lines it dropped (WHAT names the text)."""
    clean, dropped = defang_markers_counted(text)
    if dropped:
        log(f"{what}: dropped {dropped} line(s) quoting a marker")
    return clean


def credentials(config=None):
    """The bot token and chat ([telegram], baton.credentials); None without a token."""
    telegram = (config or session.resolve().config).telegram
    try:
        values = runner_credentials.load(telegram.env_file, ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"))
    except runner_credentials.CredentialError as error:
        log(f"Telegram: {error}", config)
        return None
    return values if values.get("TELEGRAM_BOT_TOKEN") else None


def configured(config=None):
    return (config or session.resolve().config).telegram is not None


def post(url, body, content_type, timeout, fail, rejected=None):
    """POST with curl's `--retry 2 --retry-delay 5`. fail: like `--fail
    --retry-all-errors`, every HTTP error counts and is retried; otherwise an HTTP
    answer is a delivered request, and only TRANSIENT ones are retried. rejected(code) is
    called with the status of the non-transient HTTP answer that ended the attempt."""
    delivered = False
    for attempt in range(3):
        if attempt:
            time.sleep(5)
        request = urllib.request.Request(url, body, {"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=timeout):
                return True
        except urllib.error.HTTPError as error:
            delivered = not fail
            if not fail and error.code not in TRANSIENT:
                if rejected:
                    rejected(error.code)
                return True
        except OSError:   # URLError, timeouts, refused connections
            delivered = False
    return delivered


def topic(config=None):
    """The configured message_thread_id as extra request fields: none without one."""
    thread = (config or session.resolve().config).telegram.message_thread_id
    return [] if thread is None else [("message_thread_id", str(thread))]


def telegram(method, build, timeout, fail, config=None):
    """build(chat_id, extra) -> (body, content type); extra is the topic's request fields. CONFIG
    replaces the session's."""
    given = {} if config is None else {"config": config}   # a patched zero-argument helper still works
    creds = credentials(**given)
    if creds is None:
        return False
    extra = topic(**given)

    def rejected(code):   # never the URL: it carries the bot's secret
        if extra:
            log(f"Telegram {method}: HTTP {code} for message_thread_id {extra[0][1]}", **given)
    body, content_type = build(creds.get("TELEGRAM_CHAT_ID", ""), extra)
    return post(f"https://api.telegram.org/bot{creds['TELEGRAM_BOT_TOKEN']}/{method}",
                body, content_type, timeout, fail, rejected)


def deliver(label_text, title, text, strict, config=None, name=None):
    """The body of notify() and send(): the runner-log line, then Telegram. CONFIG, when given,
    replaces the session in every helper; helpers are called without it otherwise."""
    given = {} if config is None else {"config": config}
    log(title + (f" | {' '.join(text.split())}" if text else ""), **given, **({} if config is None else {"name": name}))
    if not configured(**given):
        return True
    form = lambda chat, extra: (urllib.parse.urlencode({
        "chat_id": chat, "text": f"baton {label_text}: {title}\n{text}", "disable_web_page_preview": "true",
        **dict(extra)}).encode(), "application/x-www-form-urlencoded")
    if not telegram("sendMessage", form, 15, strict, **given):
        log("notify failed", **given, **({} if config is None else {"name": name}))
        return False
    return True


def notify(title, text="", strict=False):
    """Every notification also goes to runner.log, so an early exit leaves a trace there. Returns
    whether it was delivered (True when no Telegram is configured). STRICT counts any HTTP error
    answer as undelivered, where otherwise only a connection failure is."""
    return deliver(label(), title, text, strict)


def send(config, name, title, text="", strict=False):
    """notify() for repository NAME of CONFIG, without a bound session (`serve` has none)."""
    return deliver(f"[{name}]", title, text, strict, config, name)


def multipart(fields, files):
    """(body, content type) of multipart/form-data: (name, value) fields, (name, path) PNGs."""
    boundary = uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
             + value.encode() + b"\r\n" for name, value in fields]
    parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{path.name}"\r\n'
              "Content-Type: image/png\r\n\r\n".encode() + path.read_bytes() + b"\r\n" for name, path in files]
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def shots(pr, ctx, limit=SHOTS_MAX):
    """The PR's valid screenshots in name order, at most LIMIT; the rest are logged."""
    try:
        entries = sorted(Path(ctx, f"pr-{pr}-shots").iterdir(), key=lambda p: os.fsencode(p.name))
    except OSError:
        return []
    files = []
    for path in entries:
        if path.is_symlink() or not path.is_file() or not SHOT_NAME.fullmatch(path.name):
            log(f"PR #{pr}: skipped screenshot {path} (type or name)")
            continue
        with open(path, "rb") as file:
            signature = file.read(len(PNG))
        if path.stat().st_size > SHOT_MAX_BYTES or signature != PNG:
            log(f"PR #{pr}: skipped screenshot {path.name} (size or PNG signature)")
            continue
        if len(files) >= limit:
            log(f"PR #{pr}: skipped screenshot {path.name} ({limit} photo limit)")
            continue
        files.append(path)
    return files


def send_shots(pr, note="", left=None):
    """Best-effort Telegram delivery for a check handoff, or after a merge the screenshot
    review cleared (NOTE says so, #92); never affects the review outcome. Albums of ALBUM; the
    first shot's caption carries the PR and the checks LEFT for the owner (a list; None reads
    the description's)."""
    url = f"https://github.com/{session.resolve().repo.gh_repo}/pull/{pr}"
    files = shots(pr, str(session.resolve().dirs.ctx))
    if not files:
        notify(f"PR #{pr} has manual checks but no screenshots", url)
        return
    if not configured():
        return
    if left is None:   # a direct call: every check the description lists
        left = check_items.recovery_items(pr_helpers.body(pr) or "")
    checks = check_items.bullets(left)
    send_album(files, f"PR #{pr}: {note or 'checks left for you'}\n{url}\n{files[0].name}\n{checks}", f"PR #{pr}: send_shots")


def send_album(files, caption, failure):
    """FILES (objects with .name and .read_bytes()) as albums of ALBUM. CAPTION goes on the first photo;
    the others carry their file name. A failed group is logged as FAILURE."""
    for start in range(0, len(files), ALBUM):
        group = list(enumerate(files[start:start + ALBUM], start))
        captions = [(caption[:CAPTION_MAX].rstrip("\n") if j == 0 else p.name)
                    for j, p in group]
        if len(group) == 1:   # Telegram albums need at least two photos.
            method, fields, attach = "sendPhoto", [("caption", captions[0])], [("photo", group[0][1])]
        else:
            media = [{"type": "photo", "media": f"attach://photo{j}", "caption": c}
                     for (j, _), c in zip(group, captions)]
            method = "sendMediaGroup"
            fields = [("media", json.dumps(media, ensure_ascii=False, separators=(",", ":")))]
            attach = [(f"photo{j}", p) for j, p in group]
        build = lambda chat, extra, fields=fields, attach=attach: multipart([("chat_id", chat), *fields, *extra], attach)
        if not telegram(method, build, 120, True):
            log(f"{failure} failed (group {start // ALBUM + 1})")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    message = sub.add_parser("notify")
    message.add_argument("title")
    message.add_argument("text", nargs="?", default="")
    sub.add_parser("send-shots").add_argument("pr")
    args = parser.parse_args(argv)
    if args.command == "notify":
        notify(args.title, args.text)
    else:
        send_shots(args.pr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"notify: {exc}", file=sys.stderr)
        sys.exit(1)
