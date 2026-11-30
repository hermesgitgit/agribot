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
# 設定中心 (Config)
# ======================================================================
# 集中管理：環境變數（API 金鑰與敏感資訊）、資料檔路徑、CWA 測站參數、
# 台北時區等跨模組共用常數。零內部依賴（只允許 import logging_setup），
# 是整個依賴圖的最底層葉子。
import datetime
import os
import sys

from logging_setup import logger

# ----------------------------------------------------------------------
# API 金鑰與敏感資訊自動載入區 (雲端環境變數版)
# ----------------------------------------------------------------------
AGRI_API_KEY = os.getenv("AGRI_API_KEY")
AGRI_SUID = os.getenv("AGRI_SUID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY")  # 報告備援（Gemini 壅塞時改打 NVIDIA），選填
AGRI_USERNAME = os.getenv("AGRI_USERNAME")
AGRI_PASSWORD = os.getenv("AGRI_PASSWORD")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

if not all([GEMINI_API_KEY, AGRI_API_KEY, AGRI_SUID, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID]):
    logger.error("❌ 錯誤：有環境變數未設定！分享檔案時，請確保啟動環境已帶入以下全數變數：")
    logger.error("GEMINI_API_KEY, AGRI_API_KEY, AGRI_SUID, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID")
    sys.exit(1)

# 外部死人開關（選用，如 healthchecks.io 的 ping 網址），未設定則跳過外部 ping
HEARTBEAT_URL = os.getenv("HEARTBEAT_URL")

# ----------------------------------------------------------------------
# Hermes Agent 橋接端點（選用）：讓同一台 NAS 上的 Hermes 容器可以把農務問題
# 轉給本系統的既有 AI 對話邏輯處理，答案原文回傳（不經 Telegram）。
# 未設定 BRIDGE_SHARED_SECRET 時端點停用（bridge/server.py 會直接跳過啟動）。
# ----------------------------------------------------------------------
BRIDGE_SHARED_SECRET = os.getenv("BRIDGE_SHARED_SECRET", "").strip()
BRIDGE_PORT = int(os.getenv("BRIDGE_PORT", "8765"))

# ----------------------------------------------------------------------
# CWA 氣象開放資料 API 設定（觀測資料 O-A0001-001）
# ----------------------------------------------------------------------
# 用於取得博嘉國小（文山站）的即時實測氣象，作為 ET₀ 虛擬感測器的輸入。
# 授權碼一律由環境變數帶入，不寫死於程式（換碼免改碼、分享不外洩）。
CWA_API_KEY = os.getenv("CWA_API_KEY", "").strip()
CWA_STATION_ID = "C0AC80"        # 文山站（博嘉國小，海拔約 40m，木柵路四段）
CWA_STATION_NAME = "文山(博嘉國小)"
CWA_STATION_LAT = 25.0024        # 緯度（ET₀ 輻射計算需要）
CWA_STATION_LON = 121.5757
CWA_OBS_API = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001"
# 警特報（2026-10-23 加）：一週預報的文字永遠不會出現「颱風」「豪雨特報」，那是另外兩個資料集——
# W-C0033-001 各縣市生效中天氣警特報、W-C0034-005 颱風消息與警報。颱風天 bot 曾因此說「沒有颱風」。
CWA_HAZARD_API = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/W-C0033-001"
CWA_TYPHOON_API = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/W-C0034-005"
CWA_HAZARD_LOCATION = "臺北市"      # 警特報以縣市為單位（文山區屬臺北市）

# ----------------------------------------------------------------------
# 土壤濕度警戒門檻（體積含水率 %，非 0~100 的相對濕度）
# ----------------------------------------------------------------------
# 阿龜探針報的「土壤含水率」是體積含水率：水佔土壤體積的比例。土壤顆粒本身
# 佔去一半以上體積，所以孔隙全部灌滿水（完全飽和）也只有約 40~50%（砂土低、
# 黏土高），排掉重力水後能穩定留住的「田間容水量」更只有約 15~35%。
# 舊版積水門檻預設 80 在物理上永遠碰不到，等於沒有積水警報；現改為 40，
# 並把合法上限收到 60（超過即拒絕），避免再出現無意義的門檻。
DEFAULT_DRY_THRESHOLD = 30.0   # 乾燥警戒：低於即告警（新 state 的預設值）
DEFAULT_WET_THRESHOLD = 40.0   # 積水警戒：高於即告警（接近壤土飽和、根部開始缺氧）
WET_THRESHOLD_MAX = 60.0       # 積水門檻合法上限：體積含水率不可能超過此值

