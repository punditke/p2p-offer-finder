import asyncio
import json
import logging
import os
import re
from datetime import time, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode, urlsplit

import requests
from dotenv import load_dotenv
from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageOriginChannel,
    Update,
)
from telegram.constants import KeyboardButtonStyle
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv(dotenv_path=Path(__file__).with_name(".env"), override=False)

BINANCE_P2P_URL = (
    "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search"
)
BINANCE_SPOT_PRICE_URL = "https://api.binance.com/api/v3/ticker/price"
ROWS_PER_PAGE = 8
DEFAULT_FIAT = "KES"
ASSET_PAGE_SIZE = 4
PRICE_PAGE_SIZE = 4
P2P_ASSETS = (
    "USDT",
    "BTC",
    "ETH",
    "BNB",
    "SOL",
    "XRP",
    "DOGE",
    "ADA",
    "TRX",
    "USDC",
    "LTC",
    "LINK",
)
PRICE_ASSETS = tuple(asset for asset in P2P_ASSETS if asset != "USDT")

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TARGETS_FILE = Path(__file__).with_name("targets.json")
GROUP_UI_OWNERS_FILE = Path(__file__).with_name("group_owners.json")
GROUP_UI_OWNER_KEY = "group_ui_owner_id"


def configured_owner_ids() -> set[int]:
    owner_ids: set[int] = set()
    for raw_id in os.environ.get("BOT_OWNER_IDS", "").split(","):
        raw_id = raw_id.strip()
        if not raw_id:
            continue
        try:
            owner_id = int(raw_id)
        except ValueError as error:
            raise RuntimeError(
                "BOT_OWNER_IDS must contain comma-separated numeric Telegram user IDs."
            ) from error
        if owner_id <= 0:
            raise RuntimeError("BOT_OWNER_IDS values must be positive user IDs.")
        owner_ids.add(owner_id)
    return owner_ids


OWNER_IDS = configured_owner_ids()


def help_text_for(update: Update) -> str:
    user = update.effective_user
    chat = update.effective_chat
    if (
        user is not None
        and user.id in OWNER_IDS
        and chat is not None
        and chat.type == "private"
    ):
        return HELP_TEXT + ADMIN_HELP_TEXT
    return HELP_TEXT

BUY_BUTTON = "Buy USDT"
SELL_BUTTON = "Sell USDT"
FIND_P2P_BUTTON = "Find Buy/Sell Offers"
HELP_BUTTON = "Help"
ASSET_PRICES_BUTTON = "Asset Price List"
HELP_TEXT = (
    "Find Binance P2P offers by choosing Buy or Sell, then selecting "
    "a coin or entering its symbol. Offers are priced in KES.\n\n"
    "/find - start the P2P offer finder\n"
    "/buy - quick search for USDT buy offers\n"
    "/sell - quick search for USDT sell offers\n"
    "/price [COIN] - browse prices or look up one coin in USDT\n"
    "/prices - show the paginated asset price list\n"
    "/menu - show the buttons again\n"
    "/cancel - stop the current P2P search\n"
    "Asset Prices shows a paginated spot-price list.\n"
    "Use View with Ads to include promoted advertiser offers on a listing page.\n"
    "Commands and buttons are available in groups. In groups, use the coin "
    "buttons if the bot cannot see regular text messages.\n"
    "In each group, only the person who first runs /start can use bot buttons.\n"
    "To register an existing channel for broadcasts, add the bot as admin "
    "and forward a channel post to it in a private chat.\n"
    "Use Previous/Next to browse pages. Profile buttons open the "
    "listed buyer's or seller's Binance P2P profile."
)
ADMIN_HELP_TEXT = (
    "\n\nAdmin commands:\n"
    "/broadcast - create and send a post to saved chats\n"
    "/backup - send targets.json and group_owners.json to this chat\n"
    "Automatic backups are sent daily at 00:00 UTC."
)
P2P_SIDE_PROMPT = "What kind of P2P offers are you looking for?"
P2P_ASSET_PROMPT = (
    "Which coin do you want offers for?\n"
    "Choose a popular coin below, or type a symbol such as BTC, ETH, or USDT. "
    "Offers are priced in KES. Send /cancel to stop."
)
URL_BUTTON_PROMPT = (
    "Send a list of URL buttons using this format:\n"
    "Button text 1 - https://www.example.com/\n"
    "Button text 2 - https://www.example2.com/\n\n"
    "Optional button colors:\n"
    "Button text 1 - https://www.example.com/ - style:green\n"
    "Button text 2 - https://www.example2.com/ - style:blue\n"
    "Button text 3 - https://www.example3.com/ - style:red\n\n"
    "Use | to put up to three buttons in one row:\n"
    "Button text 1 - https://www.example.com/ | "
    "Button text 2 - https://www.example2.com/\n\n"
    "Use Cancel to return to the post."
)
BUTTON_STYLE_MAP = {
    "green": KeyboardButtonStyle.SUCCESS,
    "blue": KeyboardButtonStyle.PRIMARY,
    "red": KeyboardButtonStyle.DANGER,
}


