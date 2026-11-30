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
# 水分日誌 (Water Log) — 日蒸散量 ET₀ 的輸入與結算存檔
# ======================================================================
# 兩張表（惰性建表，舊資料庫升級免遷移）：
#   cwa_obs_log：哨兵每小時記一筆文山站的風速與氣壓。ET₀ 的溫濕度用園區自己的
#                感測器，風速與氣壓園區沒有，只能借測站的；存起來才能算「日平均」。
#   et0_daily ：每日結算後的 ET₀（mm）與當日雨量，供水分收支與乾燥速度校正。
#               一日一筆、寫入後不覆寫（與日彙總同一套冪等語意）。
import datetime
import json
import sqlite3

from config import DB_FILE, TZ_TAIPEI
from logging_setup import logger
from storage.common import STATE_FILE_LOCK

CWA_OBS_RETENTION_DAYS = 45  # 風速/氣壓原始點只為了算日平均，結算後留一個半月備查即可


def _connect():
    """開啟連線並確保兩張表存在（呼叫端須已持有 STATE_FILE_LOCK）。"""
    conn = sqlite3.connect(DB_FILE)
    conn.execute("CREATE TABLE IF NOT EXISTS cwa_obs_log "
                 "(ts TEXT PRIMARY KEY, wind_speed REAL, air_pressure REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS et0_daily "
                 "(date TEXT PRIMARY KEY, et0 REAL, rain_mm REAL, data TEXT)")
    return conn


def record_cwa_obs(obs) -> None:
    """記一筆測站風速／氣壓（兩者皆缺值時略過）。obs 為 fetch_cwa_observation() 的回傳字典。"""
    if not obs:
        return
    wind, pressure = obs.get("wind_speed"), obs.get("air_pressure")
    if wind is None and pressure is None:
        return
    now = datetime.datetime.now(TZ_TAIPEI)
    cutoff = (now - datetime.timedelta(days=CWA_OBS_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with STATE_FILE_LOCK:
            conn = _connect()
            conn.execute("INSERT OR REPLACE INTO cwa_obs_log VALUES (?, ?, ?)",
                         (now.strftime("%Y-%m-%d %H:%M:%S"), wind, pressure))
            conn.execute("DELETE FROM cwa_obs_log WHERE ts < ?", (cutoff,))
            conn.commit()
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️ 寫入測站風速日誌失敗（不影響其餘功能）: {e}")


def wind_pressure_between(start_ts: str, end_ts: str):
    """回傳 [start_ts, end_ts] 區間的 (平均風速, 平均氣壓, 風速筆數)；無資料的項目為 None。"""
    try:
        with STATE_FILE_LOCK:
            conn = _connect()
            row = conn.execute(
                "SELECT AVG(wind_speed), AVG(air_pressure), COUNT(wind_speed) "
                "FROM cwa_obs_log WHERE ts >= ? AND ts <= ?", (start_ts, end_ts)).fetchone()
            conn.close()
        return row[0], row[1], row[2] or 0
    except Exception as e:
        logger.warning(f"⚠️ 查詢測站風速日誌失敗: {e}")
        return None, None, 0


def save_daily_et0(date_str: str, et0: float, rain_mm, data: dict) -> bool:
    """存一筆日 ET₀。該日已有紀錄時不覆寫，回傳 False。"""
    try:
        with STATE_FILE_LOCK:
            conn = _connect()
            cur = conn.execute("INSERT OR IGNORE INTO et0_daily VALUES (?, ?, ?, ?)",
                               (date_str, et0, rain_mm, json.dumps(data, ensure_ascii=False)))
            conn.commit()
            ok = cur.rowcount > 0
            conn.close()
        return ok
    except Exception as e:
        logger.warning(f"⚠️ 寫入日 ET₀ 失敗: {e}")
        return False


def load_daily_et0(n: int = 14) -> list:
    """最近 n 筆日 ET₀，由舊到新：[{date, et0, rain_mm, data}]。rain_mm 為 None 代表當日無雨量紀錄。"""
    try:
        with STATE_FILE_LOCK:
            conn = _connect()
            rows = conn.execute(
                "SELECT date, et0, rain_mm, data FROM et0_daily ORDER BY date DESC LIMIT ?", (n,)).fetchall()
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️ 讀取日 ET₀ 失敗: {e}")
        return []
    out = []
    for d, et0, rain, data in reversed(rows):
        try:
            extra = json.loads(data) if data else {}
        except ValueError:
            extra = {}
        out.append({"date": d, "et0": et0, "rain_mm": rain, "data": extra})
    return out
