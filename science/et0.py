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
# ET₀ 蒸發散 — 純計算核心 (Science: FAO-56 Penman-Monteith)
# ======================================================================
# 主要入口 calculate_daily_et0()：以「整天」的最高／最低溫、濕度極值、平均風速
# 推算日參考蒸散量 ET₀（FAO-56 的日尺度算法）。calculate_et0() 是舊的單點快照版，
# 保留給門面與舊呼叫端。
# 誠實原則：輻射優先用日照時數（Angström-Prescott），沒有就用日夜溫差推估
# （Hargreaves，FAO-56 式 50）；回傳值一律標注數據成色（哪些是實測、哪些經推估），
# 不營造「精確的錯覺」。
# 本模組為純函數：資料由呼叫端傳入（I/O 編排在 science/water_engine.py）。
#
# 2026-12-01：文山站（O-A0001-001 自動站）實際上不回傳日照時數，舊版因此永遠走
# 「0.16 × Ra × 0.7」這條粗估——輻射只有晴空的一成多，ET₀ 系統性偏低。改為 Hargreaves。
import datetime
import math

from config import CWA_STATION_LAT, TZ_TAIPEI


def safe_float(v):
    """將 CWA 數值轉 float；無效標記（-99/-990 等）回傳 None。"""
    try:
        f = float(v)
        return None if f <= -90 else f
    except (TypeError, ValueError):
        return None


def _saturation_vapour_pressure(t_c):
    """飽和水氣壓 es (kPa)，FAO-56 式 11。"""
    return 0.6108 * math.exp((17.27 * t_c) / (t_c + 237.3))


# 測站海拔（m）：文山站約 40 m，用於晴空輻射 Rso 與缺氣壓時的標準氣壓
STATION_ALTITUDE_M = 40.0
# Hargreaves 輻射係數 kRs（FAO-56 式 50）：內陸 0.16、沿海 0.19；台北盆地取內陸值
HARGREAVES_KRS = 0.16
# 沒有日照時數、也沒有日夜溫差可用時的假設：日照率 n/N = 0.5（半晴半陰）
_ASSUMED_SUN_FRACTION = 0.5


def _extraterrestrial(target_date):
    """地球外輻射 Ra (MJ/m²/day) 與最大可能日照時數 N（依緯度與日序，FAO-56 式 21~34）。"""
    lat_rad = math.radians(CWA_STATION_LAT)
    J = target_date.timetuple().tm_yday
    dr = 1 + 0.033 * math.cos(2 * math.pi / 365 * J)
    decl = 0.409 * math.sin(2 * math.pi / 365 * J - 1.39)
    ws = math.acos(max(-1.0, min(1.0, -math.tan(lat_rad) * math.tan(decl))))
    Ra = (24 * 60 / math.pi) * 0.0820 * dr * (
        ws * math.sin(lat_rad) * math.sin(decl) +
        math.cos(lat_rad) * math.cos(decl) * math.sin(ws))
    return Ra, 24 / math.pi * ws


def _solar_radiation(Ra, N, Rso, sunshine_hours, t_range, notes):
    """
    太陽輻射 Rs (MJ/m²/day)，依可用資料擇一：
    日照時數（Angström-Prescott）→ 日夜溫差（Hargreaves）→ 假設日照率 0.5。
    """
    if sunshine_hours is not None:
        notes.append(f"輻射由日照時數 {sunshine_hours}hr 經 Angström 轉換")
        return (0.25 + 0.50 * min(max(sunshine_hours, 0.0) / N, 1.0)) * Ra
    if t_range is not None and t_range > 0:
        notes.append(f"無日照時數，輻射由日夜溫差 {round(t_range, 1)}℃ 推估（Hargreaves）")
        return min(HARGREAVES_KRS * math.sqrt(t_range) * Ra, Rso)
    notes.append("無日照時數與日夜溫差，輻射以日照率 0.5 假設（不確定性高）")
    return (0.25 + 0.50 * _ASSUMED_SUN_FRACTION) * Ra


def _wind_at_2m(wind_10m, notes):
    """CWA 風速觀測高度約 10m，PM 式需 2m 高風速（FAO-56 對數風廓線，式 47）。"""
    if wind_10m is None:
        notes.append("風速缺值，採 FAO 全球平均 2 m/s")
        return 2.0
    return wind_10m * 4.87 / math.log(67.8 * 10.0 - 5.42)


def _standard_pressure_kpa():
    """由海拔估標準氣壓 (kPa)，FAO-56 式 7。"""
    return 101.3 * ((293 - 0.0065 * STATION_ALTITUDE_M) / 293) ** 5.26