def load_targets() -> dict[str, set[int]]:
    if not TARGETS_FILE.exists():
        return {"users": set(), "groups": set(), "channels": set()}

    try:
        raw = json.loads(TARGETS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Recipient data must be a JSON object.")

        targets: dict[str, set[int]] = {}
        for bucket in ("users", "groups", "channels"):
            values = raw.get(bucket, [])
            if not isinstance(values, list):
                raise ValueError(f"Recipient data for {bucket} must be a list.")
            if any(isinstance(value, bool) for value in values):
                raise ValueError(f"Recipient IDs for {bucket} must be integers.")
            targets[bucket] = {int(value) for value in values}
        return targets
    except (OSError, UnicodeError, TypeError, ValueError) as error:
        logger.exception("Unable to load broadcast recipients from %s", TARGETS_FILE)
        raise RuntimeError(
            f"Unable to load broadcast recipients from {TARGETS_FILE}."
        ) from error


def save_targets(targets: dict[str, set[int]]) -> None:
    TARGETS_FILE.write_text(
        json.dumps(
            {
                "users": sorted(targets["users"]),
                "groups": sorted(targets["groups"]),
                "channels": sorted(targets["channels"]),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def register_chat(chat_id: int, chat_type: str) -> None:
    bucket = {
        "private": "users",
        "group": "groups",
        "supergroup": "groups",
        "channel": "channels",
    }.get(chat_type)
    if bucket is None:
        return

    targets = load_targets()
    if chat_id not in targets[bucket]:
        targets[bucket].add(chat_id)
        save_targets(targets)


def unregister_chat(chat_id: int) -> None:
    targets = load_targets()
    changed = False
    for bucket in ("users", "groups", "channels"):
        if chat_id in targets[bucket]:
            targets[bucket].remove(chat_id)
            changed = True
    if changed:
        save_targets(targets)


def load_group_ui_owners() -> dict[int, int]:
    if not GROUP_UI_OWNERS_FILE.exists():
        return {}

    try:
        raw = json.loads(GROUP_UI_OWNERS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Group UI owner data must be a JSON object.")

        owners: dict[int, int] = {}
        for chat_id, user_id in raw.items():
            parsed_chat_id = int(chat_id)
            if isinstance(user_id, bool):
                raise ValueError("Group UI owner IDs must be integers.")
            parsed_user_id = int(user_id)
            if parsed_user_id <= 0:
                raise ValueError("Group UI owner IDs must be positive.")
            owners[parsed_chat_id] = parsed_user_id
        return owners
    except (OSError, UnicodeError, TypeError, ValueError) as error:
        logger.exception(
            "Unable to load group UI owners from %s", GROUP_UI_OWNERS_FILE
        )
        raise RuntimeError(
            f"Unable to load group UI owners from {GROUP_UI_OWNERS_FILE}."
        ) from error


def save_group_ui_owners(owners: dict[int, int]) -> None:
    GROUP_UI_OWNERS_FILE.write_text(
        json.dumps(
            {str(chat_id): user_id for chat_id, user_id in owners.items()},
            indent=2,
        ),
        encoding="utf-8",
    )


def claim_group_ui_owner(chat_id: int, user_id: int) -> int:
    owners = load_group_ui_owners()
    owner_id = owners.get(chat_id)
    if owner_id is None:
        owners[chat_id] = user_id
        save_group_ui_owners(owners)
        return user_id
    return owner_id


def release_group_ui_owner(chat_id: int) -> None:
    owners = load_group_ui_owners()
    if chat_id in owners:
        del owners[chat_id]
        save_group_ui_owners(owners)


def ensure_tracking_files() -> None:
    if not TARGETS_FILE.is_file():
        save_targets({"users": set(), "groups": set(), "channels": set()})
    if not GROUP_UI_OWNERS_FILE.is_file():
        save_group_ui_owners({})


async def authorize_group_button(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    query = update.callback_query
    message = query.message if query else None
    if message is None or message.chat.type not in {"group", "supergroup"}:
        return True

    user = update.effective_user
    owner_id = context.chat_data.get(GROUP_UI_OWNER_KEY)
    if owner_id is None:
        owner_id = load_group_ui_owners().get(message.chat.id)
        if owner_id is not None:
            context.chat_data[GROUP_UI_OWNER_KEY] = owner_id

    if user is None or owner_id is None or user.id != owner_id:
        await query.answer(
            "You don't have permission to do this operation.",
            show_alert=True,
        )
        return False
    return True


def parse_url_buttons(raw_text: str) -> list[list[InlineKeyboardButton]]:
    rows: list[list[InlineKeyboardButton]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split("|") if part.strip()]
        if len(parts) > 3:
            raise ValueError("You can add up to 3 buttons per row using |.")

        row: list[InlineKeyboardButton] = []
        for part in parts:
            style = KeyboardButtonStyle.PRIMARY
            style_match = re.search(
                r"\s*-\s*style\s*:\s*(green|blue|red)\s*$",
                part,
                flags=re.IGNORECASE,
            )
            if style_match:
                style = BUTTON_STYLE_MAP[style_match.group(1).lower()]
                part = part[: style_match.start()].strip()

            if " - " not in part:
                raise ValueError(
                    f"Invalid button format: '{part}'. "
                    "Use: Button text - https://example.com/"
                )
            label, url = part.rsplit(" - ", 1)
            label = label.strip()
            url = url.strip()
            parsed_url = urlsplit(url)
            if (
                not label
                or len(label) > 64
                or parsed_url.scheme not in {"http", "https"}
                or not parsed_url.netloc
            ):
                raise ValueError(
                    f"Invalid label or URL in: '{part}'. "
                    "Use a label of 1-64 characters and an http(s) URL."
                )

            row.append(InlineKeyboardButton(label, url=url, style=style))

        if row:
            rows.append(row)

    if not rows:
        raise ValueError("No valid buttons found.")
    return rows


def bc_builder_keyboard(has_buttons: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Edit URL Buttons" if has_buttons else "Add URL Buttons",
                    callback_data="bc:add_btns",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    "Preview",
                    callback_data="bc:preview",
                    style=KeyboardButtonStyle.SUCCESS,
                ),
            ],
            [
                InlineKeyboardButton(
                    "Select Target & Send",
                    callback_data="bc:targets",
                    style=KeyboardButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(
                    "Cancel Broadcast",
                    callback_data="bc:abort",
                    style=KeyboardButtonStyle.DANGER,
                )
            ],
        ]
    )


def bc_cancel_to_post_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Cancel",
                    callback_data="bc:back_post",
                    style=KeyboardButtonStyle.DANGER,
                )
            ]
        ]
    )


def bc_targets_keyboard(
    targets: dict[str, set[int]],
) -> InlineKeyboardMarkup:
    user_count = len(targets["users"])
    group_count = len(targets["groups"])
    channel_count = len(targets["channels"])
    total_count = len(
        targets["users"] | targets["groups"] | targets["channels"]
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"Users ({user_count})",
                    callback_data="bc:send:users",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    f"Groups ({group_count})",
                    callback_data="bc:send:groups",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
            ],
            [
                InlineKeyboardButton(
                    f"Channels ({channel_count})",
                    callback_data="bc:send:channels",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    f"All ({total_count})",
                    callback_data="bc:send:all",
                    style=KeyboardButtonStyle.SUCCESS,
                ),
            ],
            [
                InlineKeyboardButton(
                    "Back to Post",
                    callback_data="bc:back_post",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    "Cancel",
                    callback_data="bc:abort",
                    style=KeyboardButtonStyle.DANGER,
                ),
            ],
        ]
    )


async def send_broadcast_draft(
    bot: Any,
    chat_id: int,
    draft: dict[str, Any],
) -> None:
    buttons = draft.get("buttons") or []
    reply_markup = InlineKeyboardMarkup(buttons) if buttons else None
    media_type = draft.get("media_type")
    file_id = draft.get("file_id")
    caption = draft.get("text") or None

    if media_type == "photo":
        await bot.send_photo(
            chat_id=chat_id,
            photo=file_id,
            caption=caption,
            reply_markup=reply_markup,
        )
    elif media_type == "video":
        await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=caption,
            reply_markup=reply_markup,
        )
    elif media_type == "document":
        await bot.send_document(
            chat_id=chat_id,
            document=file_id,
            caption=caption,
            reply_markup=reply_markup,
        )
    else:
        if not caption:
            raise ValueError("A text broadcast cannot be empty.")
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            reply_markup=reply_markup,
        )


