"""Доставка в Discord: скачивание → проверка байтов → отправка → запись в историю.

send_first_fitting — единственная точка отправки артов; анти-повтор здесь строгий:
резерв ДО скачивания, проверка MD5/SHA256 реальных байтов, неясный исход
отправки оставляет резерв (лучше пропуск, чем дубль).
"""
import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from io import BytesIO

import aiohttp
import nextcord
from nextcord.errors import NotFound

import config
import sources
import texts
import tg_source
import visual_duplicates
from selection import ShownMemory, post_uid, post_uids

logger = logging.getLogger("gelbooru_bot.delivery")

MB = 1024 * 1024
UPLOAD_MARGIN = 512 * 1024    # запас на embed и обёртку multipart
MAX_DOWNLOAD_TRIES = 8        # неудачных скачиваний за вызов; дубли не расходуют лимит
SEND_TIMEOUT = 180.0
DISCORD_MAX_FILES = 10        # Discord принимает максимум 10 вложений в сообщении
TG_DOWNLOAD_CONCURRENCY = 4   # файлы альбома Telegram качаются параллельно
DISCORD_HISTORY_TIMEOUT = 45.0  # ожидание одной страницы, а не всего канала
_BOORU_NAMES = {source.name.lower(): source.name
                for source in (sources.Gelbooru, sources.Safebooru, sources.Konachan)}
_BOORU_ATTACHMENT = re.compile(r"([a-z]+)_([0-9]+)\.[a-zA-Z0-9]+")
_BOORU_FOOTER = re.compile(r"(Gelbooru|Safebooru|Konachan) • ID ([0-9]+)")


def max_upload_size(interaction) -> int:
    """Лимит файла: 10 МБ, на серверах с бустом 2+ уровня — 50/100 МБ."""
    limit = 10 * MB
    guild = getattr(interaction, "guild", None)
    if guild is not None and (guild.premium_tier or 0) >= 2:
        limit = guild.filesize_limit
    if config.UPLOAD_CAP_MB:
        limit = min(limit, config.UPLOAD_CAP_MB * MB)
    return max(MB, limit - UPLOAD_MARGIN)


def content_uids(data: bytes) -> set[str]:
    """MD5 совпадает с метаданными API разных сайтов; SHA256 — точная проверка байтов."""
    return {hashlib.md5(data, usedforsecurity=False).hexdigest(),
            "sha256:" + hashlib.sha256(data).hexdigest()}


async def safe_followup(interaction, content=None, **kwargs):
    try:
        return await interaction.followup.send(content=content, **kwargs)
    except NotFound:
        logger.warning("[safe_followup] интеракция протухла")
    except Exception as error:
        logger.error("[safe_followup] %s: %s", type(error).__name__, error)
    return None


def _send_kwargs(payload: dict) -> dict:
    """payload → аргументы followup.send без пустых и служебных полей."""
    out = {k: payload[k] for k in ("content", "files") if payload.get(k)}
    out.update({k: payload[k] for k in ("embed", "file", "view") if payload.get(k) is not None})
    return out


def close_payload(payload: dict | None) -> None:
    if payload:
        for file in [*(payload.get("files") or []), payload.get("file")]:
            if file is not None:
                file.close()


async def send_first_fitting(memory: ShownMemory, interaction, scope: str, candidates, make_payload,
                             *, timeout: float | None = None):
    """Первый кандидат, который удалось скачать и отправить → (пост | None, причины)."""
    reasons: set[str] = set()
    failures = 0
    try:
        async with asyncio.timeout(SEND_TIMEOUT if timeout is None else timeout):
            for post in candidates:
                if failures >= MAX_DOWNLOAD_TRIES:
                    break
                ids = post_uids(post)
                token = memory.reserve(scope, ids)
                if token is None:
                    reasons.add("duplicate")
                    logger.info("[anti-repeat] заблокирован повтор %s в %s", post_uid(post), scope)
                    continue
                payload, delivery_started = None, False
                try:
                    payload, reason = await make_payload(post)
                    if payload is None:
                        failures += 1
                        reasons.add(reason or "error")
                        memory.failed(scope, ids)
                        continue
                    fingerprints = payload.get("_uids") or set()
                    if fingerprints and not memory.extend(scope, token, fingerprints):
                        memory.mark_blocked(token)
                        reasons.add("duplicate")
                        logger.info("[anti-repeat] совпали байты файла %s в %s", post_uid(post), scope)
                        continue
                    visuals = payload.get("_visuals") or []
                    if visuals and not memory.claim_visual(scope, token, visuals):
                        memory.mark_blocked(token)
                        reasons.add("duplicate")
                        logger.info("[anti-repeat] совпали изображения %s в %s", post_uid(post), scope)
                        continue
                    delivery_started = True
                    try:
                        message = await interaction.followup.send(**_send_kwargs(payload))
                        if payload.get("view") is not None:
                            payload["view"].message = message
                    except nextcord.HTTPException as error:
                        if error.status < 500:
                            delivery_started = False   # явный отказ — не «неясная доставка»
                        if error.status == 413:
                            failures += 1
                            reasons.add("too_big")
                            memory.failed(scope, ids)
                            continue
                        raise
                    memory.mark_sent(token)
                    logger.info("[anti-repeat] отправлен %s в %s", post_uid(post), scope)
                    return post, reasons
                finally:
                    if not delivery_started:
                        memory.release(token)
                    close_payload(payload)   # таймаут/сеть после начала отправки оставляет pending
    except TimeoutError:
        reasons.add("timeout")
    return None, reasons


