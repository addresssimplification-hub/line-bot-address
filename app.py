ddfimport os
import re
import json
import threading
import urllib.request
import urllib.error
from functools import lru_cache
from datetime import datetime
from zoneinfo import ZoneInfo
from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage

app = Flask(__name__)

LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")

# AI 影子分析：預設關閉，不影響正式 LINE 回覆。
AI_SHADOW_MODE = os.getenv("AI_SHADOW_MODE", "0") == "1"
AI_SHADOW_ALWAYS = os.getenv("AI_SHADOW_ALWAYS", "0") == "1"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "").strip()

line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)

BOT_VERSION = "v4.3.0-shadow"
GROUP_ID = "C68622c8e7215bffc165b1f657c148b4e"


def notify_startup():
    """
    同一個 Render 容器、同一版本只送一次啟動通知。
    Gunicorn worker 重載/多 worker import 不再重複通知。
    新部署/新容器仍會正常通知。
    """
    sentinel = f"/tmp/line_bot_startup_{BOT_VERSION}.lock"

    try:
        fd = os.open(
            sentinel,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600
        )
        os.close(fd)
    except FileExistsError:
        return
    except Exception as e:
        # Sentinel 建立失敗時，不因通知功能影響 Bot 本體。
        print("Startup sentinel error:", e)
        return

    try:
        now = datetime.now(ZoneInfo("Asia/Taipei")).strftime("%Y-%m-%d %H:%M:%S")
        line_bot_api.push_message(
            GROUP_ID,
            TextSendMessage(
                text=f"系統已啟動 ✅\nCC專屬助理已上線 ✅\n有任何問題請洽CC北鼻✅\n版本：{BOT_VERSION}\n時間：{now}"
            )
        )
    except Exception as e:
        # 若通知真的失敗，移除 sentinel，下一次 worker 啟動可再嘗試。
        try:
            os.remove(sentinel)
        except OSError:
            pass
        print("Startup notify error:", e)





# ============================================================
# v3.6.0 MASTER FEATURE MANIFEST
#
# 1. 日期：
#    年/月/日、月/日、日期9/13、單日 23 / 23號、今天/今日/當日、
#    明天、同日隱藏。
# 2. 時間：
#    HH:MM、四碼 0500/2300、AM/PM、0600pm、
#    中文時段、幾點/幾點半/幾點30、等等2、今日/明天、
#    航班抵達時間、±10分鐘隱藏。
# 3. 地址：
#    縣市/郵遞區號/里/鄰清理、行政區補全、反向地址、
#    多行地址、地標+地址、單字上/下、emoji標籤、多上車/多下車、
#    無標籤 A/到/B、同一行黏標籤。
# 4. 人數：
#    數字/中文數字、2大2小、一般單 5+ 才顯示、
#    不自動加價、明確 +100 才保留。
# 5. 行李：
#    行李：3、範圍 2-3、吋/寸 * 數量、×/x/*、機場單顯示。
# 6. 機場：
#    接機/送機、航班、T1/T2/航廈、機場關鍵字自動判斷。
# 7. 車型：
#    七座/7座/七人座與加價，不能誤當乘客人數。
# 8. 備註：
#    ✅格式、空值/電話/固定模板/提醒文字排除、金額後黏備註。
# 9. 金額：
#    💰/$/＄/固定/錢/收/元；裸四碼優先當時間。
# 10. 代駕：
#    代駕預約辨識並帶到第一、第二、第四則。
# 11. 多訊息回覆：
#    完整單、上車單、取消單、有時間才回 *HH:MM。
# 12. 效能：
#    normalize_text cache + 每張單 parse_booking_data 只解析一次。
# ============================================================

# ============================================================
# v3.1.0 Parser
# 流程：正規化 → 欄位解析 → 地址合併/清理 → 商業規則 → 固定輸出
# ============================================================

NOISE_PATTERNS = [
    r"^[‼️!！\s]*麻煩填寫完整地址",
    r"^[‼️!！\s]*麻煩完整地址提供",
    r"^[‼️!！\s]*麻煩提供正確電話",
    r"^[‼️!！\s]*麻煩.*完整地址.*電話.*提供",
    r"^[‼️!！\s]*電話.*未提供.*不派車",
    r"^💟?精采派車預約💟?$",
    r"^✠.*新多元服務.*✠$",
    r"^[—\-_=＝＿_─]{3,}$",
]

PHONE_LABELS = (
    "手機", "手機號碼", "電話", "TEL", "Tel", "tel",
    "連絡電話", "聯絡電話"
)

NOTE_LABELS = ("其他備註", "其他備注", "備註", "備注")

PICKUP_LABELS = (
    "第一個上車點", "第二個上車點", "第三個上車點",
    "上🚘",
    "第二上車", "第三上車",
    "⬆️上車地址", "⬆上車地址",
    "⬆️上車地點", "⬆上車地點",
    "⬆️上車地", "⬆上車地",
    "⬆️上車", "⬆上車",
    "⬆️上車點", "⬆上車點", "上車點",
    "上車地址", "上車地點", "上車地", "上車",
    "⬆️位置", "⬆位置", "出發地", "出發", "起點", "起",
    "🔺上車", "⬆️", "⬆", "🔺", "上"
)

DROPOFF_LABELS = (
    "第一個下車點", "第二個下車點", "第三個下車點",
    "第一下車地址", "第二下車地址", "第三下車地址",
    "第一下車", "第二下車", "第三下車",
    "下🚘",
    "⬇️下車地址", "⬇下車地址",
    "⬇️下車地點", "⬇下車地點",
    "⬇️下車地", "⬇下車地",
    "⬇️下車", "⬇下車",
    "⬇️下車點", "⬇下車點", "下車點",
    "下車地址", "下車地點", "下車地", "下車",
    "到達", "終點", "目的地", "目地", "目的●", "目的",
    "🔻下車", "⬇️", "⬇", "🔽", "🔻", "下"
)

FIELD_PREFIXES = (
    "叫車日期", "日期", "時間", "上車時間",
    "人數", "乘坐人數", "乘車人數",
    "行李數量", "行李數", "行李箱", "行李",
    "航班", "航班編號", "航班號碼",
    "接機／送機", "接機/送機",
    "Line匿稱", "Line暱稱", "Line名字", "LINE名字", "姓名", "名字", "車款",
    *PHONE_LABELS, *NOTE_LABELS
)


@lru_cache(maxsize=256)
def normalize_text(text):
    """統一解析標點，並拆開常見黏欄位與上下車標籤。"""
    t = (
        text.replace("\u3000", " ")
            .replace("：", ":")
            .replace("；", ":")
            .replace("／", "/")
    )

    # 模板常在每個欄位前加 ✖️ / ❌ / ⌚️ 等裝飾。
    # 只在後面確定是訂單欄位時移除，避免影響一般文字。
    field_after_icon = (
        r"(?:叫車日期|日期|時間|上車時間|預約|"
        r"上車地址|上車地點|上車地|上車|"
        r"下車地址|下車地點|下車地|下車|"
        r"人數|乘坐人數|乘車人數|乘客人數|"
        r"手機|手機號碼|電話|TEL|連絡電話|聯絡電話|"
        r"行李數量|行李數|行李箱|行李|"
        r"備註|備注|其他備註|其他備注|車款|姓名|名字)"
    )
    t = re.sub(
        rf"(?m)^\s*(?:✖️?|❌|⌚️?|☑️?|☒|⭕️?|🔸|🔹|▪️?|▫️?)\s*(?={field_after_icon}\s*:)",
        "",
        t
    )

    t = re.sub(
        r"[。．]\s*(?=(?:叫車日期|日期|時間|人數|乘坐人數|乘車人數|"
        r"手機|手機號碼|電話|TEL|連絡電話|聯絡電話|"
        r"行李數量|行李數|行李箱|備註|備注|其他備註|其他備注|"
        r"車款|姓名|名字|Line名字|LINE名字)\s*:)",
        "\n", t, flags=re.I
    )

    t = re.sub(
        r"(?<=[號巷弄路街區市廈口）)])\s*(?=(?:目的地|目地)\s*:)",
        "\n", t
    )

    t = re.sub(
        r"(?<!^)(?=(?:⬆️?上車點|⬇️?下車點|🔺上車|🔻下車|🔽下車|上🚘|下🚘))",
        "\n", t, flags=re.M
    )
    return t