async def deliver_backup_files(
    bot: Any,
    chat_id: int,
    files: list[Path],
    caption_prefix: str,
) -> tuple[int, int]:
    sent = 0
    failed = 0
    for path in files:
        try:
            await bot.send_document(
                chat_id=chat_id,
                document=path,
                caption=f"{caption_prefix}: {path.name}",
            )
            sent += 1
        except (OSError, TelegramError) as error:
            logger.warning(
                "Backup delivery failed for %s: %s", path.name, error
            )
            failed += 1
    return sent, failed


async def backup_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user = update.effective_user
    message = update.effective_message
    if message is None:
        return
    if user is None or user.id not in OWNER_IDS:
        await message.reply_text("You are not authorized to use /backup.")
        return
    if message.chat.type != "private":
        await message.reply_text(
            "For privacy, request backups in a private chat with the bot."
        )
        return

    try:
        ensure_tracking_files()
    except OSError:
        logger.exception("Could not prepare tracking files for manual backup.")
        await message.reply_text(
            "I couldn't prepare the backup files. Check the bot's file permissions."
        )
        return
    files = [
        path
        for path in (TARGETS_FILE, GROUP_UI_OWNERS_FILE)
        if path.is_file()
    ]
    if not files:
        await message.reply_text("No backup files exist yet.")
        return

    sent, failed = await deliver_backup_files(
        context.bot, message.chat_id, files, "Requested backup"
    )
    missing = [
        path.name
        for path in (TARGETS_FILE, GROUP_UI_OWNERS_FILE)
        if not path.is_file()
    ]
    result = f"Backup complete. Sent: {sent}. Failed: {failed}."
    if missing:
        result += f"\nNot created yet: {', '.join(missing)}."
    await message.reply_text(result)


async def daily_backup_job(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    try:
        ensure_tracking_files()
    except OSError:
        logger.exception("Could not prepare tracking files for daily backup.")
        return

    files = [
        path
        for path in (TARGETS_FILE, GROUP_UI_OWNERS_FILE)
        if path.is_file()
    ]
    if not files:
        logger.warning("Daily backup skipped because no tracking files exist.")
        return

    for owner_id in sorted(OWNER_IDS):
        sent, failed = await deliver_backup_files(
            context.bot, owner_id, files, "Daily backup"
        )
        if failed:
            logger.warning(
                "Daily backup to an owner completed with %s failure(s); sent %s file(s).",
                failed,
                sent,
            )


def is_promoted_offer(item: dict[str, Any]) -> bool:
    adv = item.get("adv")
    advertiser = item.get("advertiser")
    return bool(
        (isinstance(adv, dict) and adv.get("isPromoted"))
        or (
            isinstance(advertiser, dict)
            and advertiser.get("proMerchant")
        )
    )


def get_ads(
    side: str,
    asset: str,
    page: int,
    fiat: str = DEFAULT_FIAT,
    include_ads: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    response = requests.post(
        BINANCE_P2P_URL,
        json={
            "asset": asset,
            "fiat": fiat,
            "tradeType": side,
            "page": page,
            "rows": ROWS_PER_PAGE,
            "payTypes": [],
            "merchantCheck": False,
            "proMerchantAds": False,
        },
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("Binance returned an unexpected response.")

    ads = [
        item
        for item in data
        if isinstance(item, dict)
        and isinstance(item.get("adv"), dict)
        and (include_ads or not is_promoted_offer(item))
    ]
    return ads, len(data) >= ROWS_PER_PAGE


def normalize_coin_symbol(coin: str) -> str:
    symbol = coin.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,15}", symbol):
        raise ValueError("Use a valid coin symbol, such as BTC or ETH.")
    return symbol


def p2p_asset_prompt(page: int) -> str:
    page_count = (len(P2P_ASSETS) + ASSET_PAGE_SIZE - 1) // ASSET_PAGE_SIZE
    return f"{P2P_ASSET_PROMPT}\n\nCoin list page {page} of {page_count}."


def get_asset_price(coin: str) -> Decimal:
    symbol = f"{normalize_coin_symbol(coin)}USDT"
    response = requests.get(
        BINANCE_SPOT_PRICE_URL,
        params={"symbol": symbol},
        timeout=10,
    )
    if response.status_code == 400:
        try:
            error = response.json()
        except requests.exceptions.JSONDecodeError:
            response.raise_for_status()
        if isinstance(error, dict) and error.get("code") == -1121:
            raise ValueError(
                f"No Binance Spot {symbol} market was found."
            )
    response.raise_for_status()

    data = response.json()
    if not isinstance(data, dict) or data.get("symbol") != symbol:
        raise ValueError("Binance returned an unexpected price response.")
    try:
        price = Decimal(str(data["price"]))
    except (InvalidOperation, KeyError, TypeError, ValueError) as error:
        raise ValueError("Binance returned an invalid price.") from error
    if not price.is_finite() or price <= 0:
        raise ValueError("Binance returned an invalid price.")
    return price


def format_rate(value: Any) -> str | None:
    if value is None:
        return None

    try:
        rate = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        logger.warning("Ignoring invalid Binance rate value %r", value)
        return None

    if not rate.is_finite() or not Decimal("0") <= rate <= Decimal("1"):
        logger.warning("Ignoring Binance rate outside the range 0 to 1: %r", value)
        return None

    percentage = (rate * Decimal("100")).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP
    )
    return f"{percentage.normalize():f}%"


def format_ads(
    side: str,
    asset: str,
    fiat: str,
    page: int,
    ads: list[dict[str, Any]],
    include_ads: bool = False,
) -> str:
    lines = [f"Binance P2P {side} {asset} ({fiat}) - Page {page}"]
    counterparty = "Seller" if side == "BUY" else "Buyer"
    first_number = (page - 1) * ROWS_PER_PAGE + 1
    for index, item in enumerate(ads, start=first_number):
        ad = item["adv"]
        advertiser = item.get("advertiser", {})
        methods = ad.get("tradeMethods", [])
        if not isinstance(advertiser, dict):
            advertiser = {}
        if not isinstance(methods, list):
            methods = []

        payment_methods = [
            method["identifier"]
            for method in methods
            if isinstance(method, dict)
            and isinstance(method.get("identifier"), str)
        ]
        name = advertiser.get("nickName", "Unknown advertiser")
        advertiser_tag = (
            "[Advertiser] " if include_ads and is_promoted_offer(item) else ""
        )
        lines.extend(
            [
                "",
                f"{index}. {advertiser_tag}{counterparty}: {name}",
                f'   Price: {ad.get("price", "N/A")} {fiat} per {asset}',
            ]
        )

        minimum = ad.get("minSingleTransAmount")
        maximum = ad.get("maxSingleTransAmount")
        if minimum is not None or maximum is not None:
            lines.append(
                f"   Order limits: {fiat} {minimum or 'N/A'} - "
                f"{maximum or 'N/A'}"
            )

        available = ad.get("surplusAmount")
        if available is not None:
            lines.append(f"   Available: {available} {asset}")

        if payment_methods:
            lines.append(f"   Payment: {', '.join(payment_methods)}")
        else:
            lines.append("   Payment: Check listing on Binance")

        if isinstance(advertiser, dict):
            user_type = advertiser.get("userType")
            if isinstance(user_type, str) and user_type:
                lines.append(f"   Account: {user_type.title()}")

            user_grade = advertiser.get("userGrade")
            if user_grade is not None:
                lines.append(f"   Merchant level: {user_grade}")

            order_count = advertiser.get("monthOrderCount")
            if order_count is not None:
                lines.append(f"   Orders this month: {order_count}")

            completion_rate = format_rate(advertiser.get("monthFinishRate"))
            if completion_rate is not None:
                lines.append(f"   Completion rate: {completion_rate}")

            positive_rate = format_rate(advertiser.get("positiveRate"))
            if positive_rate is not None:
                lines.append(f"   Positive feedback: {positive_rate}")

        pay_time = ad.get("payTimeLimit")
        if pay_time is not None:
            lines.append(f"   Payment time limit: {pay_time} minutes")

    if not ads:
        lines.append("No listings found on this page.")
    lines.extend(
        [
            "",
            "Verify the payment details and terms on Binance before trading.",
            "Never release crypto until payment is confirmed.",
        ]
    )
    return "\n".join(lines)


def main_keyboard(bot_username: Optional[str] = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                FIND_P2P_BUTTON,
                callback_data="menu:FIND",
                style=KeyboardButtonStyle.SUCCESS,
            )
        ],
        [
            InlineKeyboardButton(
                ASSET_PRICES_BUTTON,
                callback_data="menu:PRICES",
                style=KeyboardButtonStyle.PRIMARY,
            ),
            InlineKeyboardButton(
                HELP_BUTTON,
                callback_data="menu:HELP",
                style=KeyboardButtonStyle.PRIMARY,
            ),
        ],
    ]
    if bot_username:
        rows.append(
            [
                InlineKeyboardButton(
                    "Add to Group",
                    url=f"https://t.me/{bot_username}?startgroup=menu",
                    style=KeyboardButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    "Add to Channel",
                    callback_data="menu:CHANNEL",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
            ]
        )
    return InlineKeyboardMarkup(rows)


def channel_setup_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Back to menu",
                    callback_data="menu:HOME",
                    style=KeyboardButtonStyle.PRIMARY,
                )
            ]
        ]
    )


