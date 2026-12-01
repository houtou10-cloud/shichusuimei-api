"""公式LINEの無料日干診断（Messaging APIのWebhook、/line/webhook）。

友だちがトークに生年月日を送ると、日干の読み物を返す。続けて悩みの種類をボタンで選ぶと、
日干×悩みの一言を返す。文章は day_stem_check と同じ固定の文章で、AIは使わない。
生年月日は保存しない（ボタンの中に入れて往復させるだけ）。件数は悩みの種類だけをログに書く。
「とてもつらい」を選んだ人や、命に関わる言葉を送った人には、診断より先に相談窓口を返し、販売の案内は出さない。

環境変数：LINE_CHANNEL_SECRET（署名の確認）、LINE_CHANNEL_ACCESS_TOKEN（返信）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import unicodedata
from datetime import date
from urllib.parse import parse_qs, urlencode

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from api import day_stem_check
from api.day_stem_check import CONCERN_NOTES, CONCERNS, DayStemInputError, STEM_YIN_YANG, day_stem_for, parse_birth_date
from api.yakumo_reading_note import DAY_STEM_NOTES, STEM_ELEMENT

logger = logging.getLogger(__name__)
router = APIRouter()

REPLY_URL = "https://api.line.me/v2/bot/message/reply"
MAX_BODY_BYTES = 64 * 1024

CRISIS_WORDS = ("死にたい", "消えたい", "自殺", "死のう", "生きていたくない", "生きるのがつらい", "いなくなりたい")

SUPPORT_TEXT = (
    "いま、とてもつらいのですね。教えてくれて、ありがとうございます。\n"
    "占いより先に、話を聞いてくれる人や場所に連絡してください。\n\n"
    "よりそいホットライン\n0120-279-338（24時間・無料）\n\n"
    "いのちの電話\n0570-783-556\n\n"
    "電話やSNSで相談できる窓口は、こちらで探せます。\n"
    "まもろうよ こころ（厚生労働省）\nhttps://www.mhlw.go.jp/mamorouyokokoro/"
)

HELP_TEXT = (
    "無料の日干診断です。\n"
    "生年月日を、次のように送ってください。\n\n"
    "1985/10/13\n\n"
    "あなた自身を表す「日干」と、その自然のイメージをお届けします。\n"
    "送っていただいた生年月日は、診断にだけ使い、保存しません。"
)

WELCOME_TEXT = "友だち追加ありがとうございます。八雲式 四柱推命です。\n\n" + HELP_TEXT

INVITE_TEXT = (
    "いまの悩みを、このトークに書いて送っていただくこともできます。\n"
    "お返事は自動の一通になりますが、いただいた内容は、発信のテーマを考える参考にさせていただきます。"
)

# 「とてもつらい」を選んだ人へ。読む約束はせず、書くこと自体を勧め、話せる窓口を先に示す。
HARD_INVITE_TEXT = (
    "よかったら、いまの気持ちを、このトークに書いて吐き出してください。\n"
    "お返事は自動の一通になりますが、言葉にすることで、少し気持ちが整理されることもあります。\n\n"
    "いますぐ誰かと話したいときは、上の電話の窓口や、チャットで相談できる窓口（まもろうよ こころ）を使ってください。"
)

# 生年月日でも短いあいさつでもない文章は、悩みとして受け取る。返事は自動の一通だけで、
# 誰が「とてもつらい」を選んだかは覚えていないので、販売の案内は入れない。
CONCERN_MIN_CHARS = 10

# LINE公式アカウントの管理画面の「キーワード応答」が返す言葉。ここでは返さない（返事が2通になるため）。
# 管理画面のキーワード応答は完全一致なので、こちらも前後の空白を除いた完全一致で見る。
MANAGER_KEYWORDS = frozenset({"見本", "チェック", "取扱説明書", "問いの手紙"})

CONCERN_RECEIVED_TEXT = (
    "気持ちを聞かせてくださって、ありがとうございます。\n"
    "書いてくれた言葉は、ちゃんと届いています。\n"
    "お返事は自動の一通になること、ご了承ください。\n\n"
    "ひとりで抱えきれないほどつらいときは、占いより先に、人に話してください。\n"
    "よりそいホットライン 0120-279-338（24時間・無料）\n"
    "いのちの電話 0570-783-556\n"
    "チャットで相談できる窓口：まもろうよ こころ（厚生労働省）\nhttps://www.mhlw.go.jp/mamorouyokokoro/"
)

# Kindle本『せっかく映画を観に来たのだから』を読んだ人が「読んだ」と送ったら、人生バイブルを返す。
# ステップ配信の6日後のメッセージで「読んだ」と送るようお願いしている。短い決まった言葉だけに反応し、
# 悩みの文章の中に「読んだ」が入っていても反応しない。
READ_WORDS = frozenset({
    "読んだ", "よんだ", "読了", "読みました", "よみました", "読了しました",
    "読み終わりました", "読み終えました", "読み終わった", "読み終えた",
})

READ_REPLY_TEXT = (
    "最後まで読んでくださって、本当にありがとうございます。\n"
    "途中で席を立たずに観てくださったことを、とてもうれしく思います。\n\n"
    "お約束の「八雲の人生バイブル」です。\n"
    "https://yakumo-shiki.jp/bible/\n\n"
    "本の20年を、私の命式（乙巳日）と照らし合わせて、\n"
    "迷ったときに戻ってくるための「十の教え」にまとめたものです。\n\n"
    "「あの場面には、命式の上でこういう理由があったのか」\n"
    "というところを、本と並べて読んでいただくと面白いと思います。\n\n"
    "もし、本を読んで「自分の場合はどうだろう」と思ったことがあれば、\n"
    "一つの悩みに絞って私が命式を読む「単発鑑定」もあります。\n"
    "https://yakumo-shiki.jp/tanpatsu"
)

_READ_STRIP = re.compile(r"[\s。、．，！!？?・.〜~ー♪☆★]+")


# 単発鑑定（8,000円、https://yakumo-shiki.jp/tanpatsu）。「単発鑑定」と送った人には、申し込みの質問を返す。
# 質問への答え（【単発鑑定 お申し込み】で始まる文）には生年月日が入っているが、日干診断は返さず、
# 受け取ったことだけを返す。受付の返事は八雲がLINEのチャットで手で送る。内容はログに書かない。
TANPATSU_WORDS = frozenset({"単発鑑定", "単発鑑定希望", "単発鑑定を申し込みたい", "単発鑑定申し込み", "単発鑑定申込"})

TANPATSU_HEADER = "【単発鑑定 お申し込み】"

TANPATSU_FORM_TEXT = (
    "単発鑑定のお申し込みありがとうございます。\n"
    "次の9つの質問に、このLINEでそのままご返信ください。\n"
    "（この下の文をまるごとコピーして、「：」のあとに答えを書いて送ってください）"
)

TANPATSU_QUESTIONS_TEXT = (
    TANPATSU_HEADER + "\n"
    "①お名前（ニックネーム可）：\n"
    "②生年月日（西暦）：\n"
    "③出生時刻（分からなければ「不明」）：\n"
    "④出生地（都道府県・市区町村）：\n"
    "⑤性別：\n"
    "⑥メニュー（仕事と転職／お金と副業／人生の後半戦）：\n"
    "⑦いちばん知りたいこと（1つ）：\n"
    "⑧その悩みの背景（いつごろから、何があったか）：\n"
    "⑨これまでの人生で、大きく動いた年を3つ（例：2015年 転職、だいたいでOK）："
)

TANPATSU_PAYMENT_NOTE_TEXT = (
    "まだお支払いがお済みでない方は、こちらからお願いします（8,000円）。\n"
    "https://yakumo-shiki.jp/tanpatsu"
)

TANPATSU_RECEIVED_TEXT = (
    "単発鑑定のお申し込み内容を、たしかに受け取りました。ありがとうございます。\n\n"
    "お支払いを確認してから、受付番号とお届け予定日を、このLINEでお知らせします（通常1〜2日以内）。\n"
    "お届けは、答えがそろった日から5営業日以内です。\n\n"
    "まだお支払いがお済みでない方は、こちらからお願いします。\n"
    "https://yakumo-shiki.jp/tanpatsu"
)


def is_tanpatsu_request(text: str) -> bool:
    """「単発鑑定」と、申し込みたいことだけを伝える短い言葉かどうか。"""
    normalized = _READ_STRIP.sub("", unicodedata.normalize("NFKC", text or ""))
    return normalized in TANPATSU_WORDS


def is_tanpatsu_application(text: str) -> bool:
    """単発鑑定の質問への答え（見出しつき、または①〜⑨の答えがそろった文）かどうか。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    if unicodedata.normalize("NFKC", TANPATSU_HEADER) in normalized or "単発鑑定 お申し込み" in normalized:
        return True
    return "単発鑑定" in normalized and all(mark in (text or "") for mark in ("⑥", "⑦", "⑨"))