# ── Booru ─────────────────────────────────────────────────────────────────────
@dataclass
class HistoryProgress:
    scanned: int = 0
    restored: int = 0
    error: str = ""
    timed_out: bool = False

    def summary(self) -> str:
        return f"Прочитано сообщений: {self.scanned}. Восстановлено ID: {self.restored}."


async def recover_booru_history(memory: ShownMemory, channel, scope: str,
                                bot_id: int, application_id: int, *,
                                permissions=None, progress: HistoryProgress | None = None) -> bool:
    """Дочитать публикации бота от последнего сохранённого сообщения до конца канала."""
    if progress is None:
        progress = HistoryProgress()
    progress.error = ""
    progress.timed_out = False
    member = getattr(getattr(channel, "guild", None), "me", None)
    if permissions is None and member is not None:
        permissions = channel.permissions_for(member)
    if permissions is not None and not (getattr(permissions, "view_channel", True)
                                        and permissions.read_message_history):
        progress.error = ("В этом канале боту нужны права «Просматривать канал» и "
                          "«Читать историю сообщений». Проверь настройки самого канала.")
        logger.warning("[anti-repeat] нет права читать историю Discord %s", scope)
        return False
    uids = set()
    # Без явного курсора nextcord 3.2.0 повторяет первую сотню сообщений.
    # Начинаем с самого старого, чтобы один ID служил и для Next, и для рестарта.
    last_message_id = memory.history_checkpoint(scope)
    scanned = 0
    loop = asyncio.get_running_loop()

    def save_page():
        progress.restored += memory.remember_many(scope, uids, discord_after=last_message_id)
        uids.clear()

    try:
        async with asyncio.timeout(DISCORD_HISTORY_TIMEOUT) as timer:
            async for message in channel.history(limit=None, after=nextcord.Object(id=last_message_id),
                                                 oldest_first=True):
                if message.id <= last_message_id:
                    logger.warning("[anti-repeat] Discord повторил страницу истории %s", scope)
                    progress.error = "Discord вернул повторную страницу истории. Сверка остановлена."
                    return False
                scanned += 1
                progress.scanned += 1
                last_message_id = message.id
                if message.author.id == bot_id or message.webhook_id == application_id:
                    for attachment in message.attachments:
                        match = _BOORU_ATTACHMENT.fullmatch(attachment.filename)
                        if match:
                            site, post_id = match.groups()
                            if site in _BOORU_NAMES:
                                uids.add(f"{_BOORU_NAMES[site]}:{post_id}")
                    for embed in message.embeds:
                        match = _BOORU_FOOTER.fullmatch(embed.footer.text or "")
                        if match:
                            site, post_id = match.groups()
                            uids.add(f"{site}:{post_id}")
                if scanned % 100 == 0:
                    save_page()
                    timer.reschedule(loop.time() + DISCORD_HISTORY_TIMEOUT)
                    if scanned % 1000 == 0:
                        logger.info("[anti-repeat] сверка %s: %s", scope, progress.summary())
    except (nextcord.HTTPException, TimeoutError, aiohttp.ClientError) as error:
        if scanned % 100:
            save_page()
        if isinstance(error, TimeoutError):
            progress.timed_out = True
            progress.error = "Таймаут чтения страницы Discord. Прогресс сохранён."
        elif isinstance(error, nextcord.HTTPException):
            progress.error = f"Discord не отдал историю (HTTP {error.status}, код {error.code})."
            if error.status == 403:
                progress.error += " Проверь доступ бота к этому каналу и его истории."
        else:
            progress.error = "Прервалось соединение с Discord. Прогресс сохранён."
        logger.warning("[anti-repeat] %s %s: %s %s after=%s", scope, type(error).__name__,
                       progress.error, progress.summary(), last_message_id)
        return False
    if scanned % 100:
        save_page()
    logger.info("[anti-repeat] история Discord %s: %s", scope, progress.summary())
    return True


def format_tags_preview(tags_str: str, limit: int = 14, maxlen: int = 950) -> str:
    """Теги поста → `tag` `tag` … +N (с обрезкой по длине поля embed)."""
    tags = (tags_str or "").split()
    text = " ".join(f"`{t}`" for t in tags[:limit])
    if len(tags) > limit:
        text += f" … +{len(tags) - limit}"
    return text[:maxlen]


