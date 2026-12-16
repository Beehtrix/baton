"""Vendor selection and PR provenance for the bash runner.

A pick only reads the quota module's status-tagged readings (ADR 0015); it never probes.

Preference (#229): ``PREFER_<ROLE>_<AREA>``, else ``PREFER_<ROLE>``, lists vendors
in the owner's order. It only breaks ties among vendors that may run: caps,
cooldowns and exclusions still decide first, then fewest lines (contrib picks)
or required burn rate within quota.TIE (pool picks, and rate picks over pool and
extra vendors alike: the review-round fixer).
"""

from . import session

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from . import agents, git_retry, pr as pr_helpers, quota, statefile, vendor_policy
from .common import PROFILE_MARKER
from .config import ROLES, ROUTE_ROLE


def state_path(state, pr, kind):
    return Path(state, f"pr-{pr}-{kind}")


def all_vendors(pool, extra=None):
    """Every vendor that may run: the pool, then EXTRA (quota.vendor_extra: Grok, when listed)."""
    return [*pool, *(session.resolve().config.quota.vendor_extra if extra is None else extra)]


def vendor_blocked(state, vendor, now=None):
    now = int(time.time()) if now is None else now
    return vendor_policy.availability(state, session.resolve().config.quota, vendor, now).detail


def state_path_cooldown(state, vendor):
    return vendor_policy.cooldown_path(state, vendor)


def contrib_of(state, pr, vendor):
    if not pr:
        return 0
    try:
        rows = state_path(state, pr, "contrib").read_text().splitlines()
    except OSError:
        return 0
    total = 0
    for row in rows:
        fields = row.split()
        if len(fields) >= 2 and agents.resolve_vendor(fields[0]) == vendor:
            try:
                total += int(fields[1])
            except ValueError:
                pass
    return total


def _changed_lines(numstat):
    total = 0
    for row in numstat.splitlines():
        fields = row.split()
        if len(fields) >= 2:
            for field in fields[:2]:
                if field.isdecimal():
                    total += int(field)
    return total


def _git(wt, *args):
    return git_retry.run(["git", "-C", wt, *args], text=True, capture_output=True, check=False)


def record_contrib(state, pr, vendor, wt, base, end="HEAD", *, once=False):
    result = _git(wt, "diff", "--numstat", base, end)
    lines = _changed_lines(result.stdout)
    if lines > 0:
        path = state_path(state, pr, "contrib")
        row = f"{vendor} {lines}" + (f" {base} {end}" if once else "")
        if not once or row not in _lines(path):
            with path.open("a") as file:
                file.write(row + "\n")


def record_resolution(state, pr, vendor, wt, merge, model):
    """Who resolved a conflict merge (#364): only the lines of its remerge diff count as VENDOR's
    contribution, not what the base branch brought in. OSError when the records can't be made."""
    result = _git(wt, "show", "--remerge-diff", "--numstat", "--format=", merge)
    if result.returncode:
        raise OSError("git show --remerge-diff failed")
    if agents.ADAPTERS[vendor].RECORDS_AUTHOR_MODEL:
        record_author_model(state, pr, vendor, model)
    record_author(state, pr, vendor)
    if lines := _changed_lines(result.stdout):
        path = state_path(state, pr, "contrib")
        identity = f" {merge}^1 {merge}"
        rows = _lines(path)
        if not any(row.endswith(identity) for row in rows):
            statefile.replace(path, "".join(f"{row}\n" for row in rows) + f"{vendor} {lines}{identity}\n")