# ----------------------------------------------------------------------
# 根區深度（mm）—— 把「蒸散掉幾公釐的水」換算成「土壤含水率掉幾 %」
# ----------------------------------------------------------------------
# 含水率是體積比，所以根區深度 D mm 的土層，每蒸散 1 mm 的水，含水率下降 100/D 個百分點；
# 反過來，要把含水率拉高 1% 需要 D/100 mm 的水（1 mm ＝ 每平方公尺 1 公升）。
# 葉菜類根系多集中在表層 20 公分，預設 200；深根作物或探針埋得深可用環境變數調整。
# 這只是理論換算的起點——系統會拿無雨日的實測下降幅度回頭校正（見 science/water_engine.py）。
try:
    ROOT_ZONE_DEPTH_MM = float(os.getenv("ROOT_ZONE_DEPTH_MM", "200"))
    if not 50.0 <= ROOT_ZONE_DEPTH_MM <= 1000.0:
        raise ValueError
except ValueError:
    ROOT_ZONE_DEPTH_MM = 200.0

# ----------------------------------------------------------------------
# 感測資料新鮮度門檻（小時）—— 2026-11-02 審查修正 B（A2）
# ----------------------------------------------------------------------
# 阿龜閘道的上傳節奏：realtime 端點回 10 分鐘間隔的近期點，hourly-history 每小時一點；
# 哨兵每小時巡檢一次。取「較粗的那個來源（每小時）」的 3 倍 ＝ 3 小時：漏傳一兩次上行
# 不算離線（閘道偶發漏傳是常態），連續三小時沒新資料才判定感測器停止更新。
# 超過門檻：最新一筆仍會回傳但標 stale=True，prompt 前加「已 N 小時未更新」、
# 哨兵不拿舊值發乾旱／積水／鹽害警報、改發一次「感測器離線」健康警示。
SENSOR_STALE_HOURS = 3.0

# ----------------------------------------------------------------------
# 資料檔路徑（NAS volume 掛載於 /app/data）
# ----------------------------------------------------------------------
DATA_DIR = "/app/data"
STATE_FILE = os.path.join(DATA_DIR, "state.json")
EVENTS_FILE = os.path.join(DATA_DIR, "events.json")
DB_FILE = os.path.join(DATA_DIR, "agriweather.db")
DAILY_SUMMARY_FILE = os.path.join(DATA_DIR, "daily_summary.json")  # 舊版 JSON，僅供啟動遷移
PREDICTIONS_FILE = os.path.join(DATA_DIR, "predictions.json")
HEARTBEAT_FILE = os.path.join(DATA_DIR, "heartbeat.json")
TELEGRAM_OFFSET_FILE = os.path.join(DATA_DIR, "telegram_offset.json")
PHOTO_DIR = os.path.join(DATA_DIR, "photos")
KNOWLEDGE_DB_FILE = os.path.join(DATA_DIR, "knowledge.db")  # 農業部出版品知識庫（離線建置後放入）
LAST_PUSH_FILE = os.path.join(DATA_DIR, "last_push.json")   # 最近一次主動推播摘要（供對話腦知悉推播腦說過什麼）
HERMES_OUTBOX_DIR = os.path.join(DATA_DIR, "hermes_outbox") # 主動推播的轉發信箱（Hermes 掛載讀取後刪除；agribot 只寫不讀）

# 全系統一律以台北時區運作，不受容器內部 OS 時區偏差影響
TZ_TAIPEI = datetime.timezone(datetime.timedelta(hours=8))


def now_taipei() -> datetime.datetime:
    """目前的台北時間（aware datetime）。"""
    return datetime.datetime.now(TZ_TAIPEI)


def redact(text) -> str:
    """
    遮罩字串中的敏感金鑰（Telegram token、API 金鑰、密碼、心跳網址）。
    requests/urllib 的例外訊息常內嵌完整請求 URL，而 Telegram bot token
    就嵌在 URL 路徑中（/bot<TOKEN>/...）——凡是「把例外原文寫進日誌
    或發給使用者」的地方，都必須先經過本函式，防止秘密落盤至
    /app/data/logs/ 長期留存。
    """
    s = str(text)
    # 2026-11-02 審查修正：AGRI_SUID 也會嵌在阿龜請求 URL 裡，一併遮罩
    for secret in (TELEGRAM_TOKEN, GEMINI_API_KEY, NVIDIA_API_KEY, AGRI_PASSWORD, AGRI_API_KEY, AGRI_SUID, CWA_API_KEY, HEARTBEAT_URL, BRIDGE_SHARED_SECRET):
        if secret:
            s = s.replace(secret, "***")
    return s