def p2p_side_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Buy",
                    callback_data="p2p:side:BUY",
                    style=KeyboardButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    "Sell",
                    callback_data="p2p:side:SELL",
                    style=KeyboardButtonStyle.DANGER,
                ),
            ],
            [
                InlineKeyboardButton(
                    "Back to menu",
                    callback_data="menu:HOME",
                    style=KeyboardButtonStyle.PRIMARY,
                )
            ],
        ]
    )


def p2p_asset_keyboard(side: str, page: int = 1) -> InlineKeyboardMarkup:
    start = (page - 1) * ASSET_PAGE_SIZE
    assets = P2P_ASSETS[start : start + ASSET_PAGE_SIZE]
    rows = [
        [
            InlineKeyboardButton(
                asset,
                callback_data=f"p2p:asset:{side}:{asset}",
                style=KeyboardButtonStyle.PRIMARY,
            )
            for asset in assets[index : index + 2]
        ]
        for index in range(0, len(assets), 2)
    ]
    navigation = []
    if page > 1:
        navigation.append(
            InlineKeyboardButton(
                "Previous",
                callback_data=f"p2p:assets:{side}:{page - 1}",
                style=KeyboardButtonStyle.PRIMARY,
            )
        )
    if start + ASSET_PAGE_SIZE < len(P2P_ASSETS):
        navigation.append(
            InlineKeyboardButton(
                "Next",
                callback_data=f"p2p:assets:{side}:{page + 1}",
                style=KeyboardButtonStyle.SUCCESS,
            )
        )
    if navigation:
        rows.append(navigation)
    rows.append(
        [
            InlineKeyboardButton(
                "Back",
                callback_data="p2p:back",
                style=KeyboardButtonStyle.PRIMARY,
            ),
            InlineKeyboardButton(
                "Cancel",
                callback_data="p2p:cancel",
                style=KeyboardButtonStyle.DANGER,
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def price_navigation_keyboard(page: int, has_next: bool) -> InlineKeyboardMarkup:
    navigation = []
    if page > 1:
        navigation.append(
            InlineKeyboardButton(
                "Previous",
                callback_data=f"prices:{page - 1}",
                style=KeyboardButtonStyle.PRIMARY,
            )
        )
    if has_next:
        navigation.append(
            InlineKeyboardButton(
                "Next",
                callback_data=f"prices:{page + 1}",
                style=KeyboardButtonStyle.SUCCESS,
            )
        )

    rows = [navigation] if navigation else []
    rows.append(
        [
            InlineKeyboardButton(
                "Cancel",
                callback_data="menu:HOME",
                style=KeyboardButtonStyle.DANGER,
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def price_result_keyboard(coin: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Open on Binance",
                    url=f"https://www.binance.com/en/trade/{coin}_USDT?type=spot",
                    style=KeyboardButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    "All prices",
                    callback_data="prices:1",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
            ]
        ]
    )


def format_price_text(coin: str, price: Decimal) -> str:
    formatted_price = format(price.normalize(), "f")
    return f"Binance Spot price: 1 {coin} = {formatted_price} USDT"


async def show_price_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    page: int,
) -> None:
    message = update.effective_message
    query = update.callback_query
    if message is None:
        return
    if query:
        await query.answer()

    start = (page - 1) * PRICE_PAGE_SIZE
    assets = PRICE_ASSETS[start : start + PRICE_PAGE_SIZE]
    results = await asyncio.gather(
        *(asyncio.to_thread(get_asset_price, asset) for asset in assets),
        return_exceptions=True,
    )

    page_count = (len(PRICE_ASSETS) + PRICE_PAGE_SIZE - 1) // PRICE_PAGE_SIZE
    lines = [f"Binance Spot prices in USDT - Page {page} of {page_count}", ""]
    for asset, result in zip(assets, results):
        if isinstance(result, Decimal):
            price = format(result.normalize(), "f")
            lines.append(f"{asset}: {price} USDT")
        elif isinstance(result, ValueError):
            logger.warning("Price unavailable for %s: %s", asset, result)
            lines.append(f"{asset}: unavailable")
        elif isinstance(result, requests.RequestException):
            logger.error("Price request failed for %s: %s", asset, result)
            lines.append(f"{asset}: temporarily unavailable")
        elif isinstance(result, BaseException):
            raise result
        else:
            raise TypeError(f"Unexpected Binance price result for {asset}.")

    has_next = start + PRICE_PAGE_SIZE < len(PRICE_ASSETS)
    text = "\n".join(lines)
    keyboard = price_navigation_keyboard(page, has_next)
    if query:
        if query.message and query.message.text != text:
            await query.edit_message_text(text, reply_markup=keyboard)
    else:
        await message.reply_text(text, reply_markup=keyboard)


def listing_keyboard(
    side: str,
    asset: str,
    fiat: str,
    page: int,
    has_next: bool,
    ads: list[dict[str, Any]],
    include_ads: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    counterparty = "Seller" if side == "BUY" else "Buyer"
    first_number = (page - 1) * ROWS_PER_PAGE + 1
    for index, item in enumerate(ads, start=first_number):
        advertiser = item.get("advertiser", {})
        if not isinstance(advertiser, dict):
            continue

        profile_id = advertiser.get("userNo") or advertiser.get("advertiserNo")
        if isinstance(profile_id, bool) or not isinstance(profile_id, (str, int)):
            continue
        profile_id = str(profile_id).strip()
        if not profile_id:
            continue

        profile_url = (
            "https://p2p.binance.com/en/advertiserDetail?"
            + urlencode({"advertiserNo": profile_id})
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"View {counterparty.lower()} #{index} profile",
                    url=profile_url,
                    style=KeyboardButtonStyle.PRIMARY,
                )
            ]
        )

    navigation = []
    if page > 1:
        navigation.append(
            InlineKeyboardButton(
                "Previous",
                callback_data=(
                    f"p2p:list:{side}:{asset}:{fiat}:{page - 1}:"
                    f"{int(include_ads)}"
                ),
                style=KeyboardButtonStyle.PRIMARY,
            )
        )
    if has_next:
        navigation.append(
            InlineKeyboardButton(
                "Next",
                callback_data=(
                    f"p2p:list:{side}:{asset}:{fiat}:{page + 1}:"
                    f"{int(include_ads)}"
                ),
                style=KeyboardButtonStyle.SUCCESS,
            )
        )
    if navigation:
        rows.append(navigation)

    next_flag = 0 if include_ads else 1
    rows.append(
        [
            InlineKeyboardButton(
                "Hide Ads" if include_ads else "View with Ads",
                callback_data=(
                    f"p2p:list:{side}:{asset}:{fiat}:{page}:{next_flag}"
                ),
                style=KeyboardButtonStyle.PRIMARY,
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "Refresh",
                callback_data=(
                    f"p2p:list:{side}:{asset}:{fiat}:{page}:"
                    f"{int(include_ads)}"
                ),
                style=KeyboardButtonStyle.PRIMARY,
            ),
            InlineKeyboardButton(
                "Open on Binance",
                url=(
                    f"https://p2p.binance.com/en/trade/"
                    f"{side.lower()}/{asset}?fiat={fiat}"
                ),
                style=(
                    KeyboardButtonStyle.SUCCESS
                    if side == "BUY"
                    else KeyboardButtonStyle.DANGER
                ),
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "Change coin",
                callback_data=f"p2p:assets:{side}:1",
                style=KeyboardButtonStyle.PRIMARY,
            ),
            InlineKeyboardButton(
                "Cancel",
                callback_data="p2p:cancel",
                style=KeyboardButtonStyle.DANGER,
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("p2p_side", None)
    chat = update.effective_chat
    if chat:
        register_chat(chat.id, chat.type)
    message = update.effective_message
    if message:
        user = update.effective_user
        if chat and chat.type in {"group", "supergroup"} and user:
            owner_id = claim_group_ui_owner(chat.id, user.id)
            context.chat_data[GROUP_UI_OWNER_KEY] = owner_id
            if owner_id != user.id:
                await message.reply_text(
                    "You don't have permission to use this group's bot "
                    "buttons. Only the person who first used /start can "
                    "operate them."
                )
                return

        name = user.first_name if user else "there"
        group_notice = (
            " Only you can use this group's bot buttons."
            if chat and chat.type in {"group", "supergroup"}
            else ""
        )
        await message.reply_text(
            f"Hi {name}! Welcome to the Binance P2P offer finder.\n"
            "Tap Find Buy/Sell Offers to choose a side and coin. "
            "You can also use the commands in group chats."
            + group_notice,
            reply_markup=main_keyboard(context.bot.username),
        )


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("p2p_side", None)
    chat = update.effective_chat
    if chat:
        register_chat(chat.id, chat.type)
    message = update.effective_message
    user = update.effective_user
    if (
        chat
        and chat.type in {"group", "supergroup"}
        and message
        and user
    ):
        owner_id = load_group_ui_owners().get(chat.id)
        if owner_id is None or user.id != owner_id:
            await message.reply_text(
                "You don't have permission to use this group's bot buttons. "
                "Only the person who first used /start can operate them."
            )
            return
        context.chat_data[GROUP_UI_OWNER_KEY] = owner_id
    if message:
        await message.reply_text(
            "Choose an option to get started:",
            reply_markup=main_keyboard(context.bot.username),
        )


async def find_p2p(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    context.user_data.pop("p2p_side", None)
    if update.effective_message:
        await update.effective_message.reply_text(
            P2P_SIDE_PROMPT, reply_markup=p2p_side_keyboard()
        )


async def cancel_p2p_search(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    context.user_data.pop("p2p_side", None)
    if update.effective_message:
        await update.effective_message.reply_text(
            "P2P search cancelled. Choose an option to continue:",
            reply_markup=main_keyboard(context.bot.username),
        )


async def help_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    context.user_data.pop("p2p_side", None)
    if update.effective_message:
        await update.effective_message.reply_text(
            help_text_for(update),
            reply_markup=main_keyboard(context.bot.username),
        )


async def asset_prices_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    context.user_data.pop("p2p_side", None)
    await show_price_list(update, context, 1)


async def price_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    context.user_data.pop("p2p_side", None)
    message = update.effective_message
    if message is None:
        return
    args = context.args or []
    if not args:
        await show_price_list(update, context, 1)
        return
    if len(args) != 1:
        await message.reply_text(
            "Usage: /price BTC\nPrices are quoted in USDT.",
            reply_markup=price_navigation_keyboard(1, True),
        )
        return

    try:
        coin = normalize_coin_symbol(args[0])
        price = await asyncio.to_thread(get_asset_price, coin)
        text = format_price_text(coin, price)
        keyboard = price_result_keyboard(coin)
    except ValueError as error:
        text = str(error)
        keyboard = price_navigation_keyboard(1, True)
    except requests.RequestException:
        logger.exception("Failed to fetch Binance Spot price")
        text = "Couldn't fetch that price right now. Please try again later."
        keyboard = price_navigation_keyboard(1, True)

    await message.reply_text(text, reply_markup=keyboard)


async def show_ads(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    side: str,
    asset: str = "USDT",
    fiat: str = DEFAULT_FIAT,
    page: int = 1,
    include_ads: bool = False,
) -> None:
    message = update.effective_message
    query = update.callback_query
    if message is None:
        return

    if query:
        await query.answer()

    try:
        ads, has_next = await asyncio.to_thread(
            get_ads, side, asset, page, fiat, include_ads
        )
        text = format_ads(side, asset, fiat, page, ads, include_ads)
    except (requests.RequestException, ValueError, TypeError, KeyError):
        logger.exception("Failed to fetch Binance P2P %s listings", side)
        text = "Couldn't fetch listings right now. Please try again later."
        ads = []
        has_next = False

    keyboard = listing_keyboard(
        side, asset, fiat, page, has_next, ads, include_ads
    )
    if query:
        if query.message and query.message.text != text:
            await query.edit_message_text(
                text, reply_markup=keyboard
            )
        elif query.message:
            current_markup = (
                query.message.reply_markup.to_dict()
                if query.message.reply_markup
                else None
            )
            if current_markup != keyboard.to_dict():
                await query.edit_message_reply_markup(reply_markup=keyboard)
    else:
        await message.reply_text(text, reply_markup=keyboard)


async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("p2p_side", None)
    await show_ads(update, context, "BUY")


async def sell(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("p2p_side", None)
    await show_ads(update, context, "SELL")


async def p2p_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return
    if not await authorize_group_button(update, context):
        return

    parts = query.data.split(":")
    if parts[1] == "side":
        side = parts[2]
        context.user_data["p2p_side"] = side
        await query.answer()
        if query.message:
            await query.edit_message_text(
                p2p_asset_prompt(1),
                reply_markup=p2p_asset_keyboard(side, 1),
            )
    elif parts[1] == "assets":
        _, _, side, page_text = parts
        context.user_data["p2p_side"] = side
        await query.answer()
        if query.message:
            await query.edit_message_text(
                p2p_asset_prompt(int(page_text)),
                reply_markup=p2p_asset_keyboard(side, int(page_text)),
            )
    elif parts[1] == "asset":
        _, _, side, asset = parts
        context.user_data.pop("p2p_side", None)
        await show_ads(update, context, side, asset)
    elif parts[1] == "list":
        _, _, side, asset, fiat, page_text, *flag_parts = parts
        ads_flag = flag_parts[0] if flag_parts else "0"
        await show_ads(
            update,
            context,
            side,
            asset,
            fiat,
            int(page_text),
            include_ads=(ads_flag == "1"),
        )
    elif parts[1] == "back":
        context.user_data.pop("p2p_side", None)
        await query.answer()
        if query.message:
            await query.edit_message_text(
                P2P_SIDE_PROMPT, reply_markup=p2p_side_keyboard()
            )
    elif parts[1] == "cancel":
        context.user_data.pop("p2p_side", None)
        await query.answer()
        if query.message:
            await query.edit_message_text(
                "P2P search cancelled. Choose an option to continue:",
                reply_markup=main_keyboard(context.bot.username),
            )


async def main_menu_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return
    if not await authorize_group_button(update, context):
        return

    if query.data == "menu:FIND":
        context.user_data.pop("p2p_side", None)
        await query.answer()
        if query.message:
            await query.edit_message_text(
                P2P_SIDE_PROMPT, reply_markup=p2p_side_keyboard()
            )
    elif query.data == "menu:BUY":
        await show_ads(update, context, "BUY")
    elif query.data == "menu:SELL":
        await show_ads(update, context, "SELL")
    elif query.data == "menu:HELP":
        await query.answer()
        if update.effective_message:
            await update.effective_message.reply_text(
                help_text_for(update),
                reply_markup=main_keyboard(context.bot.username),
            )
    elif query.data == "menu:CHANNEL":
        await query.answer()
        if query.message:
            username = context.bot.username
            channel_name = f"@{username}" if username else "this bot"
            await query.edit_message_text(
                f"To add {channel_name} to a channel, open the channel's "
                "admin settings, choose Administrators > Add Admin, and "
                "select the bot. Afterward, forward any channel post to the "
                "bot in a private chat to register the channel. "
                "Channel messages are public; use a group for shared "
                "interactive offer searches.",
                reply_markup=channel_setup_keyboard(),
            )
    elif query.data == "menu:PRICES":
        await asset_prices_menu(update, context)
    elif query.data == "menu:HOME":
        context.user_data.pop("p2p_side", None)
        await query.answer()
        if query.message:
            await query.edit_message_text(
                "Choose an option to get started:",
                reply_markup=main_keyboard(context.bot.username),
            )


async def price_list_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return
    if not await authorize_group_button(update, context):
        return

    await show_price_list(update, context, int(query.data.split(":", 1)[1]))


async def price_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return
    if not await authorize_group_button(update, context):
        return

    coin = query.data.split(":", 1)[1]
    await query.answer()
    try:
        price = await asyncio.to_thread(get_asset_price, coin)
        text = format_price_text(coin, price)
        keyboard = price_result_keyboard(coin)
    except ValueError as error:
        text = str(error)
        keyboard = price_navigation_keyboard(1, True)
    except requests.RequestException:
        logger.exception("Failed to fetch Binance Spot price for %s", coin)
        text = "Couldn't fetch that price right now. Please try again later."
        keyboard = price_navigation_keyboard(1, True)

    if query.message:
        await query.edit_message_text(text, reply_markup=keyboard)


async def broadcast_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user = update.effective_user
    message = update.effective_message
    if message is None:
        return
    if user is None or user.id not in OWNER_IDS:
        await message.reply_text("You are not authorized to use /broadcast.")
        return
    if message.chat.type != "private":
        await message.reply_text(
            "For privacy, start and manage broadcasts in a private chat with the bot."
        )
        return

    context.user_data["bc_draft"] = {
        "media_type": None,
        "file_id": None,
        "text": "",
        "buttons": [],
    }
    context.user_data["bc_state"] = "awaiting_post"
    context.user_data["bc_chat_id"] = message.chat_id
    await message.reply_text(
        "Create a broadcast post:\n"
        "Send text, or send a photo, video, or document with an optional caption.",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Cancel",
                        callback_data="bc:abort",
                        style=KeyboardButtonStyle.DANGER,
                    )
                ]
            ]
        ),
    )


async def handle_broadcast_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    user = update.effective_user
    message = update.effective_message
    state = context.user_data.get("bc_state")
    if (
        user is None
        or message is None
        or user.id not in OWNER_IDS
        or state not in {"awaiting_post", "awaiting_buttons"}
        or message.chat.type != "private"
        or context.user_data.get("bc_chat_id") != message.chat_id
    ):
        return False

    draft = context.user_data.get("bc_draft")
    if not isinstance(draft, dict):
        context.user_data.pop("bc_state", None)
        context.user_data.pop("bc_chat_id", None)
        await message.reply_text(
            "Broadcast draft is unavailable. Send /broadcast to start again."
        )
        return True

    if state == "awaiting_post":
        if message.photo:
            draft["media_type"] = "photo"
            draft["file_id"] = message.photo[-1].file_id
            draft["text"] = message.caption or ""
        elif message.video:
            draft["media_type"] = "video"
            draft["file_id"] = message.video.file_id
            draft["text"] = message.caption or ""
        elif message.document:
            draft["media_type"] = "document"
            draft["file_id"] = message.document.file_id
            draft["text"] = message.caption or ""
        elif message.text and message.text.strip():
            draft["media_type"] = None
            draft["file_id"] = None
            draft["text"] = message.text
        else:
            await message.reply_text(
                "Send non-empty text, a photo, a video, or a document."
            )
            return True

        context.user_data["bc_state"] = "ready"
        await message.reply_text(
            "Post saved. Add URL buttons, preview it, or select a target.",
            reply_markup=bc_builder_keyboard(bool(draft.get("buttons"))),
        )
        return True

    if not message.text:
        await message.reply_text(
            "Send the button list as text.",
            reply_markup=bc_cancel_to_post_keyboard(),
        )
        return True
    try:
        draft["buttons"] = parse_url_buttons(message.text)
    except ValueError as error:
        await message.reply_text(
            f"{error}\n\n{URL_BUTTON_PROMPT}",
            reply_markup=bc_cancel_to_post_keyboard(),
        )
        return True

    context.user_data["bc_state"] = "ready"
    await message.reply_text(
        "URL buttons attached. Preview the post or select a target.",
        reply_markup=bc_builder_keyboard(True),
    )
    return True


async def broadcast_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    user = update.effective_user
    if query is None or query.data is None:
        return
    if user is None or user.id not in OWNER_IDS:
        await query.answer("Unauthorized.", show_alert=True)
        return

    message = query.message
    if (
        message is None
        or message.chat.type != "private"
        or context.user_data.get("bc_chat_id") != message.chat_id
    ):
        await query.answer(
            "Manage broadcasts in the private chat with the bot.",
            show_alert=True,
        )
        return

    await query.answer()
    draft = context.user_data.get("bc_draft")
    action = query.data
    if action == "bc:abort":
        context.user_data.pop("bc_draft", None)
        context.user_data.pop("bc_state", None)
        context.user_data.pop("bc_chat_id", None)
        await query.edit_message_text("Broadcast cancelled.")
        return

    if not isinstance(draft, dict):
        await query.edit_message_text(
            "No active draft. Send /broadcast to start."
        )
        return

    if action == "bc:add_btns":
        context.user_data["bc_state"] = "awaiting_buttons"
        await query.edit_message_text(
            URL_BUTTON_PROMPT,
            reply_markup=bc_cancel_to_post_keyboard(),
        )
    elif action == "bc:back_post":
        context.user_data["bc_state"] = "ready"
        await query.edit_message_text(
            "Back to your post. Choose an action below:",
            reply_markup=bc_builder_keyboard(bool(draft.get("buttons"))),
        )
    elif action == "bc:preview":
        try:
            await send_broadcast_draft(context.bot, message.chat_id, draft)
        except (TelegramError, ValueError):
            logger.exception("Failed to preview a broadcast")
            await message.reply_text(
                "Preview failed. Check the post text, media, and URL buttons."
            )
            return
        await message.reply_text(
            "Preview above. Ready to send or edit?",
            reply_markup=bc_builder_keyboard(bool(draft.get("buttons"))),
        )
    elif action == "bc:targets":
        targets = load_targets()
        await query.edit_message_text(
            "Choose who should receive this broadcast:",
            reply_markup=bc_targets_keyboard(targets),
        )
    elif action.startswith("bc:send:"):
        target_key = action.split(":", 2)[2]
        if target_key not in {"users", "groups", "channels", "all"}:
            await query.edit_message_text("Invalid broadcast target.")
            return

        targets = load_targets()
        if target_key == "all":
            recipients = (
                targets["users"] | targets["groups"] | targets["channels"]
            )
        else:
            recipients = targets[target_key]

        if not recipients:
            await query.edit_message_text(
                f"No saved {target_key} found yet.",
                reply_markup=bc_targets_keyboard(targets),
            )
            return

        sent = 0
        failed = 0
        for chat_id in sorted(recipients):
            try:
                await send_broadcast_draft(context.bot, chat_id, draft)
                sent += 1
            except Forbidden:
                unregister_chat(chat_id)
                release_group_ui_owner(chat_id)
                failed += 1
            except TelegramError as error:
                logger.warning("Broadcast delivery failed: %s", error)
                failed += 1
            await asyncio.sleep(0.05)

        context.user_data.pop("bc_draft", None)
        context.user_data.pop("bc_state", None)
        context.user_data.pop("bc_chat_id", None)
        await query.edit_message_text(
            f"Broadcast complete ({target_key}).\n"
            f"Sent: {sent}\nFailed/Removed: {failed}"
        )
    else:
        await query.edit_message_text("Unknown broadcast action.")


async def track_my_chat_member(
    update: Update, _context: ContextTypes.DEFAULT_TYPE
) -> None:
    member_update = update.my_chat_member
    if member_update is None:
        return

    chat = member_update.chat
    member = member_update.new_chat_member
    status = member.status
    if status in {"member", "administrator"} or (
        status == "restricted" and getattr(member, "is_member", False)
    ):
        register_chat(chat.id, chat.type)
    elif status in {"left", "kicked"} or status == "restricted":
        unregister_chat(chat.id)
        if chat.type in {"group", "supergroup"}:
            release_group_ui_owner(chat.id)


async def register_forwarded_channel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    message = update.effective_message
    if message is None or message.chat.type != "private":
        return False

    origin = message.forward_origin
    channel = (
        origin.chat if isinstance(origin, MessageOriginChannel) else None
    )
    if channel is None:
        legacy_origin = getattr(message, "forward_from_chat", None)
        if legacy_origin is not None and legacy_origin.type == "channel":
            channel = legacy_origin
    if channel is None:
        return False

    try:
        member = await context.bot.get_chat_member(
            chat_id=channel.id,
            user_id=context.bot.id,
        )
    except TelegramError as error:
        logger.warning(
            "Unable to verify bot admin status in forwarded channel: %s", error
        )
        await message.reply_text(
            "I couldn't verify my channel access. Confirm I'm a channel "
            "administrator, then forward a channel post again."
        )
        return True

    if member.status not in {"administrator", "creator"}:
        await message.reply_text(
            "I need to be a channel administrator before I can register it "
            "for broadcasts."
        )
        return True

    register_chat(channel.id, "channel")
    channel_name = channel.title or (
        f"@{channel.username}" if channel.username else str(channel.id)
    )
    await message.reply_text(
        f"Registered {channel_name} for broadcasts."
    )
    return True


async def handle_menu_button(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if await handle_broadcast_input(update, context):
        return
    if await register_forwarded_channel(update, context):
        return

    message = update.effective_message
    if message is None or message.text is None:
        return

    handlers = {
        BUY_BUTTON: buy,
        SELL_BUTTON: sell,
        FIND_P2P_BUTTON: find_p2p,
        ASSET_PRICES_BUTTON: asset_prices_menu,
        HELP_BUTTON: help_command,
    }
    handler = handlers.get(message.text)
    if handler:
        await handler(update, context)
        return

    side = context.user_data.get("p2p_side")
    if side is None:
        return

    try:
        asset = normalize_coin_symbol(message.text)
    except ValueError:
        await message.reply_text(
            "Enter a coin symbol such as BTC, ETH, or USDT, or choose one below.\n\n"
            + p2p_asset_prompt(1),
            reply_markup=p2p_asset_keyboard(side),
        )
        return

    context.user_data.pop("p2p_side", None)
    await show_ads(update, context, side, asset)


async def set_bot_commands(application: Application) -> None:
    commands = [
        BotCommand("start", "Greet me and show the buttons"),
        BotCommand("find", "Find P2P offers by side and coin"),
        BotCommand("buy", "Quick search for USDT buy offers"),
        BotCommand("sell", "Quick search for USDT sell offers"),
        BotCommand("price", "Browse prices or look up a coin"),
        BotCommand("prices", "Show the paginated asset price list"),
        BotCommand("menu", "Show the buttons"),
        BotCommand("help", "Show help"),
        BotCommand("cancel", "Cancel the current P2P search"),
    ]
    await application.bot.set_my_commands(commands)
    await application.bot.set_my_commands(
        commands, scope=BotCommandScopeAllGroupChats()
    )
    admin_commands = commands + [
        BotCommand("broadcast", "Create and send an admin broadcast"),
        BotCommand("backup", "Send tracking file backups now"),
    ]
    for owner_id in sorted(OWNER_IDS):
        try:
            await application.bot.set_my_commands(
                admin_commands,
                scope=BotCommandScopeChat(chat_id=owner_id),
            )
        except TelegramError as error:
            logger.warning(
                "Could not set private admin commands for one owner: %s", error
            )

    if OWNER_IDS:
        if application.job_queue is None:
            raise RuntimeError(
                "Install python-telegram-bot[job-queue] to enable daily backups."
            )
        application.job_queue.run_daily(
            daily_backup_job,
            time=time(hour=0, minute=0, tzinfo=timezone.utc),
            name="daily-tracking-file-backup",
        )


def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "Set TELEGRAM_BOT_TOKEN in .env or the environment "
            "before starting the bot."
        )

    application = (
        Application.builder()
        .token(token)
        .post_init(set_bot_commands)
        .build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("find", find_p2p))
    application.add_handler(CommandHandler("buy", buy))
    application.add_handler(CommandHandler("sell", sell))
    application.add_handler(CommandHandler("price", price_command))
    application.add_handler(CommandHandler("prices", asset_prices_menu))
    application.add_handler(CommandHandler("menu", menu))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("cancel", cancel_p2p_search))
    application.add_handler(CommandHandler("broadcast", broadcast_command))
    application.add_handler(CommandHandler("backup", backup_command))
    application.add_handler(
        MessageHandler(
            (
                filters.TEXT
                | filters.PHOTO
                | filters.VIDEO
                | filters.Document.ALL
                | filters.FORWARDED
            )
            & ~filters.COMMAND,
            handle_menu_button,
        )
    )
    application.add_handler(
        ChatMemberHandler(
            track_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER
        )
    )
    application.add_handler(
        CallbackQueryHandler(broadcast_callback, pattern=r"^bc:")
    )
    application.add_handler(
        CallbackQueryHandler(
            p2p_callback,
            pattern=(
                r"^p2p:(?:side:(?:BUY|SELL)|assets:(?:BUY|SELL):[1-9]\d*|"
                r"asset:(?:BUY|SELL):[A-Z0-9]{2,15}|"
                r"list:(?:BUY|SELL):[A-Z0-9]{2,15}:KES:[1-9]\d*"
                r"(?::[01])?|"
                r"back|cancel)$"
            ),
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            main_menu_callback,
            pattern=r"^menu:(FIND|BUY|SELL|PRICES|HELP|CHANNEL|HOME)$",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            price_list_callback, pattern=r"^prices:[1-9]\d*$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            price_callback, pattern=r"^price:[A-Z0-9]{2,15}$"
        )
    )
    application.run_polling(
        allowed_updates=["message", "callback_query", "my_chat_member"]
    )


if __name__ == "__main__":
    main()