def seed_contrib(state, pr, wt):
    path = state_path(state, pr, "contrib")
    if path.exists():
        return []
    authors = set(map(agents.resolve_vendor, _lines(state_path(state, pr, "authors"))))
    others = [v for v in authors if (adapter := agents.ADAPTERS.get(v))
              and getattr(adapter, "UNMARKED_AUTHOR_INFERENCE", False)]
    _git(wt, "fetch", "-q", "origin", "main")
    commits = _git(wt, "rev-list", "--no-merges", "origin/main..HEAD").stdout.splitlines()
    skipped = []
    with path.open("w") as file:
        for commit in commits:
            lines = _changed_lines(_git(wt, "show", "--numstat", "--format=", commit).stdout)
            metadata = _git(wt, "show", "-s", "--format=%ae%n%b", commit).stdout.lower()
            vendor = next((adapter.ID for adapter in agents.ADAPTERS.values()
                           if any(marker in metadata for marker in adapter.COMMIT_MARKERS)), None)
            if vendor is None and len(others) == 1:
                vendor = others[0]
            if vendor is None:
                skipped.append(commit[:7])
                continue
            if lines > 0:
                file.write(f"{vendor} {lines}\n")
    return skipped


def _lines(path):
    try:
        return path.read_text().splitlines()
    except OSError:
        return []


def record_author(state, pr, vendor):
    path = state_path(state, pr, "authors")
    if not any(agents.resolve_vendor(line) == vendor for line in _lines(path)):
        with path.open("a") as file:
            file.write(vendor + "\n")


def record_author_model(state, pr, vendor, model):
    """Persist the model that actually wrote a PR; unknown is never proof of a distinct model."""
    path = state_path(state, pr, "author-models")
    rows = _lines(path)
    row = f"{vendor} {model or 'unknown'}"
    if row in rows:
        return
    adapter = agents.ADAPTERS.get(vendor)
    unknown = f"{vendor} unknown"
    if (row != unknown and adapter and adapter.RECORDS_AUTHOR_MODEL
            and not any(agents.resolve_vendor(existing.split()[0]) == vendor for existing in rows if existing.split())
            and any(agents.resolve_vendor(line) == vendor for line in _lines(state_path(state, pr, "authors")))
            and state_path(state, pr, "contrib").exists()):
        # A pre-migration contribution has no model proof. A later fix cannot
        # retroactively prove which models wrote the entire PR.
        row = f"{unknown}\n{row}"
    with path.open("a") as file:
        file.write(row + "\n")


def seed_authors(state, pr, repo):
    """Guess who wrote a PR only when nobody recorded it. The runner records every agent PR's
    writer as it opens the PR, and a guess added on top would exclude an innocent reviewer."""
    if _lines(state_path(state, pr, "authors")):
        return 0
    result = pr_helpers.gh("pr", "view", str(pr), "-R", repo, "--json", "headRefName,author",
                           "--jq", '.headRefName + " " + .author.login')
    if result.returncode:
        return 1
    if not result.stdout.split():
        return 1
    # Historical Claude attribution rides LEGACY_SEED_WITH_OWNER.
    record_author(state, pr, "owner")
    for adapter in agents.ADAPTERS.values():
        if adapter.LEGACY_SEED_WITH_OWNER:
            record_author(state, pr, adapter.ID)
    return 0


OTHER_AREA = "other"


def _areas(env=None):
    """{top-level directory: area} of the watched repository."""
    return dict(session.resolve(env).repo.areas)


@session.scoped
def area_names(env=None):
    return (*dict.fromkeys(_areas(env).values()), OTHER_AREA)


@session.scoped
def area_keys(role, env=None):
    preferences = dict(session.resolve(env).config.preferences)
    roles = (role, *PREFERENCE_FALLBACK.get(role, ()))
    return [f'{r}_{area}' for r in roles for area in area_names(env) if preferences.get(f'{r}_{area}')]


PREFERENCE_FALLBACK = {"screenshot_reviewer": ("reviewer",)}   # an omitted order is the code reviewer's


def _vendor_role(role):
    return ROUTE_ROLE.get(role, role)


def _role_eligible(role, env=None):
    """Declared vendors allowed for ROLE, with screenshot image input when needed."""
    role = _vendor_role(role)
    config = session.resolve(env).config
    if role not in ROLES:
        return set(config.declared())
    allowed = set(config.for_role(role))
    if role == "screenshot_reviewer":
        allowed = {vendor for vendor in allowed if agents.ADAPTERS[vendor].IMAGES}
    return allowed


