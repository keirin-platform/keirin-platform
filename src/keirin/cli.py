"""Command line entry point: ``keirin <command>`` (see ``keirin --help``)."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from keirin import (
    analysis,
    car1,
    career,
    debut,
    debut_eval,
    front,
    github_commit,
    hatena,
    lines,
    linkage,
    newcomers,
    notify,
    predict,
    rating,
    rating_eval,
    research,
    storage,
    strength,
    upper,
    weather,
    youtube,
)
from keirin.client import KeirinApiError, KeirinClient
from keirin.collect import fetch_day
from keirin.parse import parse_bundle
from keirin.score import History, window_start
from keirin.timeutil import JST, date_range, today_jst, yesterday_jst

log = logging.getLogger("keirin")


def cmd_collect(args: argparse.Namespace) -> int:
    start = args.date or yesterday_jst()
    end = args.to or start
    if end >= today_jst():
        log.error("refusing to collect %s or later: results are not final yet", today_jst())
        return 2
    data_dir: Path = args.data_dir
    collected = 0
    pending = []
    for day in date_range(start, end):
        if args.force or not storage.raw_path(data_dir, day).exists():
            pending.append(day)
        else:
            collected += 1
    # Newest first so that recent data lands first when --max-days spreads a backfill
    # over several runs.
    pending.sort(reverse=True)
    if args.max_days is not None:
        pending = pending[: args.max_days]
    log.info("%s..%s: %d days to fetch, %d already collected", start, end, len(pending), collected)
    if not pending:
        return 0
    with KeirinClient(min_interval=args.min_interval) as client:
        for day in pending:
            try:
                bundle = fetch_day(client, day)
            except KeirinApiError as e:
                # Stop entirely instead of hammering a site that is failing or blocking us.
                log.error("%s: %s", day, e)
                return 1
            storage.write_raw(data_dir, bundle)
            tables = parse_bundle(bundle)
            storage.write_tables(data_dir, day, tables)
            log.info(
                "%s: wrote %s", day, ", ".join(f"{n}={len(rows)}" for n, rows in tables.items())
            )
        log.info("total requests: %d", client.request_count)
    return 0


def cmd_rebuild(args: argparse.Namespace) -> int:
    count = 0
    for path in storage.iter_raw_paths(args.data_dir):
        bundle = storage.read_raw(path)
        day = date.fromisoformat(bundle["date"])
        storage.write_tables(args.data_dir, day, parse_bundle(bundle))
        count += 1
    log.info("rebuilt tables for %d days", count)
    return 0


def cmd_github_commit(args: argparse.Namespace) -> int:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        log.error("GITHUB_TOKEN is not set")
        return 2
    github_commit.commit_changes(
        args.repo_dir, repo=args.repo, branch=args.branch, message=args.message, token=token
    )
    return 0


def cmd_corrections(args: argparse.Namespace) -> int:
    history = History.from_tables(args.data_dir, since=window_start(args.date))
    rows = analysis.corrected_card_rows(args.data_dir, args.date, history)
    if args.changed_only:
        rows = [r for r in rows if r["adjustment"]]
    writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]) if rows else ["date"])
    writer.writeheader()
    writer.writerows(rows)
    return 0


def cmd_evaluate(args: argparse.Namespace) -> int:
    history = History.from_tables(args.data_dir, since=window_start(args.date))
    result = analysis.evaluate(
        args.data_dir,
        args.date,
        args.to,
        history,
        require_complete=not args.include_incomplete,
    )
    for group, scores in result.items():
        pairs = next(iter(scores.values())).pairs
        rates = " ".join(f"{m}={c.rate:.4f}" for m, c in scores.items())
        print(f"{group:9s} pairs={pairs:8.0f} {rates}")
    return 0


def cmd_rating(args: argparse.Namespace) -> int:
    as_of = args.as_of or today_jst()
    fitted = rating.fit(rating.load_orders(args.data_dir), as_of, half_life=args.half_life)
    cards = rating.latest_cards(args.data_dir, as_of)
    maps = fitted.calibration({r: float(c["score"]) for r, c in cards.items()})
    rows = sorted(fitted.theta.items(), key=lambda kv: kv[1], reverse=True)
    for pool in ("men", "L"):
        members = [
            (r, t) for r, t in rows
            if (fitted.tier.get(r) == "L") == (pool == "L") and fitted.weight[r] >= args.min_races
        ]  # fmt: skip
        print(f"== {pool} ({len(members)} riders, calibration={maps.get(pool)})")
        for r, t in members[: args.top]:
            card = cards.get(r, {})
            print(
                f"{card.get('racer_name', r):10s} {card.get('class', ''):3s} "
                f"theta={t:+.3f} score_eq={fitted.score_equivalent(r, maps)} "
                f"official={card.get('score', '')} races={fitted.weight[r]:.1f}"
            )
    return 0


def cmd_rating_eval(args: argparse.Namespace) -> int:
    result = {
        "tuned_on": {"from": args.tune_from.isoformat(), "to": args.tune_to.isoformat()},
        "evaluated_on": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        **rating_eval.rating_eval_summary(
            args.data_dir,
            tune=(args.tune_from, args.tune_to),
            test=(args.date, args.to),
            jobs=args.jobs,
            n_boot=args.boot,
        ),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_predict_eval(args: argparse.Namespace) -> int:
    start = args.date - timedelta(days=args.days)  # the same window as the viewer
    races, _ = predict.load_rated_races(args.data_dir, start, args.to + timedelta(days=1))
    train = [r for r in races if r.day < args.date]
    test = [r for r in races if r.day >= args.date]
    model = linkage.fit_model(train, min_races=args.min_races)
    if not model.params:
        log.error("not enough races before %s to fit a model", args.date)
        return 1
    baseline = predict.fit(train, min_races=args.min_races, columns=("score", "no_score"))
    trained = ", ".join(f"{g}={n}" for g, n in model.races.items())
    print(f"fitted on {model.first_day}..{model.last_day}: {trained} races")
    uniform: dict[str, list[float]] = defaultdict(list)
    for race in test:
        if race.group in model.params:
            for group in (race.group, "all"):
                uniform[group].append(math.log(len(race.x)))
    results, scores = predict.evaluate(model, test), predict.evaluate(baseline, test)
    print("group races  log-loss: model score uniform  brier-top3: model score  top2: model score")
    for group in sorted(results, key=lambda g: (g == "all", g)):
        e, b = results[group], scores[group]
        flat = sum(uniform[group]) / len(uniform[group])
        print(
            f"{group:5s} {e.races:5d}  {e.log_loss:.4f} {b.log_loss:.4f} {flat:.4f}  "
            f"{e.brier_top3:.4f} {b.brier_top3:.4f}  {e.brier_top2:.4f} {b.brier_top2:.4f}"
        )
    for group in sorted(g for g in results if g != "all"):
        for name, bins in (("win", results[group].win_bins), ("top3", results[group].top3_bins)):
            print(f"calibration {group} {name}: predicted -> observed (riders)")
            for b in bins:
                print(f"  {b.lo:.2f}-{b.hi:.2f}  {b.predicted:.3f} -> {b.observed:.3f}  ({b.n})")
    return 0


def cmd_predict_compare(args: argparse.Namespace) -> int:
    columns = predict.variants()
    if args.variants:
        unknown = [name for name in args.variants if name not in columns]
        if unknown:
            log.error("unknown variants %s (choose from %s)", unknown, ", ".join(columns))
            return 1
        columns = {name: columns[name] for name in ("base", *args.variants) if name in columns}
    races = predict.load_races(
        args.data_dir, start=args.date - timedelta(days=args.days), end=args.to + timedelta(days=1)
    )
    scored = predict.walk_forward(
        races, args.date, args.to + timedelta(days=1),
        columns=columns, days=args.days, step=args.step, min_races=args.min_races, jobs=args.jobs,
    )  # fmt: skip
    if not scored:
        log.error("no race of %s..%s could be predicted from the days before", args.date, args.to)
        return 1
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "training_days": args.days,
        "step_days": args.step,
        "added_features": predict.CANDIDATES,
        **predict.compare(scored, n_boot=args.boot, new_from=args.new_from),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_predict_strength(args: argparse.Namespace) -> int:
    summary = strength.strength_summary(
        args.data_dir,
        test=(args.date, args.to),
        check=(args.check_from, args.check_to),
        days=args.days,
        step=args.step,
        min_races=args.min_races,
        jobs=args.jobs,
        n_boot=args.boot,
        new_from=args.new_from,
    )
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "check_period": {"from": args.check_from.isoformat(), "to": args.check_to.isoformat()},
        "training_days": args.days,
        "step_days": args.step,
        "added_features": predict.STRENGTHS,
        **summary,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_predict_form(args: argparse.Namespace) -> int:
    summary = strength.form_summary(
        args.data_dir,
        test=(args.date, args.to),
        days=args.days,
        step=args.step,
        min_races=args.min_races,
        jobs=args.jobs,
        n_boot=args.boot,
        new_from=args.new_from,
    )
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "training_days": args.days,
        "step_days": args.step,
        "added_features": predict.FORM,
        **summary,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_predict_linkage(args: argparse.Namespace) -> int:
    summary = linkage.linkage_summary(
        args.data_dir,
        test=(args.date, args.to),
        days=args.days,
        step=args.step,
        min_races=args.min_races,
        jobs=args.jobs,
        n_boot=args.boot,
        new_from=args.new_from,
    )
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "training_days": args.days,
        "step_days": args.step,
        **summary,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_predict_upper(args: argparse.Namespace) -> int:
    summary = upper.upper_summary(
        args.data_dir,
        test=(args.date, args.to),
        days=args.days,
        step=args.step,
        min_races=args.min_races,
        jobs=args.jobs,
        n_boot=args.boot,
        new_from=args.new_from,
    )
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "training_days": args.days,
        "step_days": args.step,
        "added_features": upper.ADDED,
        **summary,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_predict_debut(args: argparse.Namespace) -> int:
    summary = debut_eval.debut_summary(
        args.data_dir,
        test=(args.date, args.to),
        days=args.days,
        step=args.step,
        min_races=args.min_races,
        jobs=args.jobs,
        n_boot=args.boot,
        new_from=args.new_from,
    )
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "training_days": args.days,
        "step_days": args.step,
        "rise": debut.RISE,
        "span": debut.SPAN,
        **summary,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_drop_new_riders(args: argparse.Namespace) -> int:
    print(json.dumps(newcomers.write_without(args.data_dir, args.out), indent=2))
    return 0


def _period(text: str) -> tuple[date, date]:
    first, last = (date.fromisoformat(part) for part in text.split(":"))
    return first, last


def cmd_young_leaders(args: argparse.Namespace) -> int:
    asked = len(args.period)
    try:
        read = career.load_periods(
            args.data_dir,
            [*args.period, *([args.found] if args.found else [])],
            days=args.days,
            min_races=args.min_races,
            jobs=args.jobs,
        )
    except career.TooFewRaces as e:
        log.error("%s", e)
        return 1
    leads, about = [r[0] for r in read], [r[1] for r in read]
    result = {
        "periods": about[:asked],
        **({"found_in": about[asked]} if args.found else {}),
        **career.career_summary(
            leads[:asked], leads[asked] if args.found else None, n_boot=args.boot
        ),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_front_model(args: argparse.Namespace) -> int:
    starts = front.load_starts(
        args.data_dir, max(args.to, args.check_to) + timedelta(days=1), jobs=args.jobs
    )
    if not len(starts):
        log.error("no men's race up to %s", args.to)
        return 1
    result = {
        "fitted_up_to": args.to.isoformat(),
        "checked": {"from": args.check_from.isoformat(), "to": args.check_to.isoformat()},
        **front.front_model_summary(starts, args.to, args.check_from, args.check_to),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_line_linkage(args: argparse.Namespace) -> int:
    train = predict.load_races(
        args.data_dir, start=args.date - timedelta(days=args.days), end=args.date
    )
    model = predict.fit(train, min_races=args.min_races, columns=("score", "no_score"))
    if not model.params:
        log.error("not enough races before %s to fit the score-only model", args.date)
        return 1
    races = research.load_linkage_races(
        args.data_dir, args.date, args.to + timedelta(days=1), model
    )
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "model": {"fitted_on": [str(model.first_day), str(model.last_day)], "races": model.races},
        **research.linkage_summary(races, n_boot=args.boot),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_chase_break(args: argparse.Namespace) -> int:
    rows = research.load_chase_rows(args.data_dir, args.date, args.to + timedelta(days=1))
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "effect": research.chase_effect(rows, n_boot=args.boot),
        "individual": research.chase_individual(rows, n_perm=args.boot),
        "model": research.chase_model(rows, n_boot=args.boot),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_line_positions(args: argparse.Namespace) -> int:
    train = predict.load_races(
        args.data_dir, start=args.date - timedelta(days=args.days), end=args.date
    )
    model = predict.fit(train, min_races=args.min_races, columns=("score", "no_score"))
    if not model.params:
        log.error("not enough races before %s to fit the score-only model", args.date)
        return 1
    races = research.load_line_races(args.data_dir, args.date, args.to + timedelta(days=1), model)
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "model": {"fitted_on": [str(model.first_day), str(model.last_day)], "races": model.races},
        **research.line_position_summary(races, n_boot=args.boot),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_front_start(args: argparse.Namespace) -> int:
    train = predict.load_races(
        args.data_dir, start=args.date - timedelta(days=args.days), end=args.date
    )
    model = predict.fit(train, min_races=args.min_races, columns=("score", "no_score"))
    if not model.params:
        log.error("not enough races before %s to fit the score-only model", args.date)
        return 1
    races = research.load_line_races(args.data_dir, args.date, args.to + timedelta(days=1), model)
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "model": {"fitted_on": [str(model.first_day), str(model.last_day)], "races": model.races},
        **research.front_start_summary(races, n_boot=args.boot),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_weather(args: argparse.Namespace) -> int:
    starts = weather.load_starts(args.data_dir, args.date, args.to + timedelta(days=1))
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        **weather.weather_summary(starts, n_boot=args.boot),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_car1(args: argparse.Namespace) -> int:
    races = car1.load_races(args.data_dir, args.date, args.to + timedelta(days=1))
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        **car1.car1_summary(races, n_boot=args.boot),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_car_order(args: argparse.Namespace) -> int:
    cards = research.load_cards(args.data_dir, args.date, args.to + timedelta(days=1))
    result = {
        "period": {"from": args.date.isoformat(), "to": args.to.isoformat()},
        "score_order": research.score_order_summary(cards),
        "convention": research.convention_summary(cards),
        "car1_effect": research.car1_effect(cards, n_boot=args.boot),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_estimate_deltas(args: argparse.Namespace) -> int:
    estimates = analysis.estimate_deltas(args.data_dir, args.boundary, args.min_races)
    if not estimates:
        log.error("not enough data around %s", args.boundary)
        return 1
    for e in estimates:
        print(
            f"{e.from_tier:>3s} -> {e.to_tier:<3s} delta={e.delta:+6.2f} "
            f"(stderr {e.stderr:.2f}, movers={e.movers}, stayers={e.stayers})"
        )
    return 0


def cmd_blog_sync(args: argparse.Namespace) -> int:
    env = {k: os.environ.get(k, "") for k in ("HATENA_ID", "HATENA_BLOG_DOMAIN", "HATENA_API_KEY")}
    if not all(env.values()):
        log.error("set HATENA_ID, HATENA_BLOG_DOMAIN and HATENA_API_KEY")
        return 2
    articles = hatena.changed_articles(args.repo_dir, args.base)
    log.info("%d article(s) to sync (%s)", len(articles), args.mode)
    blog = hatena.HatenaBlog(env["HATENA_ID"], env["HATENA_BLOG_DOMAIN"], env["HATENA_API_KEY"])
    fotolife = hatena.Fotolife(env["HATENA_ID"], env["HATENA_API_KEY"])
    failures = 0
    for article_dir in articles:
        try:
            hatena.sync_article(hatena.Article.load(article_dir), blog, fotolife, args.mode)
        except (hatena.ArticleError, httpx.HTTPError, RuntimeError) as e:
            # Keep going: the state of the articles that did sync still gets committed.
            log.error("%s: %s", article_dir.name, e)
            failures += 1
    return 1 if failures else 0


def _discord() -> notify.Discord | None:
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    return notify.Discord(url) if url else None


def cmd_collect_lines(args: argparse.Namespace) -> int:
    start = args.date or today_jst()
    races: list[lines.UpcomingRace] = []
    with KeirinClient(min_interval=args.min_interval) as client:
        try:
            for day in lines.upcoming_days(start, args.days):
                lines.collect_upcoming(client, args.data_dir, day, races)
        except KeirinApiError as e:
            log.error("%s", e)
            return 1
    if args.watchlist:
        rules = notify.load_watchlist(args.watchlist)
        if rules:
            discord = _discord()
            if discord is None:
                log.warning("DISCORD_WEBHOOK_URL is not set: matches are only logged")
            sent = notify.SentLog.load(args.data_dir)
            matches = notify.notify(races, rules, sent, discord)
            sent.save(keep_since=start - timedelta(days=7))
            log.info("%d watch rule(s), %d new match(es)", len(rules), len(matches))
    return 0


def cmd_public_streams(args: argparse.Namespace) -> int:
    """Today's streams for the public multiviewer: YouTube only, never keirin.jp."""
    key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if not key:
        log.error("YOUTUBE_API_KEY is not set")
        return 2
    try:
        streams = youtube.find_all_streams(youtube.YouTubeClient(key), today_jst())
    except youtube.YouTubeError as e:  # the message never carries the key
        log.error("stream search failed: %s", e)
        return 1
    doc = youtube.streams_document(streams, datetime.now(JST))
    args.out.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    log.info("wrote %d streams to %s", len(doc["streams"]), args.out)
    return 0