# 仕事の取扱説明書（1,980円）の申し込み。質問と支払いリンクは管理画面のキーワード応答「取扱説明書」が返す。
# 答え（見出しつき）には日干診断を返さず、受け取ったことだけを返す（docs/products/shigoto_torisetsu/hanbai_tejun.md）。
TORISETSU_HEADER = "【仕事の取扱説明書 お申し込み】"

TORISETSU_RECEIVED_TEXT = (
    "「仕事の取扱説明書」のお申し込み内容を、たしかに受け取りました。ありがとうございます。\n\n"
    "お支払いを確認してから、3営業日以内に、このLINEでPDFをお届けします。\n\n"
    "まだお支払いがお済みでない方は、こちらからお願いします（1,980円）。\n"
    "https://buy.stripe.com/5kQbJ11w8eaRgY4fc500005"
)


def is_torisetsu_application(text: str) -> bool:
    """仕事の取扱説明書の申し込みの答え（見出しつき）かどうか。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    return unicodedata.normalize("NFKC", TORISETSU_HEADER) in normalized or "仕事の取扱説明書 お申し込み" in normalized


# 問いの手紙（2,980円）の申し込み。質問と支払いリンクは管理画面のキーワード応答「問いの手紙」が返す。
# 答え（見出しつき・悩みの言葉を含む）には日干診断を返さず、受け取ったことだけを返す（docs/products/toi_no_tegami/hanbai_tejun.md）。
TOI_HEADER = "【問いの手紙 お申し込み】"

TOI_RECEIVED_TEXT = (
    "「問いの手紙」のお申し込み内容と、お悩みの言葉を、たしかに受け取りました。ありがとうございます。\n\n"
    "お支払いを確認してから、3営業日以内に、このLINEでPDFをお届けします。\n\n"
    "まだお支払いがお済みでない方は、こちらからお願いします（2,980円）。\n"
    "https://buy.stripe.com/dRm8wPdeQ8QxazG9RL00006"
)


def is_toi_application(text: str) -> bool:
    """問いの手紙の申し込みの答え（見出しつき）かどうか。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    return unicodedata.normalize("NFKC", TOI_HEADER) in normalized or "問いの手紙 お申し込み" in normalized