def _filter_preference(role, prefer, *, env=None):
    if not prefer:
        return []
    eligible = _role_eligible(role, env=env)
    filtered = [vendor for vendor in prefer if vendor in eligible]
    return filtered if filtered else []


@session.scoped
def preference(role, area="", env=None):
    preferences = dict(session.resolve(env).config.preferences)
    for name in (role, *PREFERENCE_FALLBACK.get(role, ())):
        for key, label in ((f'{name}_{area}', f'{name}/{area}'), (name, name)):
            if preferences.get(key):
                return _filter_preference(role, list(preferences[key]), env=env), label
    return [], ''


@session.scoped
def area_of(paths, env=None):
    """The area when PATHS touch exactly one configured directory, else other."""
    areas = _areas(env)
    found = {areas[p.split("/", 1)[0]] for p in paths if p.split("/", 1)[0] in areas}
    return found.pop() if len(found) == 1 else OTHER_AREA


@session.scoped
def mentioned_area(text, env=None):
    """The area of the configured directories TEXT names as `<dir>/...` paths."""
    directories = list(_areas(env))
    if not directories:
        return OTHER_AREA
    pattern = r"\b(" + "|".join(map(re.escape, directories)) + r")/"
    return area_of([f"{d}/" for d in re.findall(pattern, text)], env)


def _gh(*args):
    result = pr_helpers.gh(*args)
    return result.stdout if result.returncode == 0 else None


def task_area(repo, pr="", issue=""):
    """The area of a PR (its changed paths) or an issue (an area:X label, else the
    paths its body and comments name); "" when it cannot be read."""
    if pr:
        out = _gh("pr", "diff", str(pr), "-R", repo, "--name-only")
        return "" if out is None else area_of(out.split())
    if not issue:
        return ""
    out = _gh("issue", "view", str(issue), "-R", repo, "--json", "labels,body,comments")
    try:
        data = json.loads(out or "")
    except ValueError:
        return ""
    for label in data.get("labels") or ():
        name = label.get("name", "")
        if name.startswith("area:") and name[5:] in area_names():
            return name[5:]
    comments = (c.get("body") or "" for c in data.get("comments") or ())
    text = "\n".join([data.get("body") or "", *(c for c in comments if not c.startswith(PROFILE_MARKER))])
    return mentioned_area(text)


def review_excluded(state, pr, fixed_by=""):
    names = fixed_by.split() if fixed_by else _lines(state_path(state, pr, "authors"))
    return [agents.resolve_vendor(name) for name in names]


def same_vendor_review(vendor):
    """VENDOR may review its own code as the last resort (SAME_VENDOR_REVIEW)."""
    adapter = agents.ADAPTERS.get(vendor)
    return bool(adapter and adapter.SAME_VENDOR_REVIEW)


def models_distinct(vendor, first, second):
    """Two model identities of VENDOR differ: by the adapter's distinct_models(a, b) when it has
    one (Claude's aliases and IDs), else both are known and unequal."""
    if any(not name or name.lower() in ("unknown", "auto") for name in (first, second)):
        return False
    distinct = getattr(agents.ADAPTERS[vendor], "distinct_models", None)
    if distinct is not None:
        return bool(distinct(first, second))
    return first != second


def spec_same_vendor(vendor):
    """Legacy route preference for a spec round after the same vendor (ADR 0004).
    The base or alternating phase is preferred. Fallback eligibility is shared (ADR 0057)."""
    adapter = agents.ADAPTERS.get(vendor)
    return getattr(adapter, "SPEC_SAME_VENDOR", "") if adapter else ""


def alternating_spec_vendor():
    """The first adapter whose spec rounds alternate phase after its own, or ''."""
    return next((vendor for vendor in agents.ADAPTERS if spec_same_vendor(vendor) == "alternating-phase"), "")


