"""Score the study, work out bonuses, draw the lottery winner, and run the stats.

Usage:
    python analyze.py DATA_DIR [--prolific-export submissions.csv] [--seed 20261215] [--out results]

DATA_DIR is the folder of .json files DataPipe saved (one per participant).
Files starting with TEST_ are ignored.

Writes to --out (default: results/):
    participants.csv     one row per participant, with exclusion + bonus columns
    trials.csv           one row per grid answered
    bonuses_prolific.txt paste into Prolific "Bulk bonus payment" (<submission ID>,<amount> per line)
    bonuses_review.csv   who gets what, with Prolific IDs, to check before paying
    lottery_draw.txt     how the lottery winner was drawn (reproducible from the seed)
    report.md            descriptive stats + tests
    results.json         every number the paper quotes (no participant IDs; committed)
    fig_correct.{pdf,png}, fig_grids.{pdf,png}   (committed)
"""
import argparse
import json
import warnings
import random
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import statsmodels.api as sm
import statsmodels.formula.api as smf
from scipy import stats
from statsmodels.stats.power import TTestIndPower

warnings.filterwarnings("ignore")  # statsmodels convergence chatter on small samples

FIXED_AMOUNT = 0.25
LOTTERY_AMOUNT = 3.00
COND_ORDER = ["fixed", "lottery"]
COLORS = {"fixed": "#257de0", "lottery": "#f47230"}
INK, MUTED, GRID = "#191919", "#666666", "#e5e5e5"


def load(data_dir: Path):
    rows, trials, skipped = [], [], []
    for f in sorted(data_dir.glob("*.json")):
        if f.name.startswith("TEST_"):
            skipped.append((f.name, "test run"))
            continue
        try:
            d = json.loads(f.read_text())
        except json.JSONDecodeError:
            skipped.append((f.name, "unreadable JSON"))
            continue
        m = d["meta"]
        if m.get("test_run"):
            skipped.append((f.name, "test run"))
            continue
        pid = m.get("prolific_pid") or m["participant_id"]
        rows.append({**{k: v for k, v in m.items() if k != "grid_order"}, "pid": pid, "file": f.name})
        for t in d["trials"]:
            trials.append({"pid": pid, "condition": m["condition"], "file": f.name, **t})
    return pd.DataFrame(rows), pd.DataFrame(trials), skipped


def score(people: pd.DataFrame, trials: pd.DataFrame) -> pd.DataFrame:
    sc = trials[trials.kind == "scored"]
    per = sc.groupby("file").agg(
        n_correct=("correct", "sum"),
        n_grids=("correct", "size"),
        mean_abs_error=("abs_error", "mean"),
        n_timeouts=("timed_out", "sum"),
        n_blank=("answer", lambda s: s.isna().sum()),
        mean_rt_s=("rt_ms", lambda s: s.mean() / 1000),
        tab_hidden=("tab_hidden_count", "sum"),
    )
    att = trials[trials.kind == "attention"].set_index("file")["correct"].rename("attention_pass")
    shown = trials.groupby("file")["correct"].sum().rename("n_correct_shown")
    out = people.merge(per, left_on="file", right_index=True, how="left").merge(
        att, left_on="file", right_index=True, how="left").merge(
        shown, left_on="file", right_index=True, how="left")
    out[["n_correct", "n_correct_shown"]] = out[["n_correct", "n_correct_shown"]].fillna(0).astype(int)
    return out


def apply_exclusions(p: pd.DataFrame) -> pd.DataFrame:
    p = p.sort_values("started_at").copy()
    p["exclusion"] = ""
    dup = p.duplicated("pid", keep="first")
    p.loc[dup, "exclusion"] = "duplicate (kept first attempt)"
    p.loc[(p.exclusion == "") & (p.attention_pass != True), "exclusion"] = "failed attention check"  # noqa: E712
    p.loc[(p.exclusion == "") & (p.n_blank >= 5), "exclusion"] = "5+ blank answers"
    p["included"] = p.exclusion == ""
    return p