def is_read_report(text: str) -> bool:
    """「読んだ」「読みました！」など、本を読み終えたことだけを伝える短い言葉かどうか。"""
    normalized = _READ_STRIP.sub("", unicodedata.normalize("NFKC", text or ""))
    return normalized in READ_WORDS


_DATE = re.compile(r"(\d{4})\D{0,2}(\d{1,2})\D{0,2}(\d{1,2})")


def _secret() -> str:
    return os.getenv("LINE_CHANNEL_SECRET", "").strip()


def _token() -> str:
    return os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()


def valid_signature(body: bytes, signature: str, secret: str) -> bool:
    expected = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("ascii")
    return bool(signature) and hmac.compare_digest(expected, signature)


def parse_date_text(text: str) -> date | None:
    """「1985/10/13」「1985年10月13日」「19851013」などを日付にする。読めなければ None。"""
    normalized = unicodedata.normalize("NFKC", text or "").strip()
    match = _DATE.search(normalized) or re.fullmatch(r"(\d{4})(\d{2})(\d{2})", normalized)
    if not match:
        return None
    try:
        return parse_birth_date(f"{int(match[1]):04d}-{int(match[2]):02d}-{int(match[3]):02d}")
    except DayStemInputError:
        return None


def _public_link(path: str) -> str:
    base = os.getenv("CUSTOMER_PUBLIC_BASE_URL", "").strip().rstrip("/") or "https://app.yakumoshiki.jp"
    return f"{base}{path}?src=line"


def _text(text: str, quick_reply: dict | None = None) -> dict:
    message: dict = {"type": "text", "text": text[:5000]}
    if quick_reply:
        message["quickReply"] = quick_reply
    return message


def _concern_buttons(birth: date) -> dict:
    items = []
    for key, label in CONCERNS.items():
        data = urlencode({"concern": key, "birth_date": birth.isoformat()})
        items.append({"type": "action", "action": {"type": "postback", "label": label, "data": data, "displayText": label}})
    return {"items": items}


def day_stem_messages(birth: date) -> list[dict]:
    stem = day_stem_for(birth)
    note = DAY_STEM_NOTES[stem]
    body = (
        f"{birth.year}年{birth.month}月{birth.day}日生まれ\n\n"
        f"あなたの日干は「{stem}」\n{note['image']}のイメージです。\n"
        f"日干の{stem}は、{STEM_YIN_YANG[stem]}の{STEM_ELEMENT[stem]}です。\n\n"
        f"{note['nature']}\n\n{note['care']}\n\n"
        f"ふり返りの問い\n「{note['question']}」\n"
        "ノートに一行、書いてみてください。答えに正解はありません。\n\n"
        "※ 日干だけを見た、八雲式の読み物です。四柱推命の判定ではありません。23時以降に生まれた方は、日干が翌日のものになる場合があります。"
    )
    ask = "いまの悩みに近いものを選ぶと、日干に合わせた一言をお届けします（選ばなくても大丈夫です）。"
    return [_text(body), _text(day_stem_check.holding_text(birth)), _text(ask, _concern_buttons(birth))]