def spec_model(config, role, vendor, previous, *, followup=False, tier="standard"):
    """Prefer a distinct configured spec model for a same-vendor round (ADR 0057)."""
    models = config.models
    base = models.route(role, vendor, followup=followup, tier=tier).model
    opposite = "spec" if role == "spec_review" else "spec_review"
    configured = [base, models.route(role, vendor, followup=not followup, tier=tier).model]
    for phase in (False, True):
        try:
            configured.append(models.route(opposite, vendor, followup=phase, tier=tier).model)
        except StopIteration:
            break   # this vendor need not be configured for the opposite role
    configured.extend(route.model for name, provider, route in models.routes
                      if provider == vendor and name in (role, opposite))
    configured.extend(config.vendor(vendor).fallback_models)
    return next((model for model in configured if models_distinct(vendor, model, previous)), base)


def spec_fallback_mode(vendor, model, previous):
    """Name the independence the reported models establish (ADR 0057)."""
    if models_distinct(vendor, model, previous):
        return "same-vendor-different-model"
    return "same-model-fresh-context"


def same_vendor_review_mode(state, pr, vendor, model):
    """How a same-vendor reviewer audits its own code: with a different model when MODEL and
    every writer's model are known and distinct, else with the same model in a fresh session
    (every review run starts one), so the pipeline never stalls on review independence.
    "unknown" and "auto" name no model. "" when the adapter has no same-vendor review."""
    if not same_vendor_review(vendor):
        return ""

    def known(name):
        return name.lower() not in ("", "unknown", "auto")

    rows = [row.split(maxsplit=1) for row in _lines(state_path(state, pr, "author-models"))]
    written = [row[1] for row in rows if len(row) == 2 and agents.resolve_vendor(row[0]) == vendor]
    if written and known(model) and all(known(name) and models_distinct(vendor, model, name) for name in written):
        return "same-vendor-different-model"
    return "same-model-fresh-context"


def review_model(pr_state, pr, vendor, tier="standard", followup=False, fixed_by="", config=None):
    """(model, mode) of VENDOR's code review of PR. A vendor that did not write it: the review
    route's model and no mode. One that did: its first configured model distinct from every
    writer's, else the review route's (ADR 0002). Only the model changes."""
    config = config or session.resolve().config
    if vendor not in review_excluded(pr_state, pr, fixed_by):
        return config.models.route("review", vendor, followup=followup, tier=tier).model, ""
    base = config.models.route("review", vendor, tier=tier).model
    if same_vendor_review(vendor):
        configured = [base]
        for role, options in (("spec_review", {"tier": tier}), ("screenshot_review", {}),
                              ("review", {"followup": True}), ("spec_review", {"followup": True})):
            try:
                configured.append(config.models.route(role, vendor, **options).model)
            except StopIteration:
                pass   # the vendor has no such route
        configured += config.vendor(vendor).fallback_models
        for model in configured:
            mode = same_vendor_review_mode(pr_state, pr, vendor, model)
            if mode == "same-vendor-different-model":
                return model, mode
    return base, same_vendor_review_mode(pr_state, pr, vendor, base)


def reviewer_fix_model(vendor, reviewed, tier="standard", followup=False, config=None):
    """The model VENDOR fixes its own review's findings on (#428): its fix route's when that is
    distinct from REVIEWED, else its first configured model that is, other fix routes first. ""
    keeps the fix route, also when none is provably distinct, so the pipeline never stalls."""
    config = config or session.resolve().config

    def known(name):
        return name.lower() not in ("", "unknown", "auto")

    if not known(reviewed):
        return ""
    configured = [config.models.route("fix", vendor, followup=followup, tier=tier).model]
    configured += [route.model for name, provider, route in config.models.routes
                   if provider == vendor and (name == "fix" or name.startswith("fix_"))]
    for role in ("dev", "review"):
        try:
            configured.append(config.models.route(role, vendor, tier=tier).model)
        except StopIteration:
            pass   # the vendor has no such route
    configured += config.vendor(vendor).fallback_models
    return next((model for model in configured if known(model) and models_distinct(vendor, model, reviewed)), "")