def calculate_daily_et0(t_max, t_min, rh_max=None, rh_min=None, rh_mean=None,
                        wind_10m=None, pressure_hpa=None, sunshine_hours=None,
                        target_date=None) -> dict:
    """
    FAO-56 Penman-Monteith 日尺度 ET₀ (mm/day)：輸入是「一整天」的統計量。
    - t_max / t_min：當日最高、最低氣溫（℃），必填。
    - 濕度擇一：rh_max＋rh_min（最佳，式 17）、rh_mean（式 19）；都沒有時假設露點≈最低溫。
    - wind_10m：10m 高的日平均風速 (m/s)，缺則用 2 m/s。
    - pressure_hpa：日平均氣壓，缺則由海拔估。
    - sunshine_hours：當日日照時數，缺則由日夜溫差推估輻射。
    回傳 {et0, quality_note, inputs_used}；氣溫缺值時 et0 為 None。
    """
    if target_date is None:
        target_date = datetime.datetime.now(TZ_TAIPEI)
    if t_max is None or t_min is None:
        return {"et0": None, "quality_note": "缺當日最高／最低氣溫，無法計算 ET₀。", "inputs_used": {}}
    if t_min > t_max:
        t_max, t_min = t_min, t_max

    notes = []
    t_mean = (t_max + t_min) / 2.0
    e_tmax = _saturation_vapour_pressure(t_max)
    e_tmin = _saturation_vapour_pressure(t_min)
    es = (e_tmax + e_tmin) / 2.0

    if rh_max is not None and rh_min is not None:
        ea = (e_tmin * rh_max / 100.0 + e_tmax * rh_min / 100.0) / 2.0
    elif rh_mean is not None:
        ea = es * rh_mean / 100.0
        notes.append("濕度僅有日平均值")
    else:
        ea = e_tmin
        notes.append("濕度缺值，假設露點≈最低溫（不確定性高）")
    ea = min(ea, es)

    u2 = _wind_at_2m(wind_10m, notes)
    p_kpa = pressure_hpa / 10.0 if pressure_hpa else _standard_pressure_kpa()
    delta = 4098 * _saturation_vapour_pressure(t_mean) / ((t_mean + 237.3) ** 2)
    gamma = 0.000665 * p_kpa

    Ra, N = _extraterrestrial(target_date)
    Rso = (0.75 + 2e-5 * STATION_ALTITUDE_M) * Ra
    Rs = _solar_radiation(Ra, N, Rso, sunshine_hours, t_max - t_min, notes)

    Rns = (1 - 0.23) * Rs          # 反照率 0.23
    sigma = 4.903e-9
    tk4 = ((t_max + 273.16) ** 4 + (t_min + 273.16) ** 4) / 2.0
    Rnl = sigma * tk4 * (0.34 - 0.14 * math.sqrt(ea)) * (1.35 * min(Rs / Rso, 1.0) - 0.35)
    Rn = Rns - Rnl                 # 日尺度土壤熱通量 G 近似為 0

    numerator = 0.408 * delta * Rn + gamma * (900 / (t_mean + 273)) * u2 * (es - ea)
    et0 = round(max(0.0, numerator / (delta + gamma * (1 + 0.34 * u2))), 2)

    return {
        "et0": et0,
        "quality_note": "；".join(notes) if notes else "輸入齊全",
        "inputs_used": {
            "最高溫": t_max, "最低溫": t_min,
            "濕度": (f"{rh_min}~{rh_max}%" if rh_max is not None and rh_min is not None
                     else (f"平均 {rh_mean}%" if rh_mean is not None else None)),
            "風速2m": round(u2, 2), "日照時數": sunshine_hours,
            "輻射Rs": round(Rs, 1),
        },
    }


def calculate_et0(obs: dict, target_date=None) -> dict:
    """
    舊版單點快照：拿「某一刻」的觀測（fetch_cwa_observation() 的回傳字典）當整天來算。
    清晨查與中午查會差很多，僅供門面與舊呼叫端相容；報告一律改用 calculate_daily_et0()。
    回傳 {et0, quality_note, inputs_used}；氣溫或濕度缺值時 et0 為 None。
    """
    t = obs.get("air_temperature")
    rh = obs.get("relative_humidity")
    if t is None or rh is None:
        return {"et0": None,
                "quality_note": "氣溫或濕度缺值，無法計算 ET₀。",
                "inputs_used": obs}
    res = calculate_daily_et0(
        t, t, rh_mean=rh, wind_10m=obs.get("wind_speed"),
        pressure_hpa=obs.get("air_pressure"),
        sunshine_hours=obs.get("sunshine_duration"), target_date=target_date)
    res["quality_note"] = "單一時刻觀測（非全日統計）；" + res["quality_note"]
    return res