def bonuses(p: pd.DataFrame, seed: int, out: Path, submission_ids: dict | None) -> pd.DataFrame:
    """Bonus rule is the one shown to participants: >= threshold correct of ALL grids shown,
    the unannounced attention grid included.
    It applies to everyone who completed the task, including people excluded from analysis."""
    p = p.copy()
    first = ~p.duplicated("pid", keep="first")
    p["bonus_eligible"] = first & (p.n_correct_shown >= p.bonus_threshold)
    p["bonus_usd"] = 0.0
    p.loc[p.bonus_eligible & (p.condition == "fixed"), "bonus_usd"] = FIXED_AMOUNT

    eligible = sorted(p.loc[p.bonus_eligible & (p.condition == "lottery"), "pid"])
    lines = [
        f"Lottery draw for one ${LOTTERY_AMOUNT:.2f} prize",
        f"Seed: {seed}  (fixed in advance; re-run with the same seed to verify)",
        f"Eligible lottery participants ({len(eligible)}), sorted by Prolific ID:",
        *[f"  {e}" for e in eligible],
    ]
    if eligible:
        winner = random.Random(seed).choice(eligible)
        p.loc[(p.pid == winner) & (p.condition == "lottery") & first, "bonus_usd"] = LOTTERY_AMOUNT
        lines.append(f"Winner: {winner}")
    else:
        lines.append("No eligible participants: no prize to pay.")
    (out / "lottery_draw.txt").write_text("\n".join(lines) + "\n")

    # Prolific's bulk bonus form needs SUBMISSION IDs (not participant IDs). Take them from the
    # Prolific export when given; otherwise fall back to SESSION_ID, which the page recorded from the URL.
    pay = p[(p.bonus_usd > 0) & p.prolific_pid.notna()].copy()
    pay["submission_id"] = pay.prolific_pid.map(submission_ids or {}).fillna(pay.session_id)
    pay["submission_id_source"] = np.where(pay.prolific_pid.isin((submission_ids or {}).keys()),
                                           "prolific export", "SESSION_ID from page")
    ok = pay[pay.submission_id.notna()]
    (out / "bonuses_prolific.txt").write_text(
        "".join(f"{r.submission_id},{r.bonus_usd:.2f}\n" for r in ok.itertuples()))
    pay[["prolific_pid", "submission_id", "submission_id_source", "condition", "n_correct_shown", "bonus_usd"]].to_csv(
        out / "bonuses_review.csv", index=False)
    return p


def read_export(export: Path) -> tuple[pd.DataFrame, str | None, str | None]:
    sub = pd.read_csv(export)
    norm = {c: c.strip().lower().replace("_", " ") for c in sub.columns}
    pcol = next((c for c, n in norm.items() if n in ("participant id", "participant", "prolific pid")), None)
    scol = next((c for c, n in norm.items() if n in ("submission id", "session id")), None)
    return sub, pcol, scol


def completed(sub: pd.DataFrame) -> pd.DataFrame:
    """Submissions that finished: returned or timed-out ones are not expected to have data."""
    status = next((c for c in sub.columns if c.strip().lower() == "status"), None)
    return sub if status is None else sub[sub[status].isin(["AWAITING REVIEW", "APPROVED"])]


def cross_check(p: pd.DataFrame, export: Path) -> list[str]:
    sub, col, _ = read_export(export)
    if col is None:
        return [f"Could not find a participant ID column in {export.name}; columns: {list(sub.columns)}"]
    on_prolific = set(completed(sub)[col].astype(str))
    have_data = set(p.prolific_pid.dropna().astype(str))
    msgs = []
    missing = sorted(on_prolific - have_data)
    extra = sorted(have_data - on_prolific)
    if missing:
        msgs.append(f"{len(missing)} Prolific submission(s) with NO data file (review before approving): " + ", ".join(missing))
    if extra:
        msgs.append(f"{len(extra)} data file(s) with no matching Prolific submission: " + ", ".join(extra))
    if not msgs:
        msgs.append("Every Prolific submission has a matching data file.")
    return msgs