def review_allowed(state, pr, vendor, model="", fixed_by=""):
    if vendor not in review_excluded(state, pr, fixed_by):
        return True
    return bool(same_vendor_review_mode(state, pr, vendor, model))


def screenshot_allowed(state, pr, vendor, model="", fixed_by=""):
    """The screenshot review may run on VENDOR: it did not write the PR, or it reviews on a model
    other than those that wrote it (a same-model fresh session does not count)."""
    if vendor not in review_excluded(state, pr, fixed_by):
        return True
    return same_vendor_review_mode(state, pr, vendor, model) == "same-vendor-different-model"


def _quota_horizon(state, vendor, now):
    """How long VENDOR's quota stops it; a stale snapshot is short until a probe has tried to
    refresh it, so a pick waits for the quota worker before letting a vendor review its own work."""
    config = session.resolve().config.quota
    read = quota.reading(state, vendor, now, int(config.quota_stale_minutes))
    if read.status != "fresh":
        return vendor_policy.stale_horizon(state, config, vendor, now)
    return quota.horizon(read.snapshot, config.cap_of(vendor),
                         config.five_hour_max_of(vendor), now) or vendor_policy.SHORT


def _waiting_for_cross_vendor(fallbacks, runnable, blocked, horizons, slot_blockers):
    """ADR 0002: when only same-vendor fallbacks could run, but another vendor is blocked
    just for a short while, return its wait reason and whether the wait can lend a slot."""
    if not runnable or any(vendor not in fallbacks for vendor in runnable):
        return "", False
    short = {vendor: why for vendor, why in blocked.items()
             if vendor not in fallbacks and horizons.get(vendor) == vendor_policy.SHORT}
    if not short:
        return "", False
    details = ", ".join(f"{vendor} ({why})" for vendor, why in short.items())
    return f"waiting for {details} instead of same-vendor {', '.join(runnable)}", bool(slot_blockers.intersection(short))


def _quota_pick(state, vendors, now, current=None, prefer=()):
    return vendor_policy.choose(state, session.resolve().config.quota, vendors, vendors, now,
                                current=current, prefer=prefer)


def _tie_choice(state, pool, tied, prefer, now):
    """The winner among TIED by the shared preference, pool, then extra-pace policy."""
    chosen, _ = vendor_policy.choose(state, session.resolve().config.quota, pool, tied, now,
                                     prefer=prefer, extras=True)
    return chosen or quota.preference_order(tied, prefer)[0]


def selection_details(state, pool, candidates, chosen, role, *, area="", now=None,
                      extra_policy="preference-then-pool-then-extra-pace"):
    """Explain the existing policy using bounded quota metadata and each vendor's quota status."""
    now = int(time.time()) if now is None else now
    prefer, label = preference(role, area)
    config = session.resolve().config.quota
    parts = [f"chosen={chosen} role={role} preference={label or role}:{','.join(prefer) or 'none'}",
             f"extra_policy={extra_policy}"]
    statuses = []
    for vendor in dict.fromkeys(candidates):
        read = quota.reading(state, vendor, now, int(config.quota_stale_minutes))
        snap = read.snapshot
        statuses.append(f"{vendor}={read.status}")
        cap = config.cap_of(vendor)
        rate, blocked = quota.assess(snap, cap, config.five_hour_max_of(vendor), now)
        week, reset = quota._used(snap, 'seven_day', now)
        week_text = f'{week:.1%}' if week is not None else 'unknown'
        reset_text = f'{max(0, reset - now)}s' if reset is not None else 'unknown'
        # The 5-hour window lowers the rate above 70% and closes the gate at five_hour_max.
        five, five_reset = quota._used(snap, 'five_hour', now)
        five_text = (f'{five:.1%} 5h_reset_in={max(0, five_reset - now)}s' if five is not None
                     else 'unknown' if 'five_hour' in agents.ADAPTERS[vendor].QUOTA_WINDOWS else 'none')
        rate_text = f'{rate * 86400:.2%}/d' if rate is not None and week is not None else 'unknown'
        parts.append(f"{vendor}[{'pool' if vendor in pool else 'extra'}] week={week_text} cap={cap:.1%} "
                     f"reset_in={reset_text} 5h={five_text} rate={rate_text} gate={vendor_blocked(state, vendor, now) or blocked or 'open'}")
    parts.append(f"quota_status={','.join(statuses)}")
    return '; '.join(parts)