def is_noise_line(line):
    s = line.strip()
    if not s:
        return False
    return any(re.search(p, s, re.I) for p in NOISE_PATTERNS)


def is_booking_text(text):
    keywords = [
        "上車", "下車", "上車地", "下車地", "上車地點", "下車地點",
        "⬆️", "⬆", "🔽", "🔺", "🔻", "出發", "出發地", "起點", "到達", "終點",
        "目的", "目地", "日期", "叫車日期", "時間", "預約", "代駕",
        "人數", "乘坐人數", "乘車人數",
        "機場", "桃機", "航廈", "接機", "送機", "航班",
        "行李", "💰", "$", "＄", "固定"
    ]
    if any(k in text for k in keywords):
        return True

    if re.search(r"(?m)^\s*(?:上|下)(?:🚘)?\s*[:：]", text):
        return True

    t = normalize_text(text)

    if re.search(r"(?m)^\s*\d{1,2}[/-]\d{1,2}\s+\d{1,2}:\d{2}", t):
        return True

    if re.search(r"(?m)^\s*\d{1,2}:\d{2}\s*$", t):
        return True

    return False


def strip_label(line, labels):
    s = line.strip()

    for label in sorted(labels, key=len, reverse=True):
        if not s.startswith(label):
            continue

        rest = s[len(label):]

        # 單字標籤特別處理：
        # 允許「上信義區松仁路88號」這種直接接地址的格式，
        # 但不能把「下午5:20」誤認成「下 + 地址」。
        if label in {"上", "下", "起"} and rest:
            if re.match(r"^[\s:：；●]", rest):
                pass
            else:
                if label == "下" and rest.startswith("午"):
                    continue

                if not looks_like_address(rest):
                    continue

        rest = re.sub(r"^\s*[:：；●]?\s*", "", rest)
        return True, rest.strip()

    return False, s

def looks_like_address(value):
    s = value.strip()
    if not s or is_noise_line(s):
        return False

    # 排除明顯非地址欄位/數值
    if re.match(r"^(?:\d+\s*人|\d+\s*(?:個|件|箱)?\s*行李|💰?\s*\d+\s*元?)$", s):
        return False
    if re.match(r"^\d{1,2}:\d{2}$", normalize_text(s)):
        return False

    if re.search(r"(路|街|巷|弄|號|區|鄉|鎮|市|村|里|機場|航廈|桃機|車站|飯店|酒店|旅館|汽車旅館|大樓|巷口|門口)", s):
        return True

    if re.search(r"(拉麵|餐廳|KTV|百貨|醫院|學校|夜市|捷運|高鐵|錢櫃)", s, re.I):
        return True

    # 常用裸地名
    return s in {
        "士林", "信義", "板橋", "新莊", "三重", "中和", "永和",
        "土城", "樹林", "汐止", "新店", "淡水", "內湖", "南港",
        "北投", "萬華", "桃園", "中壢"
    }


def looks_like_address_fragment(value):
    """已在地址區塊裡時，允許比較短的續行片段。"""
    s = value.strip()
    if not s or is_noise_line(s):
        return False
    if s.startswith(("(", "（")) and s.endswith((")", "）")):
        return True
    if re.match(r"^-?\d[\d\-]*$", s):
        return False
    if re.match(r"^\d+\s*(?:人|行李|元)$", s):
        return False
    if re.match(r"^-\d+", s):  # 斷行電話，例如 -959
        return False
    return bool(re.search(r"(路|街|巷|弄|號|區|鄉|鎮|市|里|村|口|門口|航廈|機場)", s))



def reorder_reversed_address(addr):
    """
    A) 民德路清穗里中和區新北市235 -> 新北市中和區清穗里民德路235
    B) 民德路234號清穗里中和區新北市235 -> 新北市中和區清穗里民德路234號
    """
    s = addr.strip()

    # B：前半已有明確門牌，尾端三碼視為郵遞區號
    m = re.fullmatch(
        r"(?P<road>.+?\d+(?:-\d+)?號)"
        r"(?P<village>[^號\d]{1,8}里)"
        r"(?P<district>[^里\d]{1,4}區)"
        r"(?P<city>台北市|臺北市|新北市|桃園市)"
        r"(?P<postal>\d{3})",
        s
    )
    if m:
        return (
            f"{m.group('city')}{m.group('district')}"
            f"{m.group('village')}{m.group('road')}"
        )

    # A：原本沒有「號」，最後數字視為地址號碼
    m = re.fullmatch(
        r"(?P<road>.+?(?:路|街|大道)(?:[一二三四五六七八九十0-9]+段)?)"
        r"(?P<village>[^號\d]{1,8}里)"
        r"(?P<district>[^里\d]{1,4}區)"
        r"(?P<city>台北市|臺北市|新北市|桃園市)"
        r"(?P<number>\d+(?:-\d+)?)",
        s
    )
    if m:
        return (
            f"{m.group('city')}{m.group('district')}"
            f"{m.group('village')}{m.group('road')}{m.group('number')}"
        )

    return s