def cohens_d(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    if len(a) < 2 or len(b) < 2:
        return float("nan")
    sp = np.sqrt(((len(a) - 1) * a.var(ddof=1) + (len(b) - 1) * b.var(ddof=1)) / (len(a) + len(b) - 2))
    return (b.mean() - a.mean()) / sp if sp > 0 else float("nan")


def fmt_p(x):
    return "p = n/a" if x is None or np.isnan(x) else ("p < 0.001" if x < 0.001 else f"p = {x:.3f}")


def run_stats(p: pd.DataFrame, trials: pd.DataFrame, R: dict) -> list[str]:
    inc = p[p.included]
    t = trials[trials.file.isin(inc.file) & (trials.kind == "scored")].copy()
    t["lottery"] = (t.condition == "lottery").astype(int)
    t["correct_i"] = t.correct.astype(int)
    md = []

    desc = inc.groupby("condition").agg(
        n=("pid", "size"),
        grids_correct_mean=("n_correct", "mean"),
        grids_correct_sd=("n_correct", "std"),
        abs_error_mean=("mean_abs_error", "mean"),
        seconds_per_grid=("mean_rt_s", "mean"),
        timeouts_per_person=("n_timeouts", "mean"),
        bonus_rate=("bonus_eligible", "mean"),
        effort_rating=("effort_rating", "mean"),
        effort_rating_7=("effort_rating", lambda s: (s == 7).mean()),
        comprehension_first_try=("comprehension_attempts", lambda s: (s == 1).mean()),
    ).reindex(COND_ORDER)
    R["conditions"] = desc.round(4).to_dict(orient="index")
    md += ["## Descriptives (included participants)", "", desc.round(2).to_markdown(), ""]

    a = inc.loc[inc.condition == "fixed", "n_correct"]
    b = inc.loc[inc.condition == "lottery", "n_correct"]
    md += ["## Tests", ""]
    T = R.setdefault("tests", {})
    if len(a) >= 2 and len(b) >= 2:
        w = stats.ttest_ind(b, a, equal_var=False)
        ci = w.confidence_interval()
        u = stats.mannwhitneyu(b, a, alternative="two-sided")
        T["grids_correct"] = dict(diff=b.mean() - a.mean(), ci=[ci.low, ci.high], welch_t=w.statistic, p=w.pvalue,
                                  mannwhitney_p=u.pvalue, cohens_d=cohens_d(a, b))
        md.append(f"- Grids correct per person, lottery - fixed: {b.mean() - a.mean():+.2f} "
                  f"[95% CI {ci.low:+.2f}, {ci.high:+.2f}] (Welch t = {w.statistic:.2f}, {fmt_p(w.pvalue)}; "
                  f"Mann-Whitney {fmt_p(u.pvalue)}; Cohen's d = {cohens_d(a, b):.2f})")
        mde = TTestIndPower().solve_power(nobs1=len(a), ratio=len(b) / len(a), alpha=0.05, power=0.8)
        R["power"] = dict(n_fixed=len(a), n_lottery=len(b), mde_d_80=mde)
        md.append(f"- Smallest effect detectable with 80% power at these sizes: d = {mde:.2f}")
        allp = p[~p.duplicated("pid", keep="first")]
        a2, b2 = (allp.loc[allp.condition == c, "n_correct"] for c in COND_ORDER)
        w2 = stats.ttest_ind(b2, a2, equal_var=False)
        T["grids_correct_no_exclusions"] = dict(n=len(allp), diff=b2.mean() - a2.mean(), p=w2.pvalue)
        md.append(f"- Same, without exclusions (first attempts, n = {len(allp)}): "
                  f"{b2.mean() - a2.mean():+.2f} (Welch {fmt_p(w2.pvalue)})")

    def fit(key, label, fn):
        try:
            r = fn()
            coef, pv = r.params["lottery"], r.pvalues["lottery"]
            ci = r.conf_int().loc["lottery"]
            T[key] = dict(coef=coef, ci=[ci[0], ci[1]], p=pv)
            md.append(f"- {label}: lottery coefficient {coef:+.3f} [95% CI {ci[0]:+.3f}, {ci[1]:+.3f}], {fmt_p(pv)}")
        except Exception as e:  # small or degenerate samples
            md.append(f"- {label}: model did not fit ({type(e).__name__}: {e})")

    if t.lottery.nunique() == 2:
        fit("per_grid_correct_gee", "Per-grid correct (logistic GEE, clustered by participant; coefficient is log-odds)",
            lambda: smf.gee("correct_i ~ lottery + C(grid_id)", groups="pid", data=t,
                            family=sm.families.Binomial(), cov_struct=sm.cov_struct.Exchangeable()).fit())
        ans = t[t.abs_error.notna()]
        fit("abs_error_lmm", "Per-grid absolute error (linear mixed model, random intercept per participant)",
            lambda: smf.mixedlm("abs_error ~ lottery + C(grid_id)", ans, groups=ans["pid"]).fit())
        sub = t[~t.timed_out].copy()
        sub["rt_s"] = sub.rt_ms / 1000
        fit("seconds_lmm", "Seconds per grid, grids answered before the timer (linear mixed model)",
            lambda: smf.mixedlm("rt_s ~ lottery + C(grid_id)", sub, groups=sub["pid"]).fit())
        to = t.groupby("condition").timed_out.mean().reindex(COND_ORDER)
        T["timeout_share"] = to.to_dict()
        md.append(f"- Share of grids that hit the time limit: fixed {to['fixed']:.1%}, lottery {to['lottery']:.1%}")
    md.append("")

    wrong = t[t.answer.notna() & ~t.correct]
    rho = stats.spearmanr(inc.mean_rt_s, inc.n_correct)
    by_grid = t.groupby(["correct_answer", "condition"]).agg(
        share_correct=("correct", "mean"), median_s=("rt_ms", lambda s: s.median() / 1000)).reset_index()
    R["grids"] = by_grid.round(4).to_dict(orient="records")
    R["errors"] = dict(
        wrong_answers=len(wrong),
        undercount_share=(wrong.answer < wrong.correct_answer).mean(),
        blank_share=t.answer.isna().mean(),
        time_vs_correct_spearman=dict(rho=rho.statistic, p=rho.pvalue),
        share_correct_easiest=by_grid.loc[by_grid.correct_answer == by_grid.correct_answer.min(), "share_correct"].mean(),
        share_correct_hardest=by_grid.loc[by_grid.correct_answer == by_grid.correct_answer.max(), "share_correct"].mean(),
    )
    md += ["## Errors", "",
           f"- Wrong (non-blank) answers that undercount: {R['errors']['undercount_share']:.0%} of {len(wrong)}",
           f"- Mean seconds per grid vs grids correct, across people: Spearman rho = {rho.statistic:.2f}, {fmt_p(rho.pvalue)}",
           ""]
    return md


def figures(p: pd.DataFrame, trials: pd.DataFrame, out: Path):
    plt.rcParams.update({"font.size": 8, "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": MUTED,
                         "ytick.color": MUTED, "text.color": INK, "axes.spines.top": False, "axes.spines.right": False})
    inc = p[p.included]
    t = trials[trials.file.isin(inc.file) & (trials.kind == "scored")]
    n_scored = t.grid_id.nunique()

    # Included people all passed the attention grid, so it already counts 1 toward the bonus.
    thr = inc.bonus_threshold.iloc[0] - 1
    fig, ax = plt.subplots(figsize=(3.4, 2.1))
    xs = np.arange(0, n_scored + 1)
    for k, c in enumerate(COND_ORDER):
        counts = inc.loc[inc.condition == c, "n_correct"].value_counts().reindex(xs, fill_value=0)
        ax.bar(xs + (k - 0.5) * 0.38, counts.values, width=0.34, label=f"{c} (n={int((inc.condition == c).sum())})",
               color=COLORS[c])
    ax.set_xticks(xs)
    ax.axvline(thr - 0.5, color=MUTED, ls="--", lw=0.8)
    ax.text(thr - 0.4, ax.get_ylim()[1] * 0.95, "bonus", fontsize=7, color=MUTED, va="top")
    ax.set_xlabel(f"Counting grids exactly right (of {n_scored})")
    ax.set_ylabel("Participants")
    ax.yaxis.grid(True, color=GRID, lw=0.5)
    ax.set_axisbelow(True)
    ax.legend(frameon=False, loc="upper left")
    save(fig, out / "fig_correct")

    g = t.groupby(["correct_answer", "condition"]).agg(
        share=("correct", "mean"), sec=("rt_ms", lambda s: s.median() / 1000)).reset_index()
    fig, axes = plt.subplots(1, 2, figsize=(7.0, 2.2))
    for ax, col, label in [(axes[0], "share", "Share counted exactly right"),
                           (axes[1], "sec", "Median seconds on the grid")]:
        for c in COND_ORDER:
            d = g[g.condition == c]
            ax.plot(d.correct_answer, d[col], color=COLORS[c], lw=1.5, marker="o", ms=4, label=c)
            if col == "share":
                ax.annotate(c, (d.correct_answer.iloc[-1], d[col].iloc[-1]), xytext=(4, 0), textcoords="offset points",
                            fontsize=7, color=INK, va="center")
        ax.set_xticks(sorted(g.correct_answer.unique()))
        ax.set_xlabel("Number of 7s in the grid")
        ax.set_ylabel(label)
        ax.yaxis.grid(True, color=GRID, lw=0.5)
        ax.set_axisbelow(True)
    axes[0].set_ylim(0, 1)
    axes[1].set_ylim(0, 25)
    axes[1].axhline(25, color=MUTED, ls="--", lw=0.8)
    axes[1].text(g.correct_answer.min(), 24.3, "time limit", fontsize=7, color=MUTED, va="top")
    axes[0].legend(frameon=False, loc="lower left")
    save(fig, out / "fig_grids")


def save(fig, stem: Path):
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(stem.with_suffix("." + ext), dpi=200)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir", type=Path)
    ap.add_argument("--prolific-export", type=Path)
    ap.add_argument("--seed", type=int, default=20261215,
                    help="lottery seed; state it in the report so the draw can be checked")
    ap.add_argument("--out", type=Path, default=Path("results"))
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    people, trials, skipped = load(args.data_dir)
    if people.empty:
        raise SystemExit(f"No usable data files in {args.data_dir}")
    p = apply_exclusions(score(people, trials))
    submission_ids = None
    if args.prolific_export:
        sub, pcol, scol = read_export(args.prolific_export)
        if pcol and scol:
            submission_ids = dict(zip(sub[pcol].astype(str), sub[scol].astype(str)))
    p = bonuses(p, args.seed, args.out, submission_ids)

    keep = ["pid", "condition", "condition_source", "n_correct", "n_correct_shown", "n_grids", "mean_abs_error",
            "mean_rt_s", "n_timeouts", "n_blank", "attention_pass", "comprehension_attempts", "effort_rating",
            "tab_hidden", "included", "exclusion", "bonus_eligible", "bonus_usd", "started_at", "file", "comment"]
    p[keep].to_csv(args.out / "participants.csv", index=False)
    trials.to_csv(args.out / "trials.csv", index=False)

    first = p[~p.duplicated("pid", keep="first")]
    minutes = (pd.to_datetime(first.finished_at) - pd.to_datetime(first.started_at)).dt.total_seconds() / 60
    R = {"sample": dict(
        files=len(p), people=p.pid.nunique(),
        by_condition=p.groupby("condition").agg(total=("pid", "size"), included=("included", "sum"))
                      .reindex(COND_ORDER).to_dict(orient="index"),
        exclusions=p.loc[~p.included].groupby(["exclusion", "condition"]).size().unstack(fill_value=0)
                    .to_dict(orient="index") if (~p.included).any() else {},
        median_minutes_consent_to_finish=minutes.median())}

    md = ["# Results", ""]
    counts = p.groupby("condition").agg(total=("pid", "size"), included=("included", "sum")).reindex(COND_ORDER)
    md += ["## Sample", "", counts.to_markdown(), ""]
    excl = p.loc[~p.included, "exclusion"].value_counts()
    if len(excl):
        md += ["Exclusions: " + "; ".join(f"{k} ({v})" for k, v in excl.items()), ""]
    if skipped:
        md += [f"Ignored files: {len(skipped)} ({', '.join(sorted(set(r for _, r in skipped)))})", ""]
    if (p.condition_source == "random_fallback").any():
        md += [f"Note: {int((p.condition_source == 'random_fallback').sum())} participant(s) were assigned by "
               "coin flip because DataPipe was unreachable.", ""]
    md += run_stats(p, trials, R)
    paid = p[p.bonus_usd > 0]
    R["bonuses"] = dict(
        eligible=first.groupby("condition").bonus_eligible.sum().reindex(COND_ORDER).astype(int).to_dict(),
        fixed_amount=FIXED_AMOUNT, lottery_amount=LOTTERY_AMOUNT, seed=args.seed, total=paid.bonus_usd.sum())
    md += ["## Bonuses", "",
           f"- Fixed: {int((paid.condition == 'fixed').sum())} x ${FIXED_AMOUNT:.2f}",
           f"- Lottery: {int((paid.condition == 'lottery').sum())} winner(s) x ${LOTTERY_AMOUNT:.2f} "
           f"(seed {args.seed}; see lottery_draw.txt)",
           f"- Total bonuses: ${paid.bonus_usd.sum():.2f} (plus Prolific's fee)", ""]
    if args.prolific_export:
        sub, _, _ = read_export(args.prolific_export)
        norm = {c.strip().lower(): c for c in sub.columns}
        R["prolific"] = {"submissions": len(sub)}
        if "status" in norm:
            R["prolific"]["status"] = sub[norm["status"]].value_counts().to_dict()
        if "time taken" in norm:
            R["prolific"]["median_minutes"] = pd.to_numeric(completed(sub)[norm["time taken"]]).median() / 60
        md += ["## Prolific cross-check", "", *[f"- {m}" for m in cross_check(p, args.prolific_export)], ""]
    (args.out / "report.md").write_text("\n".join(md))
    (args.out / "results.json").write_text(json.dumps(R, indent=2, default=float) + "\n")
    figures(p, trials, args.out)
    print("\n".join(md))
    print(f"\nWrote outputs to {args.out}/")


if __name__ == "__main__":
    main()