def build_post_embed(source, post: dict, display_tag: str, size: int, filename: str,
                     reduced: bool) -> nextcord.Embed:
    """Embed: рейтинг, score, размер, разрешение, аффтор, теги, ссылки."""
    embed = nextcord.Embed(title="🖼 Результат по тегу", description=f"`{display_tag}`", color=0x00ff00)
    score = post.get("score")
    embed.add_field(name="📊 Score", value=str(score) if score is not None else "N/A", inline=True)
    embed.add_field(name="🔞 Рейтинг", value=texts.rating_label(post), inline=True)
    embed.add_field(name="📏 Размер", value=f"{size / MB:.1f} MB", inline=True)
    if post.get("width") and post.get("height"):
        embed.add_field(name="📐 Разрешение", value=f"{post['width']}×{post['height']}", inline=True)
    embed.add_field(name="👤 Аффтор", value=str(post.get("owner") or "—")[:100], inline=True)
    if reduced:
        embed.add_field(name="🗜 Версия", value="сжатая (оригинал не влез)", inline=True)
    links = f"[Открыть пост]({source.post_url(post)})"
    src = (post.get("source") or "").strip()
    if src.startswith("http") and " " not in src and len(src) < 500:
        links += f" • [Источник]({src})"
    embed.add_field(name="🔗 Ссылки", value=links, inline=False)
    preview = format_tags_preview(post.get("tags") or "")
    if preview:
        embed.add_field(name="🏷️ Теги", value=preview, inline=False)
    embed.set_image(url=f"attachment://{filename}")
    embed.set_footer(text=f"{source.name} • ID {post.get('id', '')}")
    return embed


async def build_booru_payload(source, post: dict, display_tag: str, max_size: int):
    """Скачивает медиа поста → (payload для отправки | None, причина неудачи)."""
    media, reason = await sources.fetch_media(source, post, max_size)
    if media is None:
        return None, reason
    size = len(media.data)
    filename = f"{source.name.lower()}_{post.get('id') or 'art'}.{media.ext}"
    payload = {"file": nextcord.File(BytesIO(media.data), filename=filename),
               "_uids": content_uids(media.data)}
    if not media.is_video:
        signature = await asyncio.to_thread(visual_duplicates.fingerprint, media.data)
        if signature:
            payload["_visuals"] = [signature]
    if media.is_video:
        payload["content"] = (f"🎬 **Видео** `{display_tag}` • 📊 {post.get('score', 'N/A')} • "
                              f"🔞 {texts.rating_label(post)} • {size / MB:.1f} MB • "
                              f"[Открыть пост](<{source.post_url(post)}>)")
    else:
        payload["embed"] = build_post_embed(source, post, display_tag, size, filename, media.reduced)
    return payload, ""


# ── Telegram ──────────────────────────────────────────────────────────────────
async def build_tg_payload(client, post: dict, max_size: int):
    """Пост целиком: все картинки и видео по порядку, пока влезают в лимит сообщения.

    Не влезшее — ссылкой «Открыть пост». → (payload | None, причина).
    """
    msg = post["_msg"]
    album = None
    if post.get("_edge") and post.get("_peer") is not None:
        album = await tg_source.fetch_album_messages(client, post["_peer"], msg)
    media_msgs = [m for m in (album or post.get("_msgs") or [msg]) if tg_source.has_visual_media(m)]
    if not media_msgs:
        return None, "no_file"

    # Telegram знает размеры заранее: сразу решаем, что влезет, и качаем это
    # параллельно, а не по одному файлу (альбом из 10 картинок — в разы быстрее).
    planned, budget = [], max_size
    for m in media_msgs:
        approx = getattr(getattr(m, "file", None), "size", None)
        if len(planned) >= DISCORD_MAX_FILES or (approx and approx > budget):
            continue
        planned.append(m)
        budget -= approx or 0
    limit = asyncio.Semaphore(TG_DOWNLOAD_CONCURRENCY)

    async def fetch(m):
        async with limit:
            return await tg_source.download_media(client, m, max_size)

    results = await asyncio.gather(*(fetch(m) for m in planned))
    has_video = any(tg_source.is_video(m) for m in media_msgs)
    files, total = [], 0
    fingerprints: set[str] = set()
    for m, (data, size, _) in zip(planned, results):
        if not data or total + size > max_size:      # размер был неизвестен заранее
            continue
        filename = f"tg_{post['_alias']}_{m.id}.{tg_source.media_ext(m)}"
        files.append(nextcord.File(BytesIO(data), filename=filename))
        total += size
        fingerprints.update(content_uids(data))
    skipped = len(media_msgs) - len(files)

    link = tg_source.post_link(post)
    parts = [f"{'🎬' if has_video else '🖼'} **{post['_alias']}** • ❤️ {post.get('score', 0)}"]
    if not files:
        if not link:
            return None, "too_big"
        parts += ["⬆️ файлы слишком большие — смотри в источнике", f"[Открыть пост]({link})"]
        return {"content": " • ".join(parts)}, ""
    if len(files) > 1:
        parts.append(f"📎 {len(files)} файлов")
    if skipped:
        parts.append(f"➕ ещё {skipped} в посте")
    if link:
        parts.append(f"[Открыть пост](<{link}>)")
    return {"content": " • ".join(parts), "files": files, "_uids": fingerprints}, ""