def clean_address(addr):
    """
    v4.1 地址統一規則：
    1. 上下車共用同一套地址清理。
    2. 移除台北市/臺北市、新北市、桃園市；其他縣市保留。
    3. 移除最前方 3~6 碼郵遞區號。
    4. 保留區/鄉/鎮/市等行政區，但移除其後的里、鄰。
    5. 保留既有的安全行政區補「區」功能。
    """
    s = reorder_reversed_address(addr.strip())
    s = re.sub(r"^[：:；●\s]+", "", s)
    landmark_prefix = ""

    # 多點編號；「2號」不能被當成編號 2 + 號
    s = re.sub(
        r"^(?:\(加?\d+\)|（加?\d+）|[①②③④⑤⑥⑦⑧⑨⑩]|\d+[.、]|"
        r"[1-9](?=[\u4e00-\u9fff])(?!號))\s*",
        "",
        s
    )

    # 前面若是英文地標名稱，後面才接正式地址，保留地標
    m = re.search(
        r"(台灣|臺灣|台北市|臺北市|新北市|桃園市|"
        r"基隆市|新竹市|新竹縣|苗栗縣|台中市|臺中市|彰化縣|"
        r"南投縣|雲林縣|嘉義市|嘉義縣|台南市|臺南市|"
        r"高雄市|屏東縣|宜蘭縣|花蓮縣|台東縣|臺東縣)",
        s
    )
    if m and m.start() > 0:
        prefix = s[:m.start()].strip()
        if re.fullmatch(r"[\d\s]{1,8}", prefix) or re.fullmatch(r"\d{3,6}", prefix):
            s = s[m.start():]
        elif re.search(r"[A-Za-z]", prefix):
            landmark_prefix = re.sub(r"\s+", " ", prefix).strip()
            s = s[m.start():]

    # 郵遞區號：必須先刪，避免 108臺北市... 留下 108
    s = re.sub(r"^\d{3,6}(?=[\u4e00-\u9fff])", "", s)

    # 國名
    s = re.sub(r"^(?:台灣|臺灣)", "", s)

    # 只刪使用者指定的三個直轄市
    s = re.sub(r"^(?:台北市|臺北市|新北市|桃園市|北市)", "", s)

    # 裸「台北 / 臺北 / 新北 / 桃園」只有在後面確定接行政區時才移除
    s = re.sub(
        r"^(?:台北|臺北|新北)(?=[\u4e00-\u9fff]{1,4}(?:區|鄉|鎮|市))",
        "",
        s
    )

    known_districts = (
        "中山|松山|大同|萬華|信義|內湖|南港|士林|北投|文山|中正|大安|"
        "板橋|新莊|三重|中和|永和|土城|樹林|汐止|蘆洲|泰山|林口|淡水|"
        "新店|五股|深坑|三峽|鶯歌|瑞芳|金山|萬里|中壢|平鎮|八德|龜山|"
        "蘆竹|大溪|楊梅|龍潭|大園|觀音|新屋|桃園"
    )

    # 桃園中壢區 -> 中壢區；桃園區本身保留
    s = re.sub(rf"^桃園(?=(?:(?:{known_districts})區))", "", s)

    # 連續兩個行政區時保留後者：桃園區龍潭區 -> 龍潭區
    m = re.match(
        rf"^(?P<first>(?:{known_districts})區)(?P<second>(?:{known_districts})區)(?P<rest>.*)$",
        s
    )
    if m:
        s = m.group("second") + m.group("rest")

    # 「市新莊區」之類殘字
    s = re.sub(rf"^市(?=(?:{known_districts})區)", "", s)

    # 行政區/鄉/鎮/市後面的「XX里 + XX鄰」移除
    s = re.sub(
        r"(?<=[區鄉鎮市])[\u4e00-\u9fff]{1,8}里(?:\d{1,3}鄰)?",
        "",
        s
    )
    # 獨立殘留鄰
    s = re.sub(r"(?<=[區鄉鎮市])\d{1,3}鄰", "", s)

    # 若地址中間出現「XX里15鄰」也移除，但不碰路街名稱
    s = re.sub(
        r"(?<=[區鄉鎮市])[\u4e00-\u9fff]{1,8}里",
        "",
        s
    )
    s = re.sub(r"(?<=[區鄉鎮市])\d{1,3}鄰", "", s)

    # 航廈
    s = re.sub(r"(第一|第二)航(?!廈)", r"\1航廈", s)
    if re.fullmatch(r"第一航廈", s):
        s = "桃園第一航廈"
    elif re.fullmatch(r"第二航廈", s):
        s = "桃園第二航廈"
    elif re.fullmatch(r"(?i:T1)", s):
        s = "桃園第一航廈"
    elif re.fullmatch(r"(?i:T2)", s):
        s = "桃園第二航廈"

    # 常見行政區省略「區」：只在後面明顯接地址時補
    districts = [
        "中山", "松山", "大同", "萬華", "信義", "內湖", "南港", "士林",
        "北投", "文山", "中正", "大安", "板橋", "新莊", "三重", "中和",
        "永和", "土城", "樹林", "汐止", "蘆洲", "泰山", "林口", "淡水",
        "新店", "五股", "深坑", "三峽", "鶯歌", "瑞芳", "金山", "萬里",
        "中壢", "平鎮", "八德", "龜山", "蘆竹", "大溪", "楊梅", "龍潭",
        "大園", "觀音", "新屋"
    ]
    for d in sorted(districts, key=len, reverse=True):
        if s.startswith(d) and not s.startswith(d + "區"):
            tail = s[len(d):]
            # 中山北路 / 中正路等是路名，不補區
            if (
                tail
                and not re.match(
                    r"^(?:路|街|巷|弄|東路|西路|南路|北路|"
                    r"東街|西街|南街|北街)",
                    tail
                )
                and re.search(r"(路|街|巷|弄|號)", tail)
                and not re.search(r"(拉麵|餐廳|KTV|百貨|醫院|學校|夜市|捷運)", s)
            ):
                s = d + "區" + tail
            break

    # 地址尾端誤黏「上車/下車」
    if re.search(r"(路|街|巷|弄|號|航廈|機場|旅館|飯店|社區)", s):
        s = re.sub(r"(?:上車|下車|地址|地點)$", "", s)

    s = re.sub(r"\s+", "", s)

    if landmark_prefix:
        return f"{landmark_prefix} {s.strip()}".strip()
    return s.strip()



def parse_date(text):
    t = normalize_text(text)
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    date_label = r"(?:叫車日期|日期)(?:\s*\([^)]*\)|\s*（[^）]*）)?"

    # 明天可寫在日期或時間欄
    if re.search(r"(?:時間|上車時間|日期|叫車日期)\s*:?[^\n]*明天", t):
        from datetime import timedelta
        d = now + timedelta(days=1)
        return f"{d.month}/{d.day}"

    if re.search(
        rf"{date_label}\s*:?\s*(?:當日免填|今日免填|今天|今日|當日|現在|立即|馬上|立刻)",
        t
    ):
        return ""

    m = re.search(rf"{date_label}\s*:?\s*(\d{{4}})[/-](\d{{1,2}})[/-](\d{{1,2}})", t)
    if m:
        month, day = int(m.group(2)), int(m.group(3))
        if (month, day) == (now.month, now.day):
            return ""
        return f"{month}/{day}"

    m = re.search(rf"{date_label}\s*:?\s*(\d{{1,2}})[/-](\d{{1,2}})", t)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if (month, day) == (now.month, now.day):
            return ""
        return f"{month}/{day}"

    # 舊版功能：日期：23 / 日期23號 / 日期23日
    m = re.search(rf"{date_label}\s*:?\s*(\d{{1,2}})\s*(?:號|日)?(?:\s|$)", t)
    if m:
        day = int(m.group(1))
        if 1 <= day <= 31:
            if day == now.day:
                return ""
            return f"{now.month}/{day}"

    # 9/13早上 10:15分
    m = re.search(
        r"(?m)^\s*(\d{1,2})[/-](\d{1,2})(?=\s*(?:凌晨|早上|上午|中午|下午|晚上))",
        t
    )
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if (month, day) == (now.month, now.day):
            return ""
        return f"{month}/{day}"

    # 8/30 TG634
    m = re.search(
        r"(?m)^\s*(\d{1,2})[/-](\d{1,2})(?=\s+(?:[A-Za-z]{1,3}\d{2,4}|\d[A-Za-z]\d{2,4})\b)",
        t, re.I
    )
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if (month, day) == (now.month, now.day):
            return ""
        return f"{month}/{day}"

    # 8/26 03:30 / 8/9 2200
    m = re.search(
        r"(?m)^\s*(\d{1,2})[/-](\d{1,2})(?=\s+(?:\d{1,2}:\d{2}|\d{4})\b)",
        t
    )
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if (month, day) == (now.month, now.day):
            return ""
        return f"{month}/{day}"

    return ""

def convert_time(period, hour, minute):
    if period in ("下午", "晚上") and hour < 12:
        hour += 12
    elif period == "中午" and hour < 12:
        hour += 12
    elif period == "凌晨" and hour == 12:
        hour = 0
    return hour, minute


