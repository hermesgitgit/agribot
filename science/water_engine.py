# agribot - 自主農務監控 Telegram bot
# Copyright (C) 2026 Hou-ming Huang
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

# ======================================================================
# 水分收支引擎 — 編排 (Water Engine: 日 ET₀ 結算、乾燥速度校正、報告組裝)
# ======================================================================
# 純計算在 science/et0.py（ET₀）與 science/water.py（Kc、ETc、乾燥速度）；
# 本模組負責 I/O：讀日彙總／感測歷史／測站風速，結算每日 ET₀ 存檔，
# 再把「蒸散量」和「土壤含水率」接成一段可以直接拿來判斷灌溉的文字。
#
# 資料來源的取捨：
#   氣溫、濕度 → 園區自己的感測器（就在田裡，比幾公里外的測站準）
#   風速、氣壓 → 文山站（園區沒有），哨兵每小時記一筆取日平均；缺就用 FAO 預設
#   輻射       → 文山站不提供日照時數，由日夜溫差推估（Hargreaves）
#   雨量       → 文山站（園區沒有雨量計）
# 誠實原則：每個數字都帶成色說明；樣本不足就明說、不硬算；土壤濕度實測是最終裁判。
import datetime
import re

from config import DEFAULT_DRY_THRESHOLD, ROOT_ZONE_DEPTH_MM, SENSOR_STALE_HOURS, TZ_TAIPEI
from logging_setup import logger
from science.et0 import calculate_daily_et0
from science.gdd import lookup_crop_info
from science.water import (
    DRYDOWN_MIN_SAMPLES, crop_water_demand, days_until_dry, drydown_coefficient,
    mm_per_pct, theoretical_drydown_pct,
)
from storage.history import query_history_records
from storage.rain import rain_mm_for_date
from storage.state import active_crops, crop_target_gdd, load_state
from storage.summaries import load_all_daily_summaries
from storage.water_log import load_daily_et0, save_daily_et0, wind_pressure_between

ET0_BACKFILL_MAX_DAYS = 30   # 首次上線時回補近 30 天（日彙總永久保存，補得回來）
MIN_TEMP_SAMPLES = 8         # 當日氣溫取樣少於此數，最高／最低溫不可信，不結算
MIN_RH_SAMPLES = 6           # 濕度取樣少於此數，只用平均值、不用極值
RAIN_FREE_MM = 0.5           # 低於此雨量視為「無雨日」，可拿來校正乾燥速度
CALIBRATION_WINDOW_DAYS = 21 # 校正只看近三週：作物階段與季節變了，舊樣本就不適用
_TS_FMT = "%Y-%m-%d %H:%M:%S"


def _num(v):
    """從 '26.5 ℃' 這類字串取出數值；取不到回 None。"""
    m = re.search(r'(-?[0-9]+(?:\.[0-9]+)?)', str(v if v is not None else ""))
    return float(m.group(1)) if m else None


# ----------------------------------------------------------------------
# 每日結算
# ----------------------------------------------------------------------
def _et0_from_summary(date_str: str, summary: dict):
    """由某日的日彙總算 ET₀；資料不足回 None。"""
    at = summary.get("air_temperature") or {}
    if at.get("n", 0) < MIN_TEMP_SAMPLES or at.get("max") is None or at.get("min") is None:
        return None
    ah = summary.get("air_humidity") or {}
    rh_max = rh_min = rh_mean = None
    if ah.get("n", 0) >= MIN_RH_SAMPLES:
        rh_max, rh_min = ah.get("max"), ah.get("min")
    elif ah.get("mean") is not None:
        rh_mean = ah.get("mean")
    wind, pressure, wind_n = wind_pressure_between(date_str + " 00:00:00", date_str + " 23:59:59")
    res = calculate_daily_et0(
        at["max"], at["min"], rh_max=rh_max, rh_min=rh_min, rh_mean=rh_mean,
        wind_10m=wind, pressure_hpa=pressure,
        target_date=datetime.datetime.strptime(date_str, "%Y-%m-%d"))
    if res["et0"] is not None and wind is not None:
        res["quality_note"] = f"風速為文山站 {wind_n} 筆平均；" + res["quality_note"]
    return res