def cmd_discord_test(args: argparse.Namespace) -> int:
    discord = _discord()
    if discord is None:
        log.error("DISCORD_WEBHOOK_URL is not set")
        return 2
    discord.send("keirin-platform からのテスト通知です。この通知が届けば設定は完了しています。")
    log.info("test notification sent")
    return 0


def cmd_backfill_lines(args: argparse.Namespace) -> int:
    until = yesterday_jst()
    waiting = lines.missing_main_days(args.data_dir, args.since, until)
    if waiting:
        # Race lists come from the main collection; let it finish first.
        log.info("main collection still missing %d days; line backfill waits", len(waiting))
        return 0
    client = lines.OddsparkClient(min_interval=args.min_interval)
    try:
        fetched = lines.backfill(
            client,
            args.data_dir,
            date_range(args.since, until),
            budget_seconds=args.budget_minutes * 60,
        )
    except KeirinApiError as e:
        log.error("%s", e)
        return 1
    log.info("fetched %d Oddspark pages", fetched)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="keirin", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("collect", help="fetch race days from keirin.jp into the data dir")
    p.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD (default: yesterday in JST)")
    p.add_argument("--to", type=date.fromisoformat, help="last day of a range (inclusive)")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.add_argument("--force", action="store_true", help="re-fetch days already collected")
    p.add_argument(
        "--max-days", type=int, help="fetch at most N days this run (newest missing days first)"
    )
    p.add_argument(
        "--min-interval",
        type=float,
        default=1.0,
        help="minimum seconds between requests (default: 1.0)",
    )
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("rebuild", help="regenerate tables from stored raw data")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_rebuild)

    p = sub.add_parser(
        "github-commit", help="commit working tree changes via the GitHub API (signed)"
    )
    p.add_argument("--repo-dir", type=Path, default=Path("."))
    p.add_argument("--repo", required=True, help="owner/name")
    p.add_argument("--branch", required=True)
    p.add_argument("--message", required=True)
    p.set_defaults(func=cmd_github_commit)

    p = sub.add_parser("corrections", help="print the day's race cards with corrected scores (CSV)")
    p.add_argument("--date", type=date.fromisoformat, required=True)
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.add_argument("--changed-only", action="store_true", help="only riders with a correction")
    p.set_defaults(func=cmd_corrections)

    p = sub.add_parser("evaluate", help="compare official vs corrected scores against results")
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.add_argument(
        "--include-incomplete",
        action="store_true",
        help="also count races whose score windows are not fully collected",
    )
    p.set_defaults(func=cmd_evaluate)

    p = sub.add_parser("rating", help="fit and print rider ratings (opponent-aware)")
    p.add_argument("--as-of", type=date.fromisoformat, help="use races before this day")
    p.add_argument("--half-life", type=float, default=rating.DEFAULT_HALF_LIFE)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--min-races", type=float, default=3.0)
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_rating)

    p = sub.add_parser(
        "rating-eval", help="does the rating tell who finishes ahead better than the score? (JSON)"
    )
    p.add_argument("--tune-from", type=date.fromisoformat, required=True)
    p.add_argument("--tune-to", type=date.fromisoformat, required=True, help="choose settings here")
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day evaluated")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument("--jobs", type=int, default=4, help="fits at a time")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_rating_eval)

    p = sub.add_parser(
        "predict-eval", help="fit the prediction model on earlier days and score a period"
    )
    p.add_argument(
        "--date", type=date.fromisoformat, required=True, help="first day (fit on the days before)"
    )
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days",
        type=int,
        default=predict.TRAINING_DAYS,
        help="fit on this many days before --date (default: the viewer's window)",
    )
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_predict_eval)

    p = sub.add_parser(
        "predict-compare",
        help="score candidate line features against the current model on later days (JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day to predict")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--step", type=int, default=14, help="refit every this many days")
    p.add_argument(
        "--variants",
        nargs="+",
        help="compare only these variants with the base (default: every combination)",
    )
    p.add_argument("--new-from", type=date.fromisoformat, help="also score the days from this one")
    p.add_argument("--jobs", type=int, default=1, help="blocks predicted at a time")
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_predict_compare)

    p = sub.add_parser(
        "predict-strength",
        help="score the corrected score and the rating as features on later days (JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day to predict")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--check-from", type=date.fromisoformat, required=True, help="the correction is also"
        " checked on these days (none of those the deltas were estimated on)",
    )  # fmt: skip
    p.add_argument("--check-to", type=date.fromisoformat, required=True)
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--step", type=int, default=14, help="refit every this many days")
    p.add_argument("--new-from", type=date.fromisoformat, help="also score the days from this one")
    p.add_argument("--jobs", type=int, default=4, help="processes at a time")
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_predict_strength)

    p = sub.add_parser(
        "predict-form",
        help="score the results earlier in the meeting as features on later days (JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day to predict")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--step", type=int, default=14, help="refit every this many days")
    p.add_argument("--new-from", type=date.fromisoformat, help="also score the days from this one")
    p.add_argument("--jobs", type=int, default=4, help="processes at a time")
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_predict_form)

    p = sub.add_parser(
        "predict-linkage",
        help="score the linkage of the line in the prediction on later days (JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day to predict")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--step", type=int, default=14, help="refit every this many days")
    p.add_argument("--new-from", type=date.fromisoformat, help="also score the days from this one")
    p.add_argument("--jobs", type=int, default=4, help="processes at a time")
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_predict_linkage)

    p = sub.add_parser(
        "predict-upper",
        help="score what is different in finals and special races on later days (JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day to predict")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--step", type=int, default=14, help="refit every this many days")
    p.add_argument("--new-from", type=date.fromisoformat, help="also score the days from this one")
    p.add_argument("--jobs", type=int, default=4, help="processes at a time")
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_predict_upper)

    p = sub.add_parser(
        "predict-debut",
        help="score raising the ratings of riders who have just made their debut (JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day to predict")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--step", type=int, default=14, help="refit every this many days")
    p.add_argument("--new-from", type=date.fromisoformat, help="also score the days from this one")
    p.add_argument("--jobs", type=int, default=4, help="processes at a time")
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_predict_debut)

    p = sub.add_parser(
        "drop-new-riders",
        help="copy the tables without the races of men who have just made their debut",
    )
    p.add_argument("--out", type=Path, required=True, help="a new directory outside this repo")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_drop_new_riders)

    p = sub.add_parser(
        "young-leaders",
        help="lines led by a man in his first two years: who wins, he or the second "
        "(keirin-research, JSON)",
    )
    p.add_argument(
        "--period", type=_period, action="append", required=True, metavar="FROM:TO",
        help="days to measure on, both included; repeat it for the halves to compare",
    )  # fmt: skip
    p.add_argument(
        "--found", type=_period, metavar="FROM:TO",
        help="the days the difference was found in, added for its size only",
    )  # fmt: skip
    p.add_argument("--days", type=int, default=224, help="fit on this many days before")
    p.add_argument("--jobs", type=int, default=4, help="processes at a time")
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_young_leaders)

    p = sub.add_parser(
        "front-model",
        help="fit who takes the S from the S counts on the cards and check it (JSON)",
    )
    p.add_argument("--to", type=date.fromisoformat, required=True, help="fit on cards up to here")
    p.add_argument("--check-from", type=date.fromisoformat, required=True)
    p.add_argument("--check-to", type=date.fromisoformat, required=True)
    p.add_argument("--jobs", type=int, default=4, help="months read at a time")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_front_model)

    p = sub.add_parser(
        "line-linkage",
        help="same-line pairs in the top 3 vs a score-only model (keirin-research, JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_line_linkage)

    p = sub.add_parser(
        "chase-break",
        help="followers of a makuri winner finishing outside the top 3 (keirin-research, JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap / permutation resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_chase_break)

    p = sub.add_parser(
        "line-positions",
        help="line position, size, contests and regions vs a score-only model "
        "(keirin-research, JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_line_positions)

    p = sub.add_parser(
        "front-start",
        help="the leading line when it is expected to take the front, in two-line races "
        "(keirin-research, JSON)",
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument(
        "--days", type=int, default=predict.TRAINING_DAYS, help="fit on this many days before"
    )
    p.add_argument("--min-races", type=int, default=predict.MIN_RACES, help="per group")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_front_start)

    p = sub.add_parser(
        "car-order", help="car numbers vs scores and the car-1 effect (keirin-research, JSON)"
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_car_order)

    p = sub.add_parser(
        "car1", help="is car 1 worth anything with the card held the same (keirin-research, JSON)"
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument("--boot", type=int, default=2000, help="bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_car1)

    p = sub.add_parser(
        "weather", help="rain and strong wind: riders and races (keirin-research, JSON)"
    )
    p.add_argument("--date", type=date.fromisoformat, required=True, help="first day")
    p.add_argument("--to", type=date.fromisoformat, required=True, help="last day (inclusive)")
    p.add_argument("--boot", type=int, default=2000, help="shuffles and bootstrap resamples")
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_weather)

    p = sub.add_parser("estimate-deltas", help="estimate tier deltas from a class change")
    p.add_argument("--boundary", type=date.fromisoformat, required=True, help="e.g. 2026-07-01")
    p.add_argument("--min-races", type=int, default=6)
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_estimate_deltas)

    p = sub.add_parser("collect-lines", help="capture upcoming line formations from keirin.jp")
    p.add_argument("--date", type=date.fromisoformat, help="first day (default: today in JST)")
    p.add_argument("--days", type=int, default=2, help="number of days from --date (default: 2)")
    p.add_argument("--min-interval", type=float, default=1.0)
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.add_argument(
        "--watchlist",
        type=Path,
        help="notify matching races of watched riders to Discord (DISCORD_WEBHOOK_URL)",
    )
    p.set_defaults(func=cmd_collect_lines)

    p = sub.add_parser(
        "public-streams",
        help="write today's venue live streams for the public multiviewer (YouTube only)",
    )
    p.add_argument("--out", type=Path, required=True, help="streams.json to write")
    p.set_defaults(func=cmd_public_streams)

    p = sub.add_parser("discord-test", help="send a test message to DISCORD_WEBHOOK_URL")
    p.set_defaults(func=cmd_discord_test)

    p = sub.add_parser(
        "backfill-lines", help="fetch missing line formations of collected races from Oddspark"
    )
    p.add_argument("--since", type=date.fromisoformat, required=True)
    p.add_argument("--budget-minutes", type=float, default=50.0)
    p.add_argument(
        "--min-interval",
        type=float,
        default=lines.ODDSPARK_INTERVAL,
        help="seconds between pages (robots.txt Crawl-delay: 10)",
    )
    p.add_argument("--data-dir", type=Path, default=Path("."))
    p.set_defaults(func=cmd_backfill_lines)

    p = sub.add_parser("blog-sync", help="push changed articles of keirin-blog to Hatena Blog")
    p.add_argument("--repo-dir", type=Path, default=Path("."))
    p.add_argument("--mode", choices=["preview", "publish"], required=True)
    p.add_argument("--base", help="git revision to diff from (default: every article)")
    p.set_defaults(func=cmd_blog_sync)
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