def nearest_ambiguous_hour(hour):
    from datetime import timedelta
    now = datetime.now(ZoneInfo("Asia/Taipei"))

    if hour == 12:
        choices = [0, 12]
    elif 1 <= hour <= 11:
        choices = [hour, hour + 12]
    else:
        return hour

    candidates = []
    for h in choices:
        dt = now.replace(hour=h, minute=0, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        candidates.append(dt)

    return min(candidates).hour



def _booking_target_datetime(text, hour, minute):
    """建立預約時間；明確日期優先，否則以今天/最近時刻判斷。"""
    from datetime import timedelta

    t = normalize_text(text)
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    target_date = now.date()
    explicit_date = False
    date_label = r"(?:叫車日期|日期)(?:\s*\([^)]*\)|\s*（[^）]*）)?"

    if re.search(r"(?:時間|上車時間|日期|叫車日期)\s*:?[^\n]*明天", t):
        target_date = (now + timedelta(days=1)).date()
        explicit_date = True

    m = re.search(
        rf"{date_label}\s*:?\s*(\d{{4}})[/-](\d{{1,2}})[/-](\d{{1,2}})",
        t
    )
    if m:
        try:
            target_date = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
            explicit_date = True
        except ValueError:
            pass
    else:
        m = re.search(
            rf"{date_label}\s*:?\s*(\d{{1,2}})[/-](\d{{1,2}})",
            t
        )

        if not m:
            m = re.search(
                r"(?m)^\s*(\d{1,2})[/-](\d{1,2})"
                r"(?=\s*(?:(?:凌晨|早上|上午|中午|下午|晚上)\s*)?"
                r"\d{1,2}(?::\d{2}|點)|\s+(?:\d{4}|[A-Za-z]{1,3}\d{2,4}))",
                t
            )

        if m:
            month, day = int(m.group(1)), int(m.group(2))
            year = now.year
            if now.month == 12 and month == 1:
                year += 1
            elif now.month == 1 and month == 12:
                year -= 1
            try:
                target_date = datetime(year, month, day).date()
                explicit_date = True
            except ValueError:
                pass
        else:
            # 日期：23 / 日期23號
            m = re.search(rf"{date_label}\s*:?\s*(\d{{1,2}})\s*(?:號|日)?(?:\s|$)", t)
            if m:
                day = int(m.group(1))
                try:
                    target_date = datetime(now.year, now.month, day).date()
                    explicit_date = True
                except ValueError:
                    pass

    target = datetime(
        target_date.year, target_date.month, target_date.day,
        hour, minute, tzinfo=ZoneInfo("Asia/Taipei")
    )

    has_today_word = bool(re.search(r"(?:時間\s*:?\s*)?(?:今日|今天|當日)", t))
    if not explicit_date and not has_today_word:
        if target < now and (now - target).total_seconds() > 10 * 60:
            if now.hour >= 18 and hour <= 6:
                target += timedelta(days=1)

    return target


def format_time_with_10min_rule(text, hour, minute):
    """
    與現在時間前後 10 分鐘內（含）不顯示。
    例如現在 01:15：01:10、01:20 都隱藏。
    """
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    target = _booking_target_datetime(text, hour, minute)
    diff = abs((target - now).total_seconds()) / 60

    if diff <= 10:
        return ""
    return f"{hour:02d}:{minute:02d}"


def parse_time(text):
    t = normalize_text(text)
    label = r"(?:時間|上車時間)(?:\s*\([^)]*\)|\s*（[^）]*）)?"

    # 空白 / 即時
    if re.search(
        rf"(?m)^{label}\s*:\s*(?:現在|即時免填|現在免填|立即|馬上|立刻|24H|24h|全天|全天候)?\s*$",
        t
    ):
        return ""

    # 上車時間若其實填地址，不當成時間
    m = re.search(r"(?m)^上車時間\s*:\s*(.+)$", t)
    if m and looks_like_address(m.group(1)):
        pass

    # 明天早上11點30 / 明天下午3點 / 明天晚上8點半
    m = re.search(
        rf"{label}\s*:\s*明天\s*(凌晨|早上|上午|中午|下午|晚上)?\s*"
        rf"(\d{{1,2}})\s*點\s*(?:(\d{{1,2}})\s*分?|半)?",
        t
    )
    if m:
        period = m.group(1) or ""
        raw_hour = int(m.group(2))
        minute = 30 if ("半" in m.group(0) and m.group(3) is None) else int(m.group(3) or 0)
        hour, minute = convert_time(period, raw_hour, minute)
        return format_time_with_10min_rule(t, hour, minute)

    # 9/13早上 10:15分
    m = re.search(
        r"(?m)^\s*\d{1,2}[/-]\d{1,2}\s*"
        r"(凌晨|早上|上午|中午|下午|晚上)?\s*"
        r"(\d{1,2})[:.](\d{2})\s*分?\s*$",
        t
    )
    if m:
        hour, minute = convert_time(m.group(1) or "", int(m.group(2)), int(m.group(3)))
        return format_time_with_10min_rule(t, hour, minute)

    # 極簡格式：預約2:20 / 預約 2:20
    m = re.search(r"(?m)^\s*預約\s*(\d{1,2})[:：.](\d{2})\s*$", t)
    if m:
        raw_hour, minute = int(m.group(1)), int(m.group(2))
        if 0 <= raw_hour <= 23 and 0 <= minute <= 59:
            hour = nearest_ambiguous_hour(raw_hour) if raw_hour <= 12 else raw_hour
            return format_time_with_10min_rule(t, hour, minute)

    # 今日凌晨02:00 / 今日下午3:20
    m = re.search(
        rf"{label}\s*:\s*今日\s*(凌晨|早上|上午|中午|下午|晚上)?\s*(\d{{1,2}})[:.](\d{{2}})",
        t
    )
    if m:
        hour, minute = convert_time(m.group(1) or "", int(m.group(2)), int(m.group(3)))
        return format_time_with_10min_rule(t, hour, minute)

    # 預約1:05
    m = re.search(r"預約\s*:?\s*(\d{1,2})[:.](\d{2})", t)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return format_time_with_10min_rule(t, hour, minute)

    # 等等2. / 等等2點 / 等2點
    m = re.search(
        rf"(?m)^{label}\s*:\s*(?:等等?|待會(?:兒)?)\s*(\d{{1,2}})\s*(?:點|[.。])?\s*$",
        t
    )
    if m:
        raw = int(m.group(1))
        hour = nearest_ambiguous_hour(raw) if 1 <= raw <= 12 else raw
        if 0 <= hour <= 23:
            return format_time_with_10min_rule(t, hour, 0)

    # 飛機抵達上午01:30 / 航班抵達凌晨02:20 / 抵達晚上9:40
    m = re.search(
        rf"{label}\s*:\s*(?:飛機抵達|航班抵達|抵達)?\s*"
        rf"(凌晨|早上|上午|中午|下午|晚上)?\s*(\d{{1,2}})[:.](\d{{2}})",
        t
    )
    if m:
        hour, minute = convert_time(m.group(1) or "", int(m.group(2)), int(m.group(3)))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return format_time_with_10min_rule(t, hour, minute)

    # 無欄位標籤：下午5:20
    m = re.search(
        r"(?m)^\s*(凌晨|早上|上午|中午|下午|晚上)\s*(\d{1,2})[:.](\d{2})\s*$",
        t
    )
    if m:
        hour, minute = convert_time(m.group(1), int(m.group(2)), int(m.group(3)))
        return format_time_with_10min_rule(t, hour, minute)

    # 上午/下午/凌晨 + HH:MM
    m = re.search(
        rf"{label}\s*:\s*(凌晨|早上|上午|中午|下午|晚上)?\s*(\d{{1,2}})[:.](\d{{2}})",
        t
    )
    if m:
        hour, minute = convert_time(m.group(1) or "", int(m.group(2)), int(m.group(3)))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return format_time_with_10min_rule(t, hour, minute)

    # 上午/下午 + 幾點 / 幾點30 / 幾點半
    m = re.search(
        rf"{label}\s*:\s*(凌晨|早上|上午|中午|下午|晚上)?\s*"
        rf"(\d{{1,2}})\s*點\s*(?:(\d{{1,2}})\s*分?|半)?",
        t
    )
    if m:
        period = m.group(1) or ""
        raw = int(m.group(2))
        minute = 30 if ("半" in m.group(0) and m.group(3) is None) else int(m.group(3) or 0)
        if period:
            hour, minute = convert_time(period, raw, minute)
        else:
            hour = nearest_ambiguous_hour(raw)
        return format_time_with_10min_rule(t, hour, minute)

    # 08:35pm
    m = re.search(rf"{label}\s*:\s*(\d{{1,2}})[:.](\d{{2}})\s*(am|pm)", t, re.I)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        ap = m.group(3).lower()
        if ap == "pm" and hour < 12:
            hour += 12
        elif ap == "am" and hour == 12:
            hour = 0
        return format_time_with_10min_rule(t, hour, minute)

    # 舊版功能：0600pm / 0530am / 0600 pm
    m = re.search(rf"{label}\s*:\s*(\d{{1,2}})(\d{{2}})\s*(am|pm)\b", t, re.I)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        ap = m.group(3).lower()
        if ap == "pm" and hour < 12:
            hour += 12
        elif ap == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return format_time_with_10min_rule(t, hour, minute)

    # 0500 / 1830
    m = re.search(rf"{label}\s*:\s*(\d{{2}})(\d{{2}})\b", t)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return format_time_with_10min_rule(t, hour, minute)

    # 極簡：8/26 03:30 ...
    m = re.search(r"(?m)^\s*\d{1,2}[/-]\d{1,2}\s+(\d{1,2})[:.](\d{2})\b", t)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        return format_time_with_10min_rule(t, hour, minute)

    # 極簡：8/9 2200
    m = re.search(r"(?m)^\s*\d{1,2}[/-]\d{1,2}\s+(\d{2})(\d{2})\b", t)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        return format_time_with_10min_rule(t, hour, minute)

    # 單獨一行 0500 / 1830 / 2300
    m = re.search(r"(?m)^\s*(\d{2})(\d{2})\s*$", t)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return format_time_with_10min_rule(t, hour, minute)

    # 單獨一行 04:30
    m = re.search(r"(?m)^\s*(\d{1,2})[:.](\d{2})\s*$", t)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return format_time_with_10min_rule(t, hour, minute)

    return ""


def parse_price(text):
    """
    金額必須有明確金額提示。
    純四碼（如 2300）優先視為時間，不當金額。
    """
    t = normalize_text(text)
    patterns = [
        r"固定\s*💰?\s*(\d+)",
        r"💰\s*(\d+)",
        r"[$＄]\s*(\d+)",
        r"(?m)^\s*錢\s*:?\s*(\d+)\s*$",
        r"(?m)^\s*收\s*:?\s*(\d+)\s*$",
        r"(?m)^\s*(\d{3,5})\s*元\s*$",
    ]
    for p in patterns:
        m = re.search(p, t)
        if m:
            return f"💰{m.group(1)}"
    return ""

def chinese_num_to_int(s):
    mapping = {
        "零": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4,
        "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10
    }
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, b = s.split("十", 1)
        return mapping.get(a, 1) * 10 + mapping.get(b, 0)
    return mapping.get(s, 0)



def parse_people_count(text):
    t = normalize_text(text)

    # 欄位內容整段抓出來，支援：5 / 5人 / 2大2小 / 二大二小
    m = re.search(
        r"(?m)^(?:人數|乘坐人數|乘車人數|乘客人數)\s*:\s*([^\n]*)$",
        t
    )
    if m:
        raw = m.group(1).strip()

        mixed = re.findall(
            r"([0-9一二兩三四五六七八九十]+)\s*(?:大|小)",
            raw
        )
        if mixed:
            n = sum(chinese_num_to_int(x) for x in mixed)
            return n if 0 < n <= 20 else 0

        m2 = re.search(r"([0-9一二兩三四五六七八九十]+)\s*(?:人)?", raw)
        if m2:
            n = chinese_num_to_int(m2.group(1))
            return n if 0 < n <= 20 else 0

    # 2大2小（無欄位標籤）
    mixed = re.findall(
        r"([0-9一二兩三四五六七八九十]+)\s*(?:大|小)",
        t
    )
    if len(mixed) >= 2:
        n = sum(chinese_num_to_int(x) for x in mixed)
        if 0 < n <= 20:
            return n

    # 一般 3人
    m = re.search(r"([0-9一二兩三四五六七八九十]+)\s*人", t)
    if m:
        n = chinese_num_to_int(m.group(1))
        return n if 0 < n <= 20 else 0

    # 備註裡明確「三個人」
    m = re.search(
        r"(?m)^(?:備註|備注|其他備註|其他備注)\s*:\s*.*?"
        r"([0-9一二兩三四五六七八九十]+)\s*(?:個)?人",
        t
    )
    if m:
        n = chinese_num_to_int(m.group(1))
        return n if 0 < n <= 20 else 0

    return 0



def parse_luggage(text):
    t = normalize_text(text)

    if re.search(
        r"(?m)^(?:行李數量|行李數|行李箱|行李)\s*:\s*(?:0|無|沒有|無行李|沒行李|[XxＸｘ])\s*$",
        t
    ):
        return ""

    # 23寸行李箱*5 19寸*1 / 27吋×1、29吋×1
    size_star_items = re.findall(
        r"\d{1,2}\s*(?:吋|寸)\s*(?:行李箱|行李|箱)?\s*"
        r"(?:\*|x|X|×)\s*(\d+)",
        t,
        re.I
    )
    if size_star_items:
        return f"🧳{sum(int(x) for x in size_star_items)}件"

    # 行李：2-3
    m = re.search(
        r"(?m)^(?:行李數量|行李數|行李箱|行李)\s*:\s*"
        r"(\d+)\s*(?:-|~|～|至)\s*(\d+)\s*(?:個|件|箱)?\s*$",
        t
    )
    if m:
        return f"🧳{m.group(1)}-{m.group(2)}件"

    # 行李：3
    m = re.search(
        r"(?m)^(?:行李數量|行李數|行李箱|行李)\s*:\s*(\d+)\s*(?:個|件|箱)?\s*$",
        t
    )
    if m:
        n = int(m.group(1))
        return f"🧳{n}件" if n > 0 else ""

    # 2人2行李
    m = re.search(r"\d+\s*人\s*(\d+)\s*(?:個|件|箱)?\s*行李", t)
    if m:
        n = int(m.group(1))
        return f"🧳{n}件" if n > 0 else ""

    # 2-3件
    m = re.search(r"(?<!\d)(\d+)\s*(?:-|~|～|至)\s*(\d+)\s*(?:個|件|箱)", t)
    if m:
        return f"🧳{m.group(1)}-{m.group(2)}件"

    # 3件 28吋 行李
    m = re.search(r"(\d+)\s*(?:個|件|箱)\s*(?:\d{2}\s*(?:吋|寸))?\s*行李", t)
    if m:
        return f"🧳{int(m.group(1))}件"

    # 28吋 2件、24寸 1件
    size_items = re.findall(
        r"\d{2}\s*(?:吋|寸)\s*(\d+)\s*(?:個|件|箱)?",
        t
    )
    if size_items:
        return f"🧳{sum(int(x) for x in size_items)}件"

    return ""


def parse_booking_type(text):
    """目前需保留顯示的服務類型。"""
    t = normalize_text(text)
    if "代駕預約" in t or re.search(r"(?m)^\s*代駕\s*$", t):
        return "代駕"
    return ""


def parse_vehicle_info(text):
    """只解析車型；是否加價由後續規則決定。"""
    t = normalize_text(text)
    if re.search(r"(?:九人座|九座|9人座|9座)", t):
        return "9座"
    if re.search(r"(?:七人座|七座|7人座|7座)", t):
        return "7座"
    return ""


def is_phone_only(value):
    compact = re.sub(r"[\s\-()（）]", "", value or "")
    return bool(re.fullmatch(r"(?:\+?886)?0?\d{8,10}", compact))


def parse_airport_info(text):
    t = normalize_text(text)

    service = ""
    m = re.search(r"(?:接機\s*/\s*送機|接機送機)\s*:\s*(接機|送機)", t)
    if m:
        service = m.group(1)
    else:
        m = re.search(r"(?<![/])(接機|送機)", t)
        if m:
            service = m.group(1)

    flight = ""
    m = re.search(
        r"(?:航班|航班編號|航班號碼)\s*:\s*[^\n]*?"
        r"(?<![A-Za-z0-9])((?:[A-Za-z]{1,3}\d{2,4}|\d[A-Za-z]\d{2,4}))(?![A-Za-z0-9])",
        t, re.I
    )
    if m:
        flight = m.group(1).upper()
    elif re.search(r"(接機|送機|機場|航廈|桃機)", t):
        m = re.search(
            r"(?<![A-Za-z0-9])((?:[A-Za-z]{1,3}\d{2,4}|\d[A-Za-z]\d{2,4}))(?![A-Za-z0-9])",
            t, re.I
        )
        if m:
            flight = m.group(1).upper()

    return service, flight


def parse_notes(text):
    """解析備註；純電話號碼視為聯絡資訊，不顯示。"""
    lines = [x.strip() for x in normalize_text(text).splitlines()]
    ignore = {
        "0", "無", "沒有", "無備註", "無備注", "無行李", "沒行李",
        "免備註", "免備注", "不用", "正常", "一般", "皆可",
        "N", "n", "NO", "No", "no", "-", "--", "免",
        "X", "x", "Ｘ", "ｘ"
    }

    collected = []
    collecting = False

    for line in lines:
        hit, rest = strip_label(line, NOTE_LABELS)
        if hit:
            collecting = True
            if rest:
                collected.append(rest)
            continue

        if collecting:
            if not line:
                continue
            if is_noise_line(line):
                continue

            if any(line.startswith(p) for p in FIELD_PREFIXES if p not in NOTE_LABELS):
                break
            if any(line.startswith(p) for p in PICKUP_LABELS + DROPOFF_LABELS):
                break
            collected.append(line)

    if not collected:
        for line in lines:
            if line.startswith("✅") and len(line) > 1:
                collected.append(line)

    parts = []
    for raw in collected:
        s = raw.strip()
        if not s or s in ignore or is_noise_line(s) or is_phone_only(s):
            continue
        if re.fullmatch(r"[=＝\-＿_—─]{3,}", s):
            continue

        s = re.sub(r"(^|[\s，,、/]+)(接機|送機)(?=$|[\s，,、/]+)", " ", s)
        s = re.sub(r"([0-9一二兩三四五六七八九十]+)\s*(?:個)?人", " ", s)
        s = re.sub(r"\d+\s*(?:個|件|箱)\s*(?:\d{2}\s*吋)?\s*行李", " ", s)

        if re.match(r"^(?:💰|[$＄]|固定|錢|收)\s*:?\s*\d+", s):
            continue

        if s.startswith("✅"):
            payload = s.lstrip("✅").strip()
            if payload and payload not in ignore and not is_phone_only(payload):
                parts.append(f"✅{payload}")
            continue

        chunks = [c.strip() for c in re.split(r"[，,、/]+", s) if c.strip()]
        for c in chunks:
            if not c or c in ignore or is_phone_only(c):
                continue
            if " " in c:
                for token in [x for x in c.split() if x]:
                    if token not in ignore and not is_phone_only(token):
                        parts.append(f"✅{token}")
            else:
                parts.append(f"✅{c}")

    # 金額後黏備註
    m = re.search(r"(?:💰|[$＄])\s*\d+\s*([^\n\d].*)$", normalize_text(text), re.MULTILINE)
    if m:
        suffix = m.group(1).strip()
        if suffix and suffix not in ignore and not is_noise_line(suffix) and not is_phone_only(suffix):
            tag = f"✅{suffix}"
            if tag not in parts:
                parts.append(tag)

    # 去重
    seen, unique = set(), []
    for item in parts:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return "".join(unique)


def _dropoff_display_labels():
    # 「下」單字不放進來：單獨一行的 下 只當結構分隔。
    return tuple(
        x for x in sorted(DROPOFF_LABELS, key=len, reverse=True)
        if x != "下"
    )


def _find_raw_dropoff_prefixes(raw_line):
    """
    從單一原始行找出所有下車顯示前綴。
    可處理：
      ✖️下車：...
      ⬇️下車地：...
      下車地址：...
      ⬆️上車...目地:先到...再到...
    """
    s = raw_line.strip()
    if not s:
        return []

    found = []

    # 「下：地址 / 下:地址」要保留；但單獨一行「下」仍只當分隔。
    m_single = re.match(
        r"^(?P<prefix>[^A-Za-z0-9\u4e00-\u9fff]*下\s*[:：；●])\s*(?P<address>.+)$",
        s
    )
    if m_single and m_single.group("address").strip():
        found.append(m_single.group("prefix").strip())

    labels = _dropoff_display_labels()
    pattern = "|".join(re.escape(x) for x in labels)

    for m in re.finditer(pattern, s):
        label = m.group(0)
        start_pos = m.start()
        end_pos = m.end()

        # 若標籤前面只有 emoji/符號，這些符號也屬於客人的前綴。
        before = s[:start_pos]
        prefix_start = start_pos
        if before and not re.search(r"[A-Za-z0-9\u4e00-\u9fff]", before):
            prefix_start = 0

        # 保留原本的 : / ： / ； / ●
        punct = re.match(r"\s*[:：；●]?\s*", s[end_pos:])
        if punct:
            end_pos += punct.end()

        prefix = s[prefix_start:end_pos].strip()
        if prefix and prefix not in found:
            found.append(prefix)

    return found


def parse_address_display_labels(text):
    """
    v4.1：
    - 上車固定 ⬆️
    - 下車保留客人真正打在地址前的標籤/符號
    - 單獨一行「下」只當分隔，沒有同列前綴時使用預設下車顯示
    """
    dropoffs = []
    for raw_line in text.splitlines():
        dropoffs.extend(_find_raw_dropoff_prefixes(raw_line))
    return [], dropoffs


def _format_address_with_label(label, address, default_label):
    if not label:
        return f"{default_label}{address}"
    return f"{label}{address}"

def parse_addresses(text):
    """
    地址流程：
    1) 先正規化/拆黏欄位
    2) 再辨識上/下車標籤
    3) 最後才做地址清理
    """
    source = normalize_text(text)
    lines = [x.strip() for x in source.splitlines() if x.strip()]
    pickups, dropoffs = [], []

    current_mode = None
    current_parts = []
    skip_phone_continuation = False

    def append_clean(mode, value):
        cleaned = clean_address(value)
        if not cleaned:
            return
        (pickups if mode == "pickup" else dropoffs).append(cleaned)

    def split_drop_sequence(value):
        s = value.strip()
        s = re.sub(r"^先到", "", s)
        parts = [x.strip() for x in re.split(r"再到", s) if x.strip()]
        return parts if parts else []

    # 無標籤「A / 到 / B」格式：
    # 先把「到」前一行視為上車點，後面再切換到下車模式。
    standalone_to_index = next(
        (i for i, value in enumerate(lines) if value == "到"),
        None
    )
    if standalone_to_index is not None and standalone_to_index > 0:
        previous = lines[standalone_to_index - 1]
        if looks_like_address(previous):
            append_clean("pickup", previous)

    def flush():
        nonlocal current_parts
        if not current_parts or current_mode not in ("pickup", "dropoff"):
            current_parts = []
            return

        if (
            len(current_parts) >= 2
            and not looks_like_address(current_parts[0])
            and any(looks_like_address(x) for x in current_parts[1:])
        ):
            merged = current_parts[0].strip() + " " + "".join(current_parts[1:])
        else:
            merged = re.sub(r"\s+", "", "".join(current_parts))

        if current_mode == "dropoff" and ("先到" in merged or "再到" in merged):
            for point in split_drop_sequence(merged):
                append_clean("dropoff", point)
        else:
            append_clean(current_mode, merged)
        current_parts = []

    for raw in lines:
        line = raw.strip()

        # 人數相關文字不能被當成地址或額外下車點。
        # 即使後面還接行李資訊，例如「7人 23寸行李箱*5」也要排除。
        if (
            re.fullmatch(
                r"(?:人|人數|乘坐人數|乘車人數|乘客人數|"
                r"\d+\s*人(?:\s*[+➕＋]\s*\d+)?|"
                r"[一二兩三四五六七八九十]+\s*人)",
                line
            )
            or re.match(r"^\d+\s*人\b", line)
        ):
            flush()
            current_mode = None
            continue

        if is_noise_line(line):
            continue

        # 額外資訊欄，不讓它被地址解析吃掉
        if re.match(r"^(?:Line名字|LINE名字|Line匿稱|Line暱稱|姓名|名字|車款)\s*:", line, re.I):
            flush()
            current_mode = None
            continue

        # 電話欄及斷行 continuation
        if any(line.startswith(p) for p in PHONE_LABELS):
            flush()
            current_mode = None
            skip_phone_continuation = True
            continue

        if skip_phone_continuation:
            if re.match(r"^-?[\d\- ]+$", line):
                continue
            skip_phone_continuation = False

        if line == "到":
            flush()
            current_mode = "dropoff"
            current_parts = []
            continue

        # 上車時間誤填地址
        if line.startswith("上車時間"):
            hit, value = strip_label(line, ("上車時間",))
            if value and looks_like_address(value):
                flush()
                current_mode = "pickup"
                current_parts = [value]
                continue
            flush()
            current_mode = None
            continue

        hit, value = strip_label(line, PICKUP_LABELS)
        if hit:
            flush()
            current_mode = "pickup"
            current_parts = [value] if value else []
            continue

        hit, value = strip_label(line, DROPOFF_LABELS)
        if hit:
            flush()
            if value and (value.startswith("先到") or "再到" in value):
                for point in split_drop_sequence(value):
                    append_clean("dropoff", point)
                current_mode = None
                current_parts = []
            else:
                current_mode = "dropoff"
                current_parts = [value] if value else []
            continue

        if any(line.startswith(p) for p in FIELD_PREFIXES):
            flush()
            current_mode = None
            continue

        if current_mode in ("pickup", "dropoff") and re.match(
            r"^(?:\(加?\d+\)|（加?\d+）|[①②③④⑤⑥⑦⑧⑨⑩]|\d+[.、]|[1-9](?=[\u4e00-\u9fff])(?!號))",
            line
        ):
            flush()
            current_parts = [line]
            continue

        if current_mode in ("pickup", "dropoff"):
            if line.startswith(("(", "（")) or looks_like_address_fragment(line) or looks_like_address(line):
                current_parts.append(line)
                continue
            flush()
            current_mode = None

    flush()

    # 無標籤格式：第一個地址上車，其餘下車
    if not pickups and not dropoffs:
        candidates = []
        for line in lines:
            t = normalize_text(line)

            if is_noise_line(line):
                continue
            if re.match(r"^\d{1,2}[/-]\d{1,2}\s+\d{1,2}:\d{2}", t):
                continue
            if re.match(r"^\d{1,2}:\d{2}$", t):
                continue
            if re.fullmatch(r"\d{4}", t):
                hh, mm = int(t[:2]), int(t[2:])
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    continue
            if re.fullmatch(
                r"(?:人|人數|乘坐人數|乘車人數|乘客人數|"
                r"\d+\s*人(?:\s*[+➕＋]\s*\d+)?|"
                r"[一二兩三四五六七八九十]+\s*人)",
                t
            ):
                continue
            if re.match(r"^(?:💰?\s*)?\d+\s*元?$", t):
                continue
            if re.fullmatch(r"\d{8,12}", re.sub(r"[-\s]", "", t)):
                continue
            if re.fullmatch(r"[\u4e00-\u9fff]{1,4}(?:先生|小姐|女士)", t):
                continue
            if "行李" in line and re.search(r"\d", line):
                continue
            if re.match(r"^(?:Line名字|LINE名字|Line匿稱|Line暱稱|姓名|名字|車款)\s*:", line, re.I):
                continue

            if looks_like_address(line):
                candidates.append(clean_address(line))

        if candidates:
            pickups.append(candidates[0])
            dropoffs.extend(candidates[1:])

    return pickups, dropoffs

def is_airport_booking(text, service, pickups, dropoffs):
    """機場單只看解析完成的上下車地址。"""
    combined = "\n".join((pickups or []) + (dropoffs or []))
    return bool(re.search(
        r"(桃園(?:國際)?機場|桃機|松山機場|第一航廈|第二航廈|\bT1\b|\bT2\b|機場)",
        combined,
        re.I
    ))



def parse_people_extra(text):
    """
    不自動計算人數加價。
    只有原文明確出現「5人 +100 / 5人➕100 / 5人 加100」才保留。
    七座/七人座車型加價不屬於這裡。
    """
    t = normalize_text(text)

    m = re.search(
        r"([0-9一二兩三四五六七八九十]+)\s*人\s*"
        r"(?:\+|➕|＋|加)\s*(\d{2,5})",
        t
    )
    if m:
        return f"+{m.group(2)}"

    return ""



NON_AIRPORT_PRICING = {
    "people_base": 4,
    "extra_per_person": 100,
    "suv": 100,
    "7座": 300,
    "9座": 500,
}


def calculate_non_airport_surcharges(people, vehicle, note):
    result = {
        "people_extra": 0,
        "vehicle_extra": 0,
        "suv_extra": 0,
    }

    if vehicle in ("7座", "9座"):
        result["vehicle_extra"] = NON_AIRPORT_PRICING[vehicle]
    else:
        try:
            n = int(people or 0)
        except Exception:
            n = 0
        if n > NON_AIRPORT_PRICING["people_base"]:
            result["people_extra"] = (
                (n - NON_AIRPORT_PRICING["people_base"])
                * NON_AIRPORT_PRICING["extra_per_person"]
            )

    if note and "指定休旅車" in note:
        result["suv_extra"] = NON_AIRPORT_PRICING["suv"]

    return result


def _display_note_with_surcharge(note, airport, surcharges):
    if not note:
        return ""
    if airport:
        return note

    suv_extra = (surcharges or {}).get("suv_extra", 0)
    if suv_extra and "指定休旅車" in note:
        return re.sub(
            r"✅指定休旅車(?!\s*\+\d+)",
            f"✅指定休旅車 +{suv_extra}",
            note
        )
    return note


def _display_vehicle_with_surcharge(vehicle, airport, surcharges):
    if not vehicle:
        return ""
    if airport:
        return vehicle

    extra = (surcharges or {}).get("vehicle_extra", 0)
    return f"{vehicle}+{extra}" if extra else vehicle


def parse_booking_data(text):
    """
    單一解析入口。
    同一張 LINE 訂單只建立一次結構化資料，完整訊息與額外訊息共用。
    """
    source = normalize_text(text)

    # 先解析相互依賴的欄位
    service, flight = parse_airport_info(source)
    pickups, dropoffs = parse_addresses(source)
    pickup_labels, dropoff_labels = parse_address_display_labels(text)

    data = {
        "source": source,
        "date": parse_date(source),
        "time": parse_time(source),
        "price": parse_price(source),
        "note": parse_notes(source),
        "booking_type": parse_booking_type(source),
        "vehicle": parse_vehicle_info(source),
        "people_extra": parse_people_extra(source),
        "service": service,
        "flight": flight,
        "pickups": pickups,
        "dropoffs": dropoffs,
        "pickup_labels": pickup_labels,
        "dropoff_labels": dropoff_labels,
        "people": parse_people_count(source),
        "luggage": parse_luggage(source),
    }

    data["airport"] = is_airport_booking(
        source,
        data["service"],
        data["pickups"],
        data["dropoffs"]
    )

    if data["airport"]:
        data["surcharges"] = {
            "people_extra": 0,
            "vehicle_extra": 0,
            "suv_extra": 0,
        }
    else:
        data["surcharges"] = calculate_non_airport_surcharges(
            data["people"],
            data["vehicle"],
            data["note"],
        )

    return data


def format_booking_data(data):
    """只負責格式化，不重新解析原文。"""
    output = []

    first = [
        x for x in (
            data["date"],
            data["time"],
            data["booking_type"],
            data["service"],
            data["flight"],
        )
        if x
    ]
    if first:
        output.append(" ".join(first))

    dropoff_labels = data.get("dropoff_labels") or []

    # 上車固定顯示：一律 ⬆️
    for pickup in data["pickups"]:
        output.append(f"⬆️{pickup}")

    if data["dropoffs"]:
        for i, dropoff in enumerate(data["dropoffs"]):
            label = dropoff_labels[i] if i < len(dropoff_labels) else ""
            default_label = "下車地點：" if i == 0 else "🔽"
            output.append(_format_address_with_label(label, dropoff, default_label))

    vehicle_text = _display_vehicle_with_surcharge(
        data["vehicle"],
        data["airport"],
        data.get("surcharges") or {},
    )
    if vehicle_text:
        output.append(vehicle_text)

    info = []

    if data["airport"]:
        if data["people"] > 0:
            info.append(f"{data['people']}人")
        if data["luggage"]:
            info.append(data["luggage"])
    else:
        if data["people"] > 4:
            people_text = f"{data['people']}人"
            people_extra = (data.get("surcharges") or {}).get("people_extra", 0)
            if people_extra:
                people_text += f" +{people_extra}"
            info.append(people_text)

    note_text = _display_note_with_surcharge(
        data["note"],
        data["airport"],
        data.get("surcharges") or {},
    )
    if note_text:
        info.append(note_text)

    if info:
        output.append("｜".join(info))

    if data["price"]:
        output.append(data["price"])

    return "\n".join(output).strip()


def format_booking(text):
    """
    保留舊函式介面，方便既有測試/其他程式呼叫。
    實際解析統一走 parse_booking_data()。
    """
    return format_booking_data(parse_booking_data(text))


def build_reply_texts(text):
    """
    同一張單只 parse_booking_data() 一次。

    1 完整簡化
    2 上車地；代駕/備註也顯示
    3 取消 上車地
    4 有有效預約時間：*時間；代駕/備註也顯示
    """
    data = parse_booking_data(text)
    result = format_booking_data(data)

    if not result:
        return []

    replies = [result]

    if not data["pickups"]:
        return replies

    pickup = data["pickups"][0]
    pickup_display = f"⬆️{pickup}"

    # 第二則：帶代駕、上車地、附加資訊與備註
    second = []
    if data["booking_type"]:
        second.append(data["booking_type"])
    second.append(pickup_display)
    vehicle_text = _display_vehicle_with_surcharge(
        data["vehicle"],
        data["airport"],
        data.get("surcharges") or {},
    )
    if vehicle_text:
        second.append(vehicle_text)
    if data["note"]:
        second.append(data["note"])
    replies.append("\n".join(second))

    # 第三則
    replies.append(f"取消 {pickup}")

    # 第四則
    if data["time"]:
        first_line = f"*{data['time']}"
        if data["booking_type"]:
            first_line += f" {data['booking_type']}"

        fourth = [first_line, pickup_display]
        vehicle_text = _display_vehicle_with_surcharge(
            data["vehicle"],
            data["airport"],
            data.get("surcharges") or {},
        )
        if vehicle_text:
            fourth.append(vehicle_text)
        if data["note"]:
            fourth.append(data["note"])
        replies.append("\n".join(fourth))

    return replies[:4]



def _shadow_redact_sensitive(source):
    """
    AI 不需要姓名/電話即可判斷訂單結構。
    送出前先遮蔽這些欄位，降低不必要的個資傳送。
    """
    t = source
    t = re.sub(
        r"(?mi)^(?:姓名|名字|Line名字|LINE名字)\s*[:：].*$",
        lambda m: m.group(0).split(":")[0].split("：")[0] + "：[已遮蔽]",
        t
    )
    t = re.sub(
        r"(?mi)^(?:手機|手機號碼|電話|TEL|連絡電話|聯絡電話)\s*[:：].*$",
        lambda m: m.group(0).split(":")[0].split("：")[0] + "：[已遮蔽]",
        t
    )
    t = re.sub(r"(?<!\d)09\d{2}[-\s]?\d{3}[-\s]?\d{3}(?!\d)", "[電話已遮蔽]", t)
    return t


def _shadow_rule_snapshot(data):
    return {
        "date": data.get("date") or "",
        "time": data.get("time") or "",
        "booking_type": data.get("booking_type") or "",
        "service": data.get("service") or "",
        "flight": data.get("flight") or "",
        "pickups": list(data.get("pickups") or []),
        "dropoffs": list(data.get("dropoffs") or []),
        "pickup_labels": list(data.get("pickup_labels") or []),
        "dropoff_labels": list(data.get("dropoff_labels") or []),
        "people": int(data.get("people") or 0),
        "surcharges": dict(data.get("surcharges") or {}),
        "luggage": data.get("luggage") or "",
        "vehicle": data.get("vehicle") or "",
        "note": data.get("note") or "",
        "price": data.get("price") or "",
        "airport": bool(data.get("airport")),
    }


def _shadow_is_suspicious(source, data):
    """只把可能漏抓/誤抓的訂單交給 AI，避免每張都花 API 費用。"""
    if globals().get("AI_SHADOW_ALWAYS", False):
        return True

    t = normalize_text(source)

    has_pickup_cue = bool(re.search(
        r"(上車|出發|起點|⬆️|⬆|上🚘|^\s*上\s*$)", t, re.M
    ))
    has_dropoff_cue = bool(re.search(
        r"(下車|目的|目地|終點|⬇️|⬇|🔽|下🚘|^\s*下\s*$)", t, re.M
    ))

    if has_pickup_cue and not data.get("pickups"):
        return True
    if has_dropoff_cue and not data.get("dropoffs"):
        return True

    # 有預約/時間語意，但兩者都沒抓到；「現在/即時」本來就應隱藏。
    if re.search(r"(日期|預約|時間|明天|今日|今天|早上|上午|下午|晚上|凌晨)", t):
        if not data.get("date") and not data.get("time"):
            if not re.search(r"(現在|即時|立即|馬上|立刻|當日免填|今日免填)", t):
                return True

    if re.search(r"(機場|航廈|桃機|\bT[12]\b|接機|送機|航班)", t, re.I):
        if not data.get("airport"):
            return True

    if re.search(r"(\d+\s*人|人數|乘坐人數|行李|行李箱|吋|寸)", t):
        if data.get("people", 0) == 0 and not data.get("luggage"):
            return True

    note = data.get("note") or ""
    if note and re.search(r"(麻煩.*地址|電話.*不派車|填寫完整地址)", note):
        return True

    return False


def _shadow_extract_json(output_text):
    s = (output_text or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass

    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def ai_shadow_analyze(source, data):
    """
    OpenAI 只做背景比對，不控制正式回覆。
    API 失敗、逾時、格式錯誤都只寫 log。
    """
    if not globals().get("AI_SHADOW_MODE", False):
        return None
    openai_api_key = globals().get("OPENAI_API_KEY", "")
    openai_model = globals().get("OPENAI_MODEL", "")
    if not openai_api_key or not openai_model:
        print("[AI_SHADOW] disabled: missing OPENAI_API_KEY or OPENAI_MODEL")
        return None
    if not _shadow_is_suspicious(source, data):
        return None

    rule_snapshot = _shadow_rule_snapshot(data)

    instructions = """你是台灣 LINE 派車訂單解析檢查器。
只根據原文分析，不可幻想原文不存在的資訊。
你要檢查規則引擎是否漏抓或誤抓。

請只輸出一個 JSON object，不要 markdown。
欄位：
confidence, date, time, booking_type, service, flight,
pickups, dropoffs, people, luggage, vehicle, note, price,
airport, rule_result_ok, differences, reason。

重要規則：
- 「現在/即時」時間可留空。
- 七座/7座是車型，不是七個人。
- 新加價只套一般非機場單；機場單維持原本。
- 一般非機場單：5人+100、6人+200，以此類推。
- 一般非機場單：7座+300、9座+500；指定 7座或9座後，人數不再加價。
- 一般非機場單：指定休旅車 +100。
- 裸四碼 2300 優先當 23:00，除非有明確金額提示。
- 固定提醒文字不要當備註。
- 上車顯示固定為「⬆️」，AI 只判斷地址內容。
- 下車顯示前綴沿用客人原文，AI 不得自行改寫前綴。
- 地址清理：台北市/臺北市、新北市、桃園市刪除；其他縣市保留；郵遞區號、里、鄰刪除。
- 地址不可自行補不存在的行政區。
- differences 只列與 rule_result 不同的欄位。
- confidence 使用 0 到 1。"""

    payload = {
        "original_text": _shadow_redact_sensitive(source),
        "rule_result": rule_snapshot,
    }

    body = {
        "model": openai_model,
        "instructions": instructions,
        "input": json.dumps(payload, ensure_ascii=False),
    }

    req = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {openai_api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            response_json = json.loads(resp.read().decode("utf-8"))

        pieces = []
        for item in response_json.get("output", []) or []:
            for content in item.get("content", []) or []:
                if content.get("type") == "output_text":
                    txt = content.get("text", "")
                    if isinstance(txt, str):
                        pieces.append(txt)

        result = _shadow_extract_json("".join(pieces))
        if result is None:
            print("[AI_SHADOW] invalid_json")
            return None

        print("[AI_SHADOW]", json.dumps({
            "rule": rule_snapshot,
            "ai": result,
        }, ensure_ascii=False))
        return result

    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")[:800]
        except Exception:
            detail = str(e)
        print("[AI_SHADOW] http_error:", e.code, detail)
    except Exception as e:
        print("[AI_SHADOW] error:", repr(e))

    return None


def _run_ai_shadow(source):
    """獨立背景執行，避免 AI API 拖慢 LINE webhook。"""
    try:
        data = parse_booking_data(source)
        ai_shadow_analyze(source, data)
    except Exception as e:
        print("[AI_SHADOW] worker_error:", repr(e))


def start_ai_shadow(source):
    if not globals().get("AI_SHADOW_MODE", False):
        return
    thread = threading.Thread(
        target=_run_ai_shadow,
        args=(source,),
        daemon=True,
        name="ai-shadow",
    )
    thread.start()


@app.route("/", methods=["GET"])
def home():
    return "LINE Bot is running"


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)

    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    except Exception as e:
        print("Callback error:", e)
        abort(500)

    return "OK"


@handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    text = event.message.text.strip()

    if not is_booking_text(text):
        return

    replies = build_reply_texts(text)

    if not replies:
        return

    line_bot_api.reply_message(
        event.reply_token,
        [TextSendMessage(text=item) for item in replies]
    )

    # AI 僅背景觀察，不改正式回覆
    start_ai_shadow(text)


notify_startup()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))