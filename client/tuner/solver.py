from __future__ import annotations


def step_for(mbps: float) -> int:
    return 10 if mbps >= 100.0 else 5


def round_step(mbps: float, min_mbps: int = 10, max_mbps: int = 1000) -> int:
    step = step_for(mbps)
    rounded = int(round(mbps / step) * step)
    return max(min_mbps, min(max_mbps, rounded))


def pick_factor(isp: dict, srv: dict) -> tuple[float, str]:
    isp_loss = isp["loss_pct"]
    isp_jit = isp["jitter_ms"] or 0.0
    srv_loss = srv["loss_pct"]

    if isp_loss > 5.0 or srv_loss > 20.0:
        return 1.10, "high-loss"
    if isp_loss >= 1.0 or isp_jit >= 15.0:
        return 1.25, "noisy"
    return 1.15, "clean"


def dir_score(speed: float, bloat: float | None, bloat_limit: float) -> float:
    if speed <= 0:
        return 0.0
    b = bloat if bloat is not None else 0.0
    if b > bloat_limit:
        return speed * 0.65
    if b > bloat_limit * 0.75:
        return speed * 0.90
    return speed


def next_dir_target(
    history: list[tuple[int, float, float | None, float]],
    bbr_speed: float,
    bbr_bloat: float,
    bloat_limit: float,
    min_mbps: int,
    max_mbps: int,
    hard_cap: int | None = None,
) -> tuple[int, bool]:
    upper = min(max_mbps, hard_cap) if hard_cap is not None else max_mbps
    tested_vals = {h[0] for h in history}

    # pick best tested setting
    best = max(history, key=lambda h: h[3])
    best_set = best[0]
    step = step_for(best_set)

    def clamp(val: int) -> int:
        return max(min_mbps, min(upper, val))

    if len(history) == 1:
        cur_set, cur_spd, cur_bloat, _ = history[0]
        if cur_bloat is not None and cur_bloat > bloat_limit:
            nxt = clamp(cur_set - step)
        elif cur_spd < bbr_speed * 0.98 or cur_spd >= cur_set * 0.85:
            nxt = clamp(cur_set + step)
        elif cur_bloat is not None and cur_bloat > max(250.0, bbr_bloat * 1.5):
            nxt = clamp(cur_set - step)
        else:
            nxt = clamp(cur_set + step)
        return nxt, (nxt in tested_vals)

    # bracket both sides
    low_cand = clamp(best_set - step)
    high_cand = clamp(best_set + step)
    low_tested = (low_cand in tested_vals) or (best_set <= min_mbps)
    high_tested = (high_cand in tested_vals) or (best_set >= upper)

    if low_tested and high_tested:
        return best_set, True

    last_set, _, last_bloat, last_sc = history[-1]
    prev_set, _, _, prev_sc = history[-2]

    # keep moving if improving
    if last_set == best_set and (last_bloat is None or last_bloat <= bloat_limit) and last_sc > prev_sc * 1.02:
        direction = 1 if last_set > prev_set else -1
        nxt = clamp(best_set + direction * step)
        if nxt not in tested_vals:
            return nxt, False

    # test missing bracket side
    if not high_tested and last_set >= best_set:
        return high_cand, False
    if not low_tested:
        return low_cand, False
    if not high_tested:
        return high_cand, False
    return best_set, True


def is_bracketed(history: list[tuple[int, float, float | None, float]], min_mbps: int, max_mbps: int) -> bool:
    if not history:
        return False
    best_set = max(history, key=lambda h: h[3])[0]
    vals = {h[0] for h in history}
    has_low = any(v < best_set for v in vals) or best_set <= min_mbps
    has_high = any(v > best_set for v in vals) or best_set >= max_mbps
    return has_low and has_high


def detect_dl_plateau(history: list[tuple[int, float, float | None, float]]) -> bool:
    if len(history) < 3:
        return False
    ordered = sorted(history, key=lambda h: h[0])
    top3 = ordered[-3:]
    speeds = [h[1] for h in top3]
    bloats = [h[2] for h in top3 if h[2] is not None]
    if not bloats or max(bloats) > 80.0:
        return False
    span = (max(speeds) - min(speeds)) / max(speeds) if max(speeds) > 0 else 1.0
    return span < 0.03


def recommend_mode(best: dict, bbr: dict, isp_loss_pct: float) -> tuple[str, str]:
    best_healthy = (not best["dl_overshoot"]) and (not best["ul_overshoot"])
    dl_gain = (best["dl_avg"] / bbr["dl_avg"]) if bbr["dl_avg"] > 0 else 1.0
    ul_gain = (best["ul_avg"] / bbr["ul_avg"]) if bbr["ul_avg"] > 0 else 1.0

    lower_bloat = (
        (
            best["dl_bloat_ms"] is not None
            and bbr["dl_bloat_ms"] is not None
            and best["dl_bloat_ms"] < bbr["dl_bloat_ms"] * 0.70
        )
        or (
            best["ul_bloat_ms"] is not None
            and bbr["ul_bloat_ms"] is not None
            and best["ul_bloat_ms"] < bbr["ul_bloat_ms"] * 0.70
        )
    ) and dl_gain >= 0.96 and ul_gain >= 0.94

    prefer_brutal = best_healthy and (
        (dl_gain >= 1.03 and ul_gain >= 0.92)
        or (ul_gain >= 1.05 and dl_gain >= 0.96)
        or (isp_loss_pct >= 1.0 and dl_gain >= 0.98)
        or lower_bloat
    )

    if prefer_brutal:
        if dl_gain >= 1.03:
            return "brutal", f"+{(dl_gain - 1.0) * 100:.1f}% DL vs BBR within bloat limits"
        if ul_gain >= 1.05:
            return "brutal", f"+{(ul_gain - 1.0) * 100:.1f}% UL vs BBR within bloat limits"
        if lower_bloat:
            return "brutal", "lower bufferbloat at similar throughput"
        return "brutal", f"lossy path ({isp_loss_pct:.1f}% loss)"
    return "bbr", "matched or beat Brutal on speed and bufferbloat"