def backfill_daily_et0(max_days: int = ET0_BACKFILL_MAX_DAYS) -> int:
    """
    為「已有日彙總、尚無 ET₀」的日子結算日 ET₀（今天尚未過完，不算）。
    冪等，每日結算與報告組裝前都會呼叫；回傳本次新增筆數。
    """
    summaries = load_all_daily_summaries()
    if not summaries:
        return 0
    today = datetime.datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d")
    done = {r["date"] for r in load_daily_et0(max_days + 10)}
    added = 0
    for date_str in sorted(summaries)[-max_days:]:
        if date_str >= today or date_str in done:
            continue
        res = _et0_from_summary(date_str, summaries[date_str])
        if not res or res["et0"] is None:
            continue
        if save_daily_et0(date_str, res["et0"], rain_mm_for_date(date_str),
                          {"quality": res["quality_note"], "inputs": res["inputs_used"]}):
            added += 1
    if added:
        logger.info(f"💧 [Water Engine] 已結算 {added} 天的日 ET₀。")
    return added


# ----------------------------------------------------------------------
# 即時：近 24 小時
# ----------------------------------------------------------------------
def _recent_records(hours: float = 24.0):
    """近 hours 小時的感測歷史（由舊到新），每筆附上解析後的 datetime。"""
    now = datetime.datetime.now(TZ_TAIPEI)
    out = []
    for rec in query_history_records(limit=400):
        try:
            dt = datetime.datetime.strptime(rec.get("timestamp", ""), _TS_FMT).replace(tzinfo=TZ_TAIPEI)
        except (ValueError, TypeError):
            continue
        if 0 <= (now - dt).total_seconds() <= hours * 3600:
            out.append((dt, rec))
    return out


def rolling_24h_et0():
    """
    以近 24 小時的園區溫濕度算 ET₀（滾動視窗，任何時刻查都代表「過去一整天」）。
    取樣不足 6 筆或跨距不到 12 小時回 None——半天的資料湊不出日夜溫差。
    """
    recs = _recent_records(24.0)
    temps = [(dt, _num(r.get("air_temperature"))) for dt, r in recs]
    temps = [(dt, t) for dt, t in temps if t is not None]
    if len(temps) < 6 or (temps[-1][0] - temps[0][0]).total_seconds() < 12 * 3600:
        return None
    hums = [h for h in (_num(r.get("air_humidity")) for _, r in recs) if h is not None]
    now = datetime.datetime.now(TZ_TAIPEI)
    wind, pressure, wind_n = wind_pressure_between(
        (now - datetime.timedelta(hours=24)).strftime(_TS_FMT), now.strftime(_TS_FMT))
    tvals = [t for _, t in temps]
    res = calculate_daily_et0(
        max(tvals), min(tvals),
        rh_max=max(hums) if len(hums) >= MIN_RH_SAMPLES else None,
        rh_min=min(hums) if len(hums) >= MIN_RH_SAMPLES else None,
        rh_mean=(sum(hums) / len(hums)) if 0 < len(hums) < MIN_RH_SAMPLES else None,
        wind_10m=wind, pressure_hpa=pressure, target_date=now)
    if res["et0"] is not None and wind is not None:
        res["quality_note"] = f"風速為文山站 {wind_n} 筆平均；" + res["quality_note"]
    return res


def latest_soil_moisture():
    """最新一筆土壤含水率與其距今時數：(含水率 %, 幾小時前)；沒有資料回 (None, None)。"""
    now = datetime.datetime.now(TZ_TAIPEI)
    for rec in reversed(query_history_records(limit=10)):
        val = _num(rec.get("soil_humidity"))
        if val is None:
            continue
        try:
            dt = datetime.datetime.strptime(rec.get("timestamp", ""), _TS_FMT).replace(tzinfo=TZ_TAIPEI)
        except (ValueError, TypeError):
            return val, None
        return val, round((now - dt).total_seconds() / 3600.0, 1)
    return None, None