def concern_messages(concern: str, birth: date) -> list[dict]:
    if concern == "hard":
        return [_text(SUPPORT_TEXT), _text(HARD_INVITE_TEXT)]
    stem = day_stem_for(birth)
    note = CONCERN_NOTES[stem].get(concern)
    if not note:
        return [_text(HELP_TEXT)]
    # 一度に案内するのは二つまで。「自分のこと」を選んだ人には人生設計書プログラム、それ以外はアカデミーを添える。
    if concern == "self":
        second = f"これまでの人生を、持ち星と10年の季節で読み直したい方は、人生設計書プログラム（1か月目から始められます）\n{_public_link('/jibunshi')}"
    else:
        second = f"自分で読めるようになりたい方は、アカデミー（第1章は無料）\n{_public_link('/academy')}"
    return [
        _text(f"{stem}（{DAY_STEM_NOTES[stem]['image']}）のあなたが、「{CONCERNS[concern]}」に悩むとき\n\n{note}"),
        _text(
            "いまの悩みに、命式全体から答えるのが、八雲式 四柱推命鑑定です。\n"
            "命式全体と今の流れ、お悩みへの回答、八雲式の読み物をお届けします。\n"
            f"{_public_link('/career-reading')}\n\n"
            f"{second}"
        ),
        _text(INVITE_TEXT),
    ]


def messages_for_event(event: dict) -> list[dict]:
    kind = event.get("type")
    if kind == "follow":
        return [_text(WELCOME_TEXT)]
    if kind == "message" and isinstance(event.get("message"), dict):
        message = event["message"]
        if message.get("type") != "text":
            return [_text(HELP_TEXT)]
        text = str(message.get("text", ""))
        if any(word in unicodedata.normalize("NFKC", text) for word in CRISIS_WORDS):
            day_stem_check.record_concern("hard")
            return [_text(SUPPORT_TEXT)]
        if unicodedata.normalize("NFKC", text).strip() in MANAGER_KEYWORDS:
            return []
        if is_read_report(text):
            logger.info("line_read_report_received")
            return [_text(READ_REPLY_TEXT)]
        if is_torisetsu_application(text):
            logger.info("line_torisetsu_application_received")
            return [_text(TORISETSU_RECEIVED_TEXT)]
        if is_toi_application(text):
            logger.info("line_toi_application_received")
            return [_text(TOI_RECEIVED_TEXT)]
        if is_tanpatsu_application(text):
            logger.info("line_tanpatsu_application_received")
            return [_text(TANPATSU_RECEIVED_TEXT)]
        if is_tanpatsu_request(text):
            logger.info("line_tanpatsu_request_received")
            return [_text(TANPATSU_FORM_TEXT), _text(TANPATSU_QUESTIONS_TEXT), _text(TANPATSU_PAYMENT_NOTE_TEXT)]
        birth = parse_date_text(text)
        if birth is not None:
            return day_stem_messages(birth)
        if len(unicodedata.normalize("NFKC", text).strip()) >= CONCERN_MIN_CHARS:
            logger.info("line_concern_text_received")
            return [_text(CONCERN_RECEIVED_TEXT)]
        return [_text(HELP_TEXT)]
    if kind == "postback" and isinstance(event.get("postback"), dict):
        data = parse_qs(str(event["postback"].get("data", "")))
        concern = day_stem_check.parse_concern((data.get("concern") or [""])[0])
        try:
            birth = parse_birth_date((data.get("birth_date") or [""])[0])
        except DayStemInputError:
            return [_text(HELP_TEXT)]
        if not concern:
            return [_text(HELP_TEXT)]
        day_stem_check.record_concern(concern)
        return concern_messages(concern, birth)
    return []


def reply(reply_token: str, messages: list[dict]) -> None:
    response = httpx.post(
        REPLY_URL,
        headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"},
        content=json.dumps({"replyToken": reply_token, "messages": messages[:5]}, ensure_ascii=False).encode("utf-8"),
        timeout=10,
    )
    if response.status_code >= 400:
        logger.warning("line reply failed status=%s", response.status_code)


@router.post("/line/webhook", include_in_schema=False)
async def line_webhook(request: Request) -> JSONResponse:
    secret = _secret()
    if not secret or not _token():
        return JSONResponse({"error": "line_not_configured"}, status_code=503)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES or not valid_signature(body, request.headers.get("x-line-signature", ""), secret):
        return JSONResponse({"error": "invalid_signature"}, status_code=400)
    try:
        events = json.loads(body.decode("utf-8")).get("events", [])
    except (UnicodeError, ValueError, AttributeError):
        return JSONResponse({"error": "invalid_body"}, status_code=400)
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict):
            continue
        messages = messages_for_event(event)
        token = event.get("replyToken")
        if messages and isinstance(token, str):
            try:
                await run_in_threadpool(reply, token, messages)
            except httpx.HTTPError as exc:
                logger.warning("line reply error: %s", type(exc).__name__)
    return JSONResponse({"received": True})