def static_candidates(role, candidates, ineligible=()):
    """The candidates that may run ROLE by configuration alone (availability ignored), less INELIGIBLE.
    The live pick and the redo's empty-pool check both use this."""
    eligible = _role_eligible(role)
    return [vendor for vendor in candidates if vendor in eligible and vendor not in ineligible]


def pick(state, pool, role, candidates, current="", pr="", exclude=(), by="pool",
         now=None, review=False, fixed_by="", area="", other_model="", pr_state=None,
         spec_followup=False, pinned=False, tier="standard", avoid_author="", round_reviewer="",
         ineligible=()):
    """INELIGIBLE: vendors that may not run this pick at all, fallbacks included (#435; EXCLUDE keeps
    its softer meaning). TIER: the step's route tier, which sets the model same-vendor eligibility is judged on.
    ROUND_REVIEWER: in a rate pick, the vendor whose findings are to be fixed; it runs only when no
    other can, after the same wait for short blocks as a same-vendor review (ADR 0002).
    STATE: the machine's cooldowns and quota; PR_STATE (default STATE): the repository's PR
    records (authors, contributions)."""
    now = int(time.time()) if now is None else now
    pr_state = state if pr_state is None else pr_state
    config = session.resolve().config
    vendor_role = _vendor_role(role)
    eligible = _role_eligible(role)
    candidates = static_candidates(role, candidates, ineligible)
    if current and (current in ineligible or current in config.declared() and current not in eligible):
        current = ""
    extra = list(config.extra())
    prefer, prefer_label = preference(role, area)
    preferred = f"preferred for {prefer_label}: {' '.join(prefer)}; " if prefer else ""
    excluded = set(exclude)
    shots = role == "screenshot_reviewer"
    fallbacks, fallback_models = {}, {}
    if review:
        authors = review_excluded(pr_state, pr, fixed_by)
        excluded.update(authors)
        for same in candidates:
            if same not in authors or not same_vendor_review(same):
                continue
            if shots:
                model = config.models.route("screenshot_review", same, tier=tier).model
                mode = same_vendor_review_mode(pr_state, pr, same, model)
                if mode != "same-vendor-different-model":
                    continue
            else:
                model, mode = review_model(pr_state, pr, same, tier, fixed_by=fixed_by, config=config)
                fallback_models[same] = model
            fallbacks[same] = mode
        review_pool = [v for v in (candidates if shots else all_vendors(pool, extra=extra)) if v in eligible]
        if review_pool and all(v in excluded for v in review_pool) and not fallbacks:
            return {"vendor": "", "reason": "all eligible reviewers excluded by authorship",
                    "blocked": {}, "exhausted": True}, 0
    if role in ("reviser", "spec_reviewer"):
        route_role = "spec" if role == "reviser" else "spec_review"
        for same in candidates:
            if same not in excluded:
                continue
            followup = spec_followup and spec_same_vendor(same) == "alternating-phase"
            model = spec_model(config, route_role, same, other_model, followup=followup, tier=tier)
            fallbacks[same] = spec_fallback_mode(same, model, other_model)
        if role == "spec_reviewer" and avoid_author and avoid_author in candidates and avoid_author not in excluded:
            # ADR 0002 (#274): the issue's author vendor is a preference, never a hard exclusion.
            excluded.add(avoid_author)
            fallbacks[avoid_author] = "author-vendor"
    if by == "rate" and round_reviewer in candidates and round_reviewer not in excluded:
        excluded.add(round_reviewer)
        fallbacks[round_reviewer] = "round-reviewer"
    ordered = ([current, *candidates] if by == "pool" else candidates)
    ready, blocked = [], {}
    horizons = {}   # blocked vendor -> vendor_policy.SHORT or LONG
    slot_blockers = set()
    for vendor in ordered:
        if vendor in ready or vendor in blocked or vendor in excluded:
            continue
        if by == "pool" and vendor not in pool:
            continue
        status = vendor_policy.availability(state, session.resolve().config.quota, vendor, now)
        why = status.detail
        if why:
            blocked[vendor] = why
            horizons[vendor] = status.horizon
            if status.reason in ("vendor_cooldown", "quota_stale"):
                slot_blockers.add(vendor)
            continue
        ready.append(vendor)
    for fallback in fallbacks:
        status = vendor_policy.availability(state, config.quota, fallback, now)
        why = status.detail
        if why:
            blocked[fallback] = why
            if status.reason in ("vendor_cooldown", "quota_stale"):
                slot_blockers.add(fallback)
        else:
            ready.append(fallback)
    if by == "pool":
        waiting, lends_slot = _waiting_for_cross_vendor(fallbacks, ready, blocked, horizons, slot_blockers)
        if waiting:
            return {"vendor": "", "reason": waiting, "blocked": blocked, "lends_slot": lends_slot}, 75
        if not ready:
            details = "".join(f"; {v}: {why}" for v, why in blocked.items())
            return {"vendor": "", "reason": f"no vendor can run now{details}",
                    "blocked": blocked, "lends_slot": bool(slot_blockers)}, 75
        if role in ("reviser", "spec_reviewer"):
            ready = [vendor for vendor in ready if vendor not in fallbacks] or ready
        chosen, summary = _quota_pick(state, ready, now, current, prefer)
        if not chosen:
            return {"vendor": "", "reason": f"quota limits: {summary}",
                    "blocked": blocked, "lends_slot": True}, 75
        if chosen == current or len(ready) < 2:
            preferred = ""
        result = {"vendor": chosen, "reason": preferred + summary, "blocked": blocked}
        if review:
            result["review_mode"] = fallbacks.get(chosen, "cross-vendor")
        if chosen in fallback_models:
            result["review_model"] = fallback_models[chosen]
        return result, 0

    # Contribution and rate picks check each vendor's quota independently.
    eligible = []
    for vendor in ready:
        if vendor in (*pool, *extra):
            chosen, summary = _quota_pick(state, [vendor], now)
            if not chosen:
                blocked[vendor] = f"quota {summary}"
                horizons[vendor] = _quota_horizon(state, vendor, now)
                slot_blockers.add(vendor)
                continue
        eligible.append(vendor)
    blocked = {vendor: blocked[vendor] for vendor in ordered if vendor in blocked}
    waiting, lends_slot = _waiting_for_cross_vendor(fallbacks, eligible, blocked, horizons, slot_blockers)
    if waiting:
        return {"vendor": "", "reason": waiting, "blocked": blocked, "lends_slot": lends_slot}, 75
    if not eligible:
        details = "".join(f"; {v}: {why}" for v, why in blocked.items())
        return {"vendor": "", "reason": f"no vendor can run now{details}",
                "blocked": blocked, "lends_slot": bool(slot_blockers)}, 75
    skipped = "".join(f"; {v}: {why}" for v, why in blocked.items())
    eligible = [vendor for vendor in eligible if vendor not in fallbacks] or eligible
    if by == "rate":
        # Pool and extra vendors alike (#428); CURRENT stays while it can run, so only a
        # caller that must keep one vendor passes it.
        chosen, summary = _quota_pick(state, eligible, now, current, prefer)
        if not chosen:
            return {"vendor": "", "reason": f"quota limits: {summary}{skipped}",
                    "blocked": blocked, "lends_slot": True}, 75
        if chosen == current or len(eligible) < 2:
            preferred = ""
        return {"vendor": chosen, "reason": f"{preferred}{summary}{skipped}", "blocked": blocked}, 0
    counts = {v: contrib_of(pr_state, pr, v) for v in eligible}
    minimum = min(counts.values())
    tied = [v for v in eligible if counts[v] == minimum]
    chosen = tied[0]
    if (pinned and current in eligible) or current in tied:
        chosen, preferred = current, ""
    elif len(tied) < 2:
        preferred = ""
    else:
        chosen = _tie_choice(state, pool, tied, prefer, now)
    lines = "".join(f" {v}={counts[v]}" for v in eligible)
    model = {"review_model": fallback_models[chosen]} if chosen in fallback_models else {}
    return {"vendor": chosen, "reason": f"{preferred}lines:{lines}{skipped}",
            "review_mode": fallbacks.get(chosen, "cross-vendor"), **model,
            "blocked": blocked}, 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pick")
    p.add_argument("--role", required=True)
    p.add_argument("--current", default="")
    p.add_argument("--pr", default="")
    p.add_argument("--issue", default="")
    p.add_argument("--exclude", default="")
    p.add_argument("--by", choices=("pool", "contrib"), default="pool")
    p.add_argument("--review", action="store_true")
    p.add_argument("--other-model", default="")
    p.add_argument("candidates", nargs="+")
    for command, names in (("blocked", ("vendor",)), ("contrib-of", ("pr", "vendor")),
                           ("record-contrib", ("pr", "vendor", "wt", "base")),
                           ("record-author-model", ("pr", "vendor", "model")),
                           ("seed-contrib", ("pr", "wt")), ("record-author", ("pr", "vendor")),
                           ("seed-authors", ("pr",)), ("review-excluded", ("pr",)),
                           ("review-allowed", ("pr", "vendor")), ("all", ())):
        cmd = sub.add_parser(command)
        for name in names:
            cmd.add_argument(name)
        if command == "review-allowed":
            cmd.add_argument("--model", default="")
    args = parser.parse_args(argv)
    state, pr_state = str(session.resolve().config.paths.state), str(session.resolve().dirs.state)
    pool = list(session.resolve().config.quota.vendor_pool)
    if args.command == "pick":
        # Only read the task's area (one gh call) when the role has a per-area order.
        area = (task_area(session.resolve().repo.gh_repo, args.pr, args.issue)
                if area_keys(args.role) else "")
        result, rc = pick(state, pool, args.role, args.candidates, args.current, args.pr,
                          args.exclude.split(), args.by,
                          review=args.review, fixed_by=session.resolve().runtime.fixed_by,
                          area=area, other_model=args.other_model, pr_state=pr_state)
        print(json.dumps(result))
        return rc
    if args.command == "blocked":
        print(vendor_blocked(state, args.vendor))
    elif args.command == "contrib-of":
        print(contrib_of(pr_state, args.pr, args.vendor))
    elif args.command == "record-contrib":
        record_contrib(pr_state, args.pr, args.vendor, args.wt, args.base)
    elif args.command == "seed-contrib":
        for commit in seed_contrib(pr_state, args.pr, args.wt):
            print(f"PR #{args.pr}: commit {commit} has no known vendor; not counted")
    elif args.command == "record-author":
        record_author(pr_state, args.pr, args.vendor)
    elif args.command == "record-author-model":
        record_author_model(pr_state, args.pr, args.vendor, args.model)
    elif args.command == "seed-authors":
        return seed_authors(pr_state, args.pr, session.resolve().repo.gh_repo)
    elif args.command == "review-excluded":
        print(" ".join(review_excluded(pr_state, args.pr, session.resolve().runtime.fixed_by)), end="")
    elif args.command == "review-allowed":
        return 0 if review_allowed(pr_state, args.pr, args.vendor, args.model,
                                   session.resolve().runtime.fixed_by) else 1
    elif args.command == "all":
        print(" ".join(all_vendors(pool)))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"vendors: {exc}", file=sys.stderr)
        sys.exit(1)