# ----------------------------------------------------------------------
# 乾燥速度的實測校正
# ----------------------------------------------------------------------
def drydown_samples(et0_rows, summaries) -> list:
    """
    從連續兩天都無雨的日子，取出 (ET₀, 土壤含水率日均值的降幅) 樣本。
    雨量不明（None）的日子不收——沒辦法排除下雨，就不能當校正依據。
    降幅 ≤ 0（有澆水）的樣本由 drydown_coefficient 自行濾掉。
    """
    by_date = {r["date"]: r for r in et0_rows}
    out = []
    for date_str in sorted(by_date):
        cur = by_date[date_str]
        prev_str = (datetime.datetime.strptime(date_str, "%Y-%m-%d")
                    - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        prev = by_date.get(prev_str)
        if not prev:
            continue
        if any(r["rain_mm"] is None or r["rain_mm"] >= RAIN_FREE_MM for r in (prev, cur)):
            continue
        s_cur = (summaries.get(date_str) or {}).get("soil_humidity") or {}
        s_prev = (summaries.get(prev_str) or {}).get("soil_humidity") or {}
        if s_cur.get("mean") is None or s_prev.get("mean") is None:
            continue
        # 兩天的日均值相減，對應的大約是「前一天後半＋當天前半」的耗水，故 ET₀ 取兩天平均
        out.append(((prev["et0"] + cur["et0"]) / 2.0, s_prev["mean"] - s_cur["mean"]))
    return out


# ----------------------------------------------------------------------
# 報告組裝
# ----------------------------------------------------------------------
def crop_demands(state, et0_mm) -> list:
    """各在種作物的 [{crop, stage, kc, etc}]（ETc = ET₀ × Kc，Kc 由 GDD 進度推得）。"""
    out = []
    for crop in active_crops(state):
        cd = state.get("crops", {}).get(crop, {})
        _, info = lookup_crop_info(crop)
        r = crop_water_demand(crop, cd.get("accumulated_gdd", 0.0),
                              crop_target_gdd(state, crop, info), et0_mm)
        out.append({"crop": crop, "stage": r["stage"], "kc": r["kc"], "etc": r["etc"]})
    return out


def _md(date_str: str) -> str:
    return f"{int(date_str[5:7])}/{int(date_str[8:10])}"


def build_water_report(today_rain_mm=None) -> str:
    """
    組出【💧 水分收支】段落：近期 ET₀、各作物需水、乾燥速度（理論＋實測校正）、
    以及「不下雨不澆水的話，幾天後跌破乾燥警戒」。供定時報告、/et0 與 AI 工具共用。
    today_rain_mm：呼叫端若手上有文山站今日雨量可傳入，僅作顯示。
    """
    try:
        backfill_daily_et0()
    except Exception as e:
        logger.warning(f"⚠️ [Water Engine] 回補日 ET₀ 失敗（續用現有資料）: {e}")

    now = datetime.datetime.now(TZ_TAIPEI)
    rows = load_daily_et0(CALIBRATION_WINDOW_DAYS + 1)
    live = rolling_24h_et0()
    lines = ["【💧 水分收支（系統內部計算：蒸散量 × 土壤含水率）】"]

    # 1) 近期 ET₀
    if live and live["et0"] is not None:
        lines.append(f"- 近 24 小時參考蒸散量 ET₀ ≈ {live['et0']} mm（{live['quality_note']}）")
    else:
        lines.append("- 近 24 小時 ET₀：園區溫濕度取樣不足（少於 6 筆或跨距不到 12 小時），暫不估算。")
    fresh_cutoff = (now - datetime.timedelta(days=4)).strftime("%Y-%m-%d")
    recent = [r for r in rows if r["date"] >= fresh_cutoff][-3:]
    if recent:
        parts = []
        for r in recent:
            rain = "雨量不明" if r["rain_mm"] is None else f"雨 {r['rain_mm']} mm"
            parts.append(f"{_md(r['date'])} {r['et0']} mm（{rain}）")
        lines.append("- 已結算的日 ET₀：" + "｜".join(parts))
    if today_rain_mm is not None:
        lines.append(f"- 文山站今日雨量：{today_rain_mm} mm")

    # 參考耗水速度：優先用近 3 日已結算的平均（整天資料、最穩），沒有才用近 24 小時
    if recent:
        et0_ref = round(sum(r["et0"] for r in recent) / len(recent), 2)
        ref_label = f"近 {len(recent)} 日平均"
    elif live and live["et0"] is not None:
        et0_ref, ref_label = live["et0"], "近 24 小時"
    else:
        lines.append("（尚無足夠資料估算耗水速度；每日 00:05 結算後會開始累積。灌溉請先依土壤濕度實測判斷。）")
        return "\n".join(lines)
    lines.append(f"- 估算用的參考 ET₀：{et0_ref} mm/日（{ref_label}）")

    # 2) 各作物需水
    state = load_state()
    demands = crop_demands(state, et0_ref)
    if demands:
        lines.append("- 各作物需水 ETc（= ET₀ × 作物係數 Kc，Kc 由 GDD 推估的生長階段決定；1 mm ＝ 每平方公尺 1 公升）：")
        for d in demands:
            lines.append(f"  · {d['crop']}：{d['stage']}、Kc≈{d['kc']} → 約 {d['etc']} mm/日")
        etc_ref = max(d["etc"] for d in demands)
    else:
        etc_ref = et0_ref
        lines.append("- 目前沒有在種作物，以下以 ET₀ 本身估算（裸地實際蒸發通常更少）。")

    # 3) 乾燥速度：理論值＋實測校正
    theory = theoretical_drydown_pct(etc_ref, ROOT_ZONE_DEPTH_MM)
    lines.append(f"- 乾燥速度（理論）：含水率每日約下降 {theory} 個百分點"
                 f"（ETc {etc_ref} mm ÷ 根區深度 {int(ROOT_ZONE_DEPTH_MM)} mm）")
    rate, rate_label = theory, "理論值"
    try:
        coef = drydown_coefficient(drydown_samples(rows, load_all_daily_summaries()))
    except Exception as e:
        logger.warning(f"⚠️ [Water Engine] 乾燥速度校正失敗: {e}")
        coef = None
    if coef:
        rate = round(coef["k"] * et0_ref, 2)
        rate_label = "實測校正值"
        lines.append(f"- 乾燥速度（實測校正）：含水率每日約下降 {rate} 個百分點"
                     f"（近三週 {coef['n']} 個無雨日樣本，每 1 mm ET₀ 實際掉 {coef['k']} 個百分點）")
        if theory and (rate > theory * 3 or rate < theory / 3):
            lines.append("  ⚠️ 實測與理論差了三倍以上：可能是探針深度、排水或期間有澆水所致，兩個數字都只能當參考。")
    else:
        lines.append(f"- 乾燥速度（實測校正）：無雨日樣本不足 {DRYDOWN_MIN_SAMPLES} 個，暫時只有理論值。")

    # 4) 接上土壤含水率
    theta, age_h = latest_soil_moisture()
    dry = state.get("dry_threshold", DEFAULT_DRY_THRESHOLD)
    if theta is None:
        lines.append("- 目前沒有土壤含水率讀數，無法估算幾天後變乾。")
    elif age_h is not None and age_h > SENSOR_STALE_HOURS:
        lines.append(f"- 土壤含水率最後讀數 {theta}% 已是 {age_h} 小時前，感測器可能離線，不拿舊值推估。")
    else:
        days = days_until_dry(theta, dry, rate)
        if days == 0.0:
            lines.append(f"- 目前土壤含水率 {theta}%，已低於乾燥警戒 {dry}%。")
        elif days is None:
            lines.append(f"- 目前土壤含水率 {theta}%、乾燥警戒 {dry}%；耗水速度趨近於零，短期內不會變乾。")
        elif days > 14:
            lines.append(f"- 目前土壤含水率 {theta}%、乾燥警戒 {dry}%：照{rate_label}，兩週內不會跌破警戒。")
        else:
            lines.append(f"- 目前土壤含水率 {theta}%、乾燥警戒 {dry}%：若不下雨也不澆水，"
                         f"照{rate_label}約 {days} 天後跌破警戒。")
    lines.append(f"- 水量換算：把根區含水率拉高 1 個百分點約需 {mm_per_pct(ROOT_ZONE_DEPTH_MM)} mm 的水"
                 f"（每平方公尺 {mm_per_pct(ROOT_ZONE_DEPTH_MM)} 公升）。")
    lines.append("（註：以上皆為估算——氣溫濕度取自園區感測器，風速雨量借文山站，輻射由日夜溫差推估；"
                 "土壤濕度實測仍是最終裁判。）")
    return "\n".join(lines)
